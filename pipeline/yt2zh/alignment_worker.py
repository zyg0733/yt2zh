"""Owned loopback worker for the project's optional MLX known-text aligner.

This module deliberately imports no MLX packages until an authenticated,
validated alignment request. It consumes an existing local model directory;
Hugging Face and Transformers offline modes prevent implicit downloads.
The parent owns process lifetime, port discovery and credentials.
"""
from __future__ import annotations

import argparse
import errno
from contextlib import redirect_stdout
from concurrent.futures import Future
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.metadata
import io
import json
import math
import os
import queue
from pathlib import Path
import secrets
import re
import selectors
import signal
import stat
import sys
import tempfile
import threading
import time
import unicodedata
import wave

WORKER_PROTOCOL = "yt2zh_known_text_v1"
DEFAULT_MODEL_ID = "qwen3-forcedaligner-0.6b"
MAX_REQUEST_BYTES = 16 * 1024 * 1024 + 64 * 1024
MAX_TEXT_CHARS = 100_000
MAX_RESULT_WORDS = 100_000
LANGUAGES = {"english": "English", "en": "English", "chinese": "Chinese", "zh": "Chinese",
             "cantonese": "Cantonese", "yue": "Cantonese", "french": "French", "fr": "French",
             "german": "German", "de": "German", "italian": "Italian", "it": "Italian",
             "japanese": "Japanese", "ja": "Japanese", "korean": "Korean", "ko": "Korean",
             "portuguese": "Portuguese", "pt": "Portuguese", "russian": "Russian", "ru": "Russian",
             "spanish": "Spanish", "es": "Spanish"}


_NETWORK_GUARD_INSTALLED = False
_LOCAL_RESOLVER_NAMES = frozenset({"localhost", "127.0.0.1", "::1"})
_RESOLVER_EVENTS = frozenset({"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyname_ex",
                              "socket.gethostbyaddr", "socket.getnameinfo"})


def _deny_worker_network(event, arguments):
    """Audit boundary: accepted HTTP sockets remain usable, outbound does not.

    This is a CPython socket boundary, not an OS sandbox or an assertion about
    native Rust/C transports. Native Metal runtime internals are not modified.
    """
    blocked = event in {"socket.connect", "socket.sendto", "socket.sendmsg"}
    if event in _RESOLVER_EVENTS:
        try:
            name = arguments[0][0] if event == "socket.getnameinfo" else arguments[0]
            if isinstance(name, bytes):
                name = name.decode("ascii")
            local = isinstance(name, str) and name.casefold().rstrip(".") in _LOCAL_RESOLVER_NAMES
        except (IndexError, TypeError, UnicodeError):
            local = False
        blocked = not local
    if blocked:
        # No hostname, address, URL or credential is copied to the diagnostic.
        print(json.dumps({"event": "offline_request_blocked", "code": "ALIGNMENT_OFFLINE_NETWORK_BLOCKED",
                          "operation": event}), file=sys.stderr, flush=True)
        raise PermissionError(errno.EPERM, "ALIGNMENT_OFFLINE_NETWORK_BLOCKED")


def install_offline_network_guard():
    """Install once for the entire owned worker before any MLX model import."""
    global _NETWORK_GUARD_INSTALLED
    if not _NETWORK_GUARD_INSTALLED:
        sys.addaudithook(_deny_worker_network)
        _NETWORK_GUARD_INSTALLED = True


class WorkerError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        self.code, self.message, self.status = code, message, status
        super().__init__(message)


def _normalized(text: str) -> str:
    return "".join(c.casefold() for c in unicodedata.normalize("NFKC", text)
                   if unicodedata.category(c)[0] in {"L", "N", "M"})


def validate_model_path(path: Path) -> Path:
    """Accept a complete local ForcedAligner model, never a Hub repository ID."""
    if not path.is_absolute():
        raise WorkerError("MODEL_PATH_INVALID", "对齐模型必须使用已下载的绝对目录路径")
    try:
        resolved = path.resolve(strict=True)
        config_file = resolved / "config.json"
        if not resolved.is_dir() or not config_file.is_file() or config_file.stat().st_size > 1024 * 1024:
            raise ValueError("config")
        config = json.loads(config_file.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("config")
        thinker = config.get("thinker_config", config)
        if (not isinstance(thinker, dict)
                or thinker.get("model_type") != "qwen3_forced_aligner"):
            raise ValueError("model_type")
        index_path = resolved / "model.safetensors.index.json"
        if index_path.exists():
            if not index_path.is_file() or index_path.stat().st_size > 4 * 1024 * 1024:
                raise ValueError("index")
            index = json.loads(index_path.read_text(encoding="utf-8"))
            weight_map = index.get("weight_map") if isinstance(index, dict) else None
            if not isinstance(weight_map, dict) or not weight_map:
                raise ValueError("index")
            names = set(weight_map.values())
            if any(not isinstance(name, str) or Path(name).name != name
                   or not name.endswith(".safetensors") for name in names):
                raise ValueError("weight_name")
        else:
            names = {"model.safetensors"}
        for name in names:
            weight = resolved / name
            if not weight.is_file() or weight.stat().st_size < 8:
                raise ValueError("weights")
        for name in ("tokenizer_config.json", "preprocessor_config.json"):
            if not (resolved / name).is_file():
                raise ValueError("tokenizer")
        if (not (resolved / "tokenizer.json").is_file()
                and not all((resolved / name).is_file() for name in ("vocab.json", "merges.txt"))):
            raise ValueError("tokenizer")
        return resolved
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        raise WorkerError("MODEL_FILES_UNAVAILABLE", "已下载的ForcedAligner目录缺少完整配置、词表或权重，请重新选择模型目录") from None


def _validate_token(token: str) -> str:
    if (not isinstance(token, str) or not 32 <= len(token) <= 512
            or any(ord(c) < 33 or ord(c) > 126 for c in token)):
        raise WorkerError("WORKER_TOKEN_INVALID", "本机对齐服务启动凭据无效")
    return token


def read_token(token_file: Path | None) -> str:
    environment_token = os.environ.pop("YT2ZH_ALIGNMENT_TOKEN", "")
    if token_file is None:
        return _validate_token(environment_token)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(token_file, flags)
        try:
            st = os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                    or stat.S_IMODE(st.st_mode) != 0o600 or st.st_nlink != 1
                    or not 32 <= st.st_size <= 513):
                raise ValueError("credential_file")
            token = os.read(fd, 514).decode("ascii").rstrip("\n")
        finally:
            os.close(fd)
    except (OSError, ValueError, UnicodeError):
        raise WorkerError("WORKER_TOKEN_INVALID", "本机对齐服务凭据文件不可读取或权限无效") from None
    return _validate_token(token)


def _parse_multipart(content_type: str, body: bytes) -> tuple[dict[str, str], bytes]:
    if (not content_type.lower().startswith("multipart/form-data;")
            or len(content_type) > 256 or "\r" in content_type or "\n" in content_type):
        raise WorkerError("INVALID_MULTIPART", "对齐请求需要multipart/form-data")
    try:
        envelope = b"Content-Type: " + content_type.encode("ascii", errors="strict") + b"\r\nMIME-Version: 1.0\r\n\r\n"
        message = BytesParser(policy=policy.default).parsebytes(envelope + body)
        boundary = message.get_boundary()
        if (not message.is_multipart() or message.defects or not boundary
                or not 1 <= len(boundary) <= 70):
            raise ValueError("boundary")
        parts = list(message.iter_parts())
        if not 4 <= len(parts) <= 5:
            raise ValueError("part_count")
        fields, audio, seen = {}, None, set()
        for part in parts:
            name = part.get_param("name", header="content-disposition")
            if (part.is_multipart() or part.defects or part.get_content_disposition() != "form-data"
                    or name not in {"model", "text", "language", "response_format", "file"}
                    or name in seen or part.get("Content-Transfer-Encoding") is not None):
                raise ValueError("part")
            seen.add(name)
            payload = part.get_payload(decode=True)
            if not isinstance(payload, bytes):
                raise ValueError("payload")
            if name == "file":
                if not part.get_filename() or not payload:
                    raise ValueError("file")
                audio = payload
            else:
                if part.get_filename() is not None or len(payload) > MAX_TEXT_CHARS * 4:
                    raise ValueError("field")
                fields[name] = payload.decode("utf-8", errors="strict")
        if audio is None or not {"model", "text", "language"}.issubset(fields):
            raise ValueError("required")
        return fields, audio
    except (ValueError, UnicodeError, TypeError, KeyError):
        raise WorkerError("INVALID_MULTIPART", "对齐请求的音频、正文或语言字段缺失或无效") from None


def _validate_audio(audio: bytes, max_seconds: float) -> float:
    try:
        with wave.open(io.BytesIO(audio), "rb") as wav:
            frames, rate = wav.getnframes(), wav.getframerate()
            if (wav.getnchannels() != 1 or wav.getsampwidth() != 2 or wav.getcomptype() != "NONE"
                    or rate < 8000 or rate > 48000 or frames <= 0
                    or frames / rate > max_seconds or len(wav.readframes(frames)) != frames * 2):
                raise ValueError("pcm")
            return frames / rate
    except (wave.Error, EOFError, OSError, ValueError):
        raise WorkerError("INVALID_ALIGNMENT_AUDIO", "对齐需要完整单声道PCM16 WAV，时长须在服务支持范围内") from None


def _native_items(result) -> list[dict]:
    """Preserve native words, including bad timing, for the client/raw ledger.

    The pipeline validates coverage, order, positive lexical duration and audio
    bounds. Doing those checks here would lose the raw model evidence behind a
    generic HTTP error. Only reject values that cannot be represented as the
    declared JSON response.
    """
    source = result.get("items") if isinstance(result, dict) else getattr(result, "items", None)
    if not isinstance(source, (list, tuple)) or len(source) > MAX_RESULT_WORDS:
        raise WorkerError("ALIGNMENT_OUTPUT_INVALID", "对齐模型没有返回可记录的词时间表", 502)
    items = []
    for item in source:
        if isinstance(item, dict):
            word, start, end = item.get("text"), item.get("start_time"), item.get("end_time")
        else:
            word, start, end = getattr(item, "text", None), getattr(item, "start_time", None), getattr(item, "end_time", None)
        if (not isinstance(word, str) or len(word) > MAX_TEXT_CHARS
                or type(start) not in (int, float) or type(end) not in (int, float)
                or not math.isfinite(start) or not math.isfinite(end)):
            raise WorkerError("ALIGNMENT_OUTPUT_INVALID", "对齐模型返回的词时间表无法记录为JSON", 502)
        items.append({"text": word, "start_time": start, "end_time": end})
    return items


class AlignmentEngine:
    def __init__(self, model_path: Path, model_id: str = DEFAULT_MODEL_ID,
                 *, max_seconds: float = 180.0, loader=None, temporary_root: Path | None = None,
                 expected_model_sha256: str | None = None):
        self.model_path = validate_model_path(model_path)
        if expected_model_sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", expected_model_sha256):
            raise WorkerError("MODEL_DIGEST_INVALID", "对齐模型校验值无效")
        self.expected_model_sha256 = expected_model_sha256
        self._model_files = self._capture_model_files()
        if (not isinstance(model_id, str) or not model_id or len(model_id) > 256
                or any(ord(c) < 33 or ord(c) > 126 for c in model_id)):
            raise WorkerError("MODEL_ID_INVALID", "本机对齐模型ID无效")
        if not math.isfinite(max_seconds) or not 0 < max_seconds <= 300:
            raise WorkerError("AUDIO_LIMIT_INVALID", "本机对齐音频时长限制无效")
        self.model_id, self.max_seconds = model_id, max_seconds
        self._loader, self._model, self._lock = loader, None, threading.Lock()
        self._temporary_root = temporary_root
        self.completed = 0
        self._work_queue = queue.Queue()
        self._native_thread = None
        self._thread_lock = threading.Lock()
        self._closed = False

    @property
    def loaded(self):
        return self._model is not None

    @property
    def busy(self):
        return self._lock.locked()

    def _capture_model_files(self):
        try:
            names = {"config.json", "tokenizer_config.json", "preprocessor_config.json"}
            names.update(name for name in ("tokenizer.json", "vocab.json", "merges.txt",
                "special_tokens_map.json", "processor_config.json", "generation_config.json", "chat_template.json")
                if (self.model_path / name).exists())
            index = self.model_path / "model.safetensors.index.json"
            if index.is_file():
                names.add(index.name)
                names.update(json.loads(index.read_text(encoding="utf-8"))["weight_map"].values())
            else:
                names.add("model.safetensors")
            snapshots = {}
            for name in names:
                path = self.model_path / name
                resolved = path.resolve(strict=True)
                st = resolved.stat()
                snapshots[name] = (str(resolved), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            return snapshots
        except (OSError, ValueError, KeyError, TypeError):
            raise WorkerError("MODEL_FILES_CHANGED", "对齐模型文件已变化，请重新启动对齐服务", 409) from None

    def _verify_model_files(self, *, digest: bool = False):
        if self._capture_model_files() != self._model_files:
            raise WorkerError("MODEL_FILES_CHANGED", "对齐模型文件已变化，请重新启动对齐服务", 409)
        if self.expected_model_sha256 is not None:
            try:
                from yt2zh.alignment_model import verify_model
                verify_model(self.model_path, self.expected_model_sha256)
            except (ValueError, OSError):
                raise WorkerError("MODEL_DIGEST_MISMATCH", "已下载对齐模型与已登记校验值不一致，请重新选择模型目录", 409) from None
            if self._capture_model_files() != self._model_files:
                raise WorkerError("MODEL_FILES_CHANGED", "对齐模型在校验时发生变化，请重新启动对齐服务", 409)

    def _load(self):
        # Set before importing Hugging Face/Transformers; only an existing local
        # path is ever passed to MLX Audio. Offline mode also covers processors.
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["TRANSFORMERS_OFFLINE"] = "1"
        os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
        self._verify_model_files(digest=True)
        if self._loader is None:
            install_offline_network_guard()
            from mlx_audio.stt.utils import load_model
            model = load_model(self.model_path)
        else:
            model = self._loader(self.model_path)
        self._verify_model_files()
        return model

    def align(self, fields: dict[str, str], audio: bytes) -> dict:
        if fields.get("model") != self.model_id:
            raise WorkerError("MODEL_NOT_CONFIGURED", "请求模型不是当前本机对齐服务配置的模型", 404)
        text = fields.get("text")
        if (not isinstance(text, str) or not 0 < len(text) <= MAX_TEXT_CHARS
                or "\0" in text or not _normalized(text)):
            raise WorkerError("KNOWN_TEXT_REQUIRED", "强制对齐需要非空的已知完整正文")
        language = LANGUAGES.get(str(fields.get("language", "")).strip().casefold())
        if language is None:
            raise WorkerError("LANGUAGE_REQUIRED", "强制对齐需要明确且受支持的正文语言")
        if fields.get("response_format", "verbose_json") != "verbose_json":
            raise WorkerError("UNSUPPORTED_RESPONSE_FORMAT", "本机对齐服务仅返回verbose_json词时间表")
        duration = _validate_audio(audio, self.max_seconds)
        if not self._lock.acquire(blocking=False):
            raise WorkerError("ALIGNMENT_BUSY", "本机对齐服务正在处理上一请求，请等待完成", 429)
        try:
            return self._submit_inference(text, language, audio, duration)
        finally:
            self._lock.release()

    def _submit_inference(self, text: str, language: str, audio: bytes, duration: float) -> dict:
        future = Future()
        with self._thread_lock:
            if self._closed:
                raise WorkerError("ALIGNMENT_STOPPING", "本机对齐服务正在退出，请稍后重新开始", 503)
            if self._native_thread is None:
                # MLX default streams are thread-local. Import, model load,
                # generation and native-result materialization stay on this
                # one owner thread for the entire worker process lifetime.
                self._native_thread = threading.Thread(target=self._inference_loop,
                    name="yt2zh-mlx-alignment", daemon=True)
                self._native_thread.start()
            self._work_queue.put((future, text, language, audio, duration))
        return future.result()

    def _inference_loop(self):
        try:
            while True:
                task = self._work_queue.get()
                if task is None:
                    return
                future, text, language, audio, duration = task
                if not future.set_running_or_notify_cancel():
                    continue
                try:
                    future.set_result(self._infer(text, language, audio, duration))
                except WorkerError as error:
                    # Exception tracebacks can retain MLX arrays. Transfer a
                    # fresh, content-free error rather than a native traceback
                    # to an arbitrary HTTP thread.
                    future.set_exception(WorkerError(error.code, error.message, error.status))
                except BaseException as error:
                    print(json.dumps({"event": "native_worker_failed", "error_type": type(error).__name__}), file=sys.stderr, flush=True)
                    future.set_exception(WorkerError("ALIGNMENT_WORKER_FAILED", "本机对齐服务执行失败，请查看服务诊断", 500))
        finally:
            # Keep destruction of MLX arrays on the same owning thread too.
            self._model = None

    def close(self):
        with self._thread_lock:
            if self._closed:
                return
            self._closed = True
            thread = self._native_thread
            if thread is not None:
                self._work_queue.put(None)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2)

    def _infer(self, text: str, language: str, audio: bytes, duration: float) -> dict:
        started = time.monotonic()
        self._verify_model_files()
        with redirect_stdout(sys.stderr):
            if self._model is None:
                try:
                    self._model = self._load()
                except WorkerError:
                    raise
                except Exception as error:
                    print(json.dumps({"event": "model_load_failed", "error_type": type(error).__name__}), file=sys.stderr, flush=True)
                    raise WorkerError("ALIGNMENT_MODEL_LOAD_FAILED", "本机对齐模型未能加载，请查看对齐服务诊断；未下载或更改模型", 503) from None
            with tempfile.TemporaryDirectory(prefix="yt2zh-alignment-", dir=self._temporary_root) as directory:
                path = Path(directory) / "input.wav"
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(audio)
                    result = self._model.generate(str(path), text=text, language=language)
                except WorkerError:
                    raise
                except Exception as error:
                    print(json.dumps({"event": "alignment_failed", "error_type": type(error).__name__}), file=sys.stderr, flush=True)
                    raise WorkerError("ALIGNMENT_INFERENCE_FAILED", "本机对齐推理失败，请查看服务诊断；未自动重发", 500) from None
        items = _native_items(result)
        self.completed += 1
        return {"text": text, "language": language, "duration": duration, "items": items,
                "model": self.model_id, "worker_protocol": WORKER_PROTOCOL,
                "elapsed_seconds": round(time.monotonic() - started, 6)}

class AlignmentHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    request_queue_size = 4

    def __init__(self, engine: AlignmentEngine, token: str, port: int = 0):
        self.engine, self.token = engine, _validate_token(token)
        self._slots = threading.BoundedSemaphore(4)
        super().__init__(("127.0.0.1", port), AlignmentRequestHandler)

    def server_close(self):
        try:
            super().server_close()
        finally:
            self.engine.close()

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class AlignmentRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "yt2zh-alignment/1"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, format, *args):
        # Base class logs raw URLs/headers. Requests may contain user text, so
        # emit only our explicit structured, non-content diagnostics instead.
        pass

    def _send(self, status: int, payload: dict):
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def _authorize(self):
        expected_host = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0] not in expected_host or self.headers.get("Origin") is not None:
            raise WorkerError("LOCAL_CLIENT_REQUIRED", "本机对齐服务仅接受受控本地客户端", 403)
        auths = self.headers.get_all("Authorization", [])
        expected = "Bearer " + self.server.token
        if len(auths) != 1 or not auths[0].isascii() or not secrets.compare_digest(auths[0], expected):
            raise WorkerError("UNAUTHORIZED", "本机对齐服务访问凭据无效", 401)

    def _handle(self, operation):
        try:
            self._authorize()
            operation()
        except WorkerError as error:
            self._send(error.status, {"error": {"code": error.code, "message": error.message, "type": "alignment_error"}})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception as error:
            print(json.dumps({"event": "worker_request_failed", "error_type": type(error).__name__}), file=sys.stderr, flush=True)
            self._send(500, {"error": {"code": "ALIGNMENT_WORKER_FAILED", "message": "本机对齐服务请求失败，请查看服务诊断", "type": "alignment_error"}})

    def do_GET(self):
        def operation():
            if self.path == "/health":
                self._send(200, {"status": "ok", "worker_protocol": WORKER_PROTOCOL,
                    "model_id": self.server.engine.model_id, "model_loaded": self.server.engine.loaded,
                    "busy": self.server.engine.busy, "completed": self.server.engine.completed,
                    "max_audio_seconds": self.server.engine.max_seconds})
            elif self.path == "/v1/models":
                self._send(200, {"object": "list", "data": [{"id": self.server.engine.model_id,
                    "object": "model", "owned_by": "local", "capabilities": ["known_text_alignment"]}]})
            else:
                raise WorkerError("NOT_FOUND", "本机对齐服务没有该接口", 404)
        self._handle(operation)

    def do_POST(self):
        def operation():
            if self.path != "/v1/audio/transcriptions":
                raise WorkerError("NOT_FOUND", "本机对齐服务没有该接口", 404)
            lengths = self.headers.get_all("Content-Length", [])
            if (self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1
                    or not lengths[0].isascii() or not lengths[0].isdigit()):
                raise WorkerError("CONTENT_LENGTH_REQUIRED", "对齐请求需要明确且唯一的Content-Length", 411)
            if len(lengths[0]) > 20:
                raise WorkerError("REQUEST_TOO_LARGE", "对齐请求超过本机服务上传限制", 413)
            length = int(lengths[0])
            if not 0 < length <= MAX_REQUEST_BYTES:
                raise WorkerError("REQUEST_TOO_LARGE", "对齐请求超过本机服务上传限制", 413)
            if self.headers.get("Content-Encoding", "identity") != "identity":
                raise WorkerError("CONTENT_ENCODING_UNSUPPORTED", "对齐请求不支持压缩编码")
            body = self.rfile.read(length)
            if len(body) != length:
                raise WorkerError("REQUEST_INCOMPLETE", "对齐请求音频尚未完整接收")
            content_types = self.headers.get_all("Content-Type", [])
            if len(content_types) != 1:
                raise WorkerError("INVALID_MULTIPART", "对齐请求需要唯一的Content-Type")
            fields, audio = _parse_multipart(content_types[0], body)
            result = self.server.engine.align(fields, audio)
            self._send(200, result)
        self._handle(operation)


def _watch_parent(server: AlignmentHTTPServer, parent_pid: int, stop: threading.Event):
    """EOF and parent identity are independent crash/orphan escape hatches."""
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(sys.stdin, selectors.EVENT_READ)
            while not stop.is_set():
                if os.getppid() != parent_pid:
                    print('{"event":"stopping","code":"PARENT_EXITED"}', file=sys.stderr, flush=True)
                    server.shutdown()
                    return
                if selector.select(timeout=0.5):
                    data = os.read(sys.stdin.fileno(), 4096)
                    if not data:
                        print('{"event":"stopping","code":"PARENT_PIPE_CLOSED"}', file=sys.stderr, flush=True)
                        server.shutdown()
                        return
    except (OSError, ValueError):
        if not stop.is_set():
            print('{"event":"stopping","code":"PARENT_WATCH_FAILED"}', file=sys.stderr, flush=True)
            server.shutdown()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="yt2zh managed local MLX known-text alignment worker")
    parser.add_argument("--model-path", type=Path, required=True)
    parser.add_argument("--model-id", default=DEFAULT_MODEL_ID)
    parser.add_argument("--model-sha256")
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--parent-pid", type=int)
    parser.add_argument("--max-audio-seconds", type=float, default=180.0)
    args = parser.parse_args(argv)
    try:
        if not 0 <= args.port <= 65535:
            raise WorkerError("PORT_INVALID", "本机对齐服务端口无效")
        if args.parent_pid is not None and (args.parent_pid <= 1 or args.parent_pid != os.getppid()):
            raise WorkerError("PARENT_PID_INVALID", "本机对齐服务父进程身份无效")
        token = read_token(args.token_file)
        install_offline_network_guard()
        engine = AlignmentEngine(args.model_path, args.model_id, max_seconds=args.max_audio_seconds,
                                 expected_model_sha256=args.model_sha256)
        server = AlignmentHTTPServer(engine, token, args.port)
        try:
            version = importlib.metadata.version("mlx-audio")
        except importlib.metadata.PackageNotFoundError:
            version = "unavailable"
        print(json.dumps({"event": "ready", "worker_protocol": WORKER_PROTOCOL,
            "pid": os.getpid(), "base_url": f"http://127.0.0.1:{server.server_port}/v1",
            "port": server.server_port, "model_id": engine.model_id,
            "mlx_audio_version": version, "model_loaded": False}, separators=(",", ":")), flush=True)
        stopped = threading.Event()
        if args.parent_pid is not None:
            threading.Thread(target=_watch_parent, args=(server, args.parent_pid, stopped), daemon=True).start()
        old_handlers = {}
        if threading.current_thread() is threading.main_thread():
            def stop_signal(signum, frame):
                threading.Thread(target=server.shutdown, daemon=True).start()
            for signum in (signal.SIGTERM, signal.SIGINT):
                old_handlers[signum] = signal.signal(signum, stop_signal)
        try:
            server.serve_forever(poll_interval=0.25)
        finally:
            stopped.set()
            server.server_close()
            for signum, handler in old_handlers.items():
                signal.signal(signum, handler)
        return 0
    except WorkerError as error:
        print(json.dumps({"event": "startup_failed", "code": error.code, "message": error.message}), file=sys.stderr, flush=True)
        return 2
    except Exception as error:
        print(json.dumps({"event": "startup_failed", "code": "ALIGNMENT_WORKER_START_FAILED", "error_type": type(error).__name__}), file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
