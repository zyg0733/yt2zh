"""omlx 服务客户端：纯 stdlib 的 OpenAI 兼容 API 封装。

omlx（https://github.com/jundot/omlx，Apache-2.0）是 macOS 菜单栏 MLX 推理
服务器，v0.3.0 起在 http://localhost:8000/v1 提供 OpenAI 兼容端点：

  - LLM  翻译    POST /v1/chat/completions
  - STT  转写    POST /v1/audio/transcriptions（multipart）
  - TTS  配音    POST /v1/audio/speech
  - 模型清单     GET  /v1/models
  - 预置音色清单  GET  /v1/audio/voices?model=...（omlx 扩展）
  - 音频处理      POST /v1/audio/process（omlx 扩展：SAM-Audio 分离/增强）

以下行为已对照 omlx 源码（omlx/api/audio_routes.py、audio_models.py）核实：

  - 转写词级时间戳走 omlx 扩展表单字段 ``word_timestamps=true``
    （不是 OpenAI 的 timestamp_granularities——omlx 不接受该字段）；
    响应 segments 内嵌 words: [{word, start, end, probability}]；
  - 转写上传默认上限 100MB（超出 413）：本客户端对超限 wav 自动用
    ffmpeg 转码 m4a 再上传（omlx 服务端走 ffmpeg 解码）；
  - TTS 克隆字段为 ref_audio/ref_text（base64 ≤20MB，≈60s）；
  - response_format/temperature 在转写端点被接受但**静默忽略**。

配置：
  base_url  默认 http://localhost:8000/v1，可用环境变量 OMLX_BASE_URL 覆盖；
  api_key   读环境变量 OMLX_API_KEY（可选，作为 Bearer token 发送；
            omlx 默认免密，可在其设置中开启 API Key）。

本模块不引入任何第三方依赖，连接失败统一抛 OmlxError 并提示先启动 oMLX。
"""

from __future__ import annotations

import json
import hashlib
import http.client
import io
import math
import os
import socket
import stat
import threading
import time
from contextlib import suppress
import urllib.error
import urllib.request
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable, Optional
import wave

from yt2zh.errors import JobCanceledError

DEFAULT_BASE_URL = "http://localhost:8000/v1"
JSON_RESPONSE_LIMIT = 4 * 1024 * 1024
AUDIO_RESPONSE_LIMIT = 64 * 1024 * 1024

# 连接失败时的统一提示（契约：务必告诉用户如何启动 omlx）
_START_HINT = "请确认 oMLX 服务已启动，并检查服务地址和认证配置"


class OmlxError(RuntimeError):
    """omlx 调用失败统一错误。status 为 HTTP 状态码（连接层失败时为 None）。"""

    def __init__(self, message: str, status: Optional[int] = None, *, clone_rejected: bool = False, execution_state: str = "not_sent", error_kind: Optional[str] = None):
        super().__init__(message)
        self.status = status
        self.clone_rejected = clone_rejected
        self.execution_state = execution_state
        self.error_kind = error_kind


def bounded_file_bytes(path: Path, limit: int, check_cancel=None) -> bytes:
    """Read a stable regular upload; a raced FIFO must never block a caller."""
    path = Path(path)
    identity = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    descriptor = None
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= limit:
            raise OmlxError("音频输入不是完整普通文件，或超过上传安全上限")
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or identity(opened) != identity(before):
            raise OmlxError("音频输入在打开时发生变化")
        pieces, total = [], 0
        while True:
            if check_cancel: check_cancel()
            chunk = os.read(descriptor, min(1024 * 1024, limit + 1 - total))
            if not chunk: break
            pieces.append(chunk); total += len(chunk)
            if total > limit: raise OmlxError("音频输入超过上传安全上限")
        if (total != before.st_size or identity(os.fstat(descriptor)) != identity(before)
                or identity(path.lstat()) != identity(before)):
            raise OmlxError("音频输入在读取期间发生变化")
        return b"".join(pieces)
    except OSError:
        raise OmlxError("无法安全读取音频输入，请检查文件权限和存储状态") from None
    finally:
        if descriptor is not None: os.close(descriptor)


def _clone_field_rejected(raw: bytes) -> bool:
    """Interpret a bounded error for fallback; never expose its contents."""
    try: payload = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError): return False
    if not isinstance(payload, dict): return False
    error = payload.get("error")
    if isinstance(error, dict):
        if error.get("param") in ("ref_audio", "ref_text") and error.get("type") in ("unsupported_field", "unknown_field"):
            return True
        message = error.get("message")
        if isinstance(message, str):
            message = message.lower()
            if any(field in message for field in ("ref_audio", "ref_text")) and any(
                    clue in message for clue in ("unknown field", "unsupported", "not supported", "unrecognized", "unexpected", "extra inputs", "extra fields")):
                return True
    detail = payload.get("detail")
    return isinstance(detail, list) and any(
        isinstance(item, dict) and item.get("type") == "extra_forbidden"
        and isinstance(item.get("loc"), list) and item["loc"][-1:] in (["ref_audio"], ["ref_text"])
        for item in detail)


def inventory_model_ids(payload: dict, service_name: str = "oMLX") -> set[str]:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list) or len(data) > 5000:
        raise OmlxError(f"{service_name} 模型清单结构无效，请检查服务版本与配置", execution_state="invalid_response")
    ids = set()
    for row in data:
        model = row.get("id") if isinstance(row, dict) else None
        if (not isinstance(model, str) or not model.strip() or len(model) > 512
                or any(ord(char) < 32 or ord(char) == 127 for char in model)):
            raise OmlxError(f"{service_name} 模型清单结构无效，请检查服务版本与配置", execution_state="invalid_response")
        ids.add(model)
    return ids


def wav_response_duration(raw: bytes) -> float:
    try:
        with wave.open(io.BytesIO(raw), "rb") as handle:
            frames, rate = handle.getnframes(), handle.getframerate()
            frame_bytes = handle.getnchannels() * handle.getsampwidth()
            if frames <= 0 or rate <= 0 or frame_bytes <= 0:
                raise ValueError("empty audio")
            handle.setpos(frames - 1)
            if len(handle.readframes(1)) != frame_bytes:
                raise ValueError("truncated audio")
            return frames / rate
    except (wave.Error, EOFError, ValueError, OSError):
        raise OmlxError("oMLX TTS 返回的 WAV 音轨无效、为空或已截断", execution_state="invalid_response") from None


def _ascii_filename(name: str, default: str = "audio.wav") -> str:
    """multipart filename 非 ASCII 化（部分服务端对非 ASCII 文件名解析异常）。"""
    cleaned = name.encode("ascii", "ignore").decode("ascii").strip()
    return cleaned or default


class OmlxClient:
    """OpenAI 兼容 HTTP 客户端（同步、纯 stdlib）。

    超时分离：connect_timeout 仅用于 TCP 建连探针（默认 10s，快速发现
    服务未启动）；timeout 为普通端点读超时（默认 300s）；audio_timeout
    为 audio 端点（转写/合成大文件）读超时（默认 600s）。
    """

    provider = "omlx"
    service_name = "oMLX"
    default_base_url = DEFAULT_BASE_URL
    base_url_environment = "OMLX_BASE_URL"
    api_key_environment = "OMLX_API_KEY"

    def __init__(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: float = 300.0,
        connect_timeout: float = 10.0,
        audio_timeout: float = 600.0,
        is_canceled: Callable[[], bool] | None = None,
        normalize_base_url: bool = True,
        max_upload_bytes: int = 100 * 1024 * 1024,
    ):
        env_url = os.environ.get(self.base_url_environment)
        configured = base_url or env_url or self.default_base_url
        try:
            parsed = urllib.parse.urlsplit(configured)
            if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username
                    or parsed.password or parsed.query or parsed.fragment
                    or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in configured)):
                raise ValueError("invalid URL")
            port = parsed.port
            if port is not None and port == 0: raise ValueError("invalid port")
        except (ValueError, TypeError):
            raise OmlxError(f"{self.service_name} 服务地址无效，请使用不含凭据或查询参数的 HTTP(S) 地址") from None
        path = parsed.path.rstrip("/")
        if normalize_base_url and not path.endswith("/v1"):
            path += "/v1"
        self.base_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
        self._scheme, self._host, self._port = parsed.scheme, parsed.hostname, port
        if api_key is None:
            # An environment credential belongs only to its configured origin.
            # Explicit per-job URLs must not silently receive another service's key.
            try:
                credential_url = urllib.parse.urlsplit(env_url or self.default_base_url)
                credential_origin = (credential_url.scheme, credential_url.hostname,
                                     credential_url.port or (443 if credential_url.scheme == "https" else 80))
                selected_origin = (parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
                api_key = (os.environ.get(self.api_key_environment) or None) if credential_origin == selected_origin else None
            except ValueError:
                api_key = None
        if api_key is not None:
            if not isinstance(api_key, str): raise OmlxError(f"{self.service_name} API Key 格式无效，请重新配置")
            api_key = api_key.strip(" ")
            if any(not 0x21 <= ord(char) <= 0x7e for char in api_key):
                raise OmlxError(f"{self.service_name} API Key 格式无效，请使用不含空白或控制字符的可打印 ASCII token")
        if any(not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0 for value in (timeout, connect_timeout, audio_timeout)):
            raise OmlxError(f"{self.service_name} 请求超时配置必须为有限正数")
        self.api_key = api_key
        self.timeout = timeout
        self.connect_timeout = connect_timeout
        self.audio_timeout = audio_timeout
        self.is_canceled = is_canceled
        self._owned_uploads: set[Path] = set()
        self.max_upload_bytes = min(max_upload_bytes, AUDIO_UPLOAD_HARD_LIMIT_BYTES)
        self.request_role = "inference"
        self.request_config_hash = ""
        self.request_observer = None

    def set_request_observer(self, callback):
        self.request_observer = callback

    def set_cancel_event(self, event):
        self.is_canceled = event.is_set

    @property
    def origin(self) -> str:
        host = f"[{self._host}]" if ":" in self._host else self._host
        port = self._port or (443 if self._scheme == "https" else 80)
        return f"{self._scheme}://{host}:{port}"

    # ------------------------------------------------------------------
    # 底层 HTTP
    # ------------------------------------------------------------------
    def _headers(self, extra: Optional[dict] = None) -> dict:
        headers = dict(extra or {})
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def _check_cancel(self) -> None:
        if self.is_canceled is not None and self.is_canceled():
            raise JobCanceledError()

    def _inspect_http_error(self, request: urllib.request.Request, status: int) -> bool:
        return False

    def _http_error_hint(self, raw: bytes) -> Optional[str]:
        return None

    def _http_error_kind(self, hint: str | None) -> Optional[str]:
        return None

    def _open(self, request: urllib.request.Request, read_timeout: Optional[float] = None,
              max_bytes: int = JSON_RESPONSE_LIMIT) -> bytes:
        """One direct request, never redirected/retried or routed through env proxies.

        Cancel shuts down this request's socket; it does not claim that an external
        inference server has stopped computing. The watcher also enforces a total
        request deadline, including slow response bodies.
        """
        timeout = read_timeout if read_timeout is not None else self.timeout
        self._check_cancel()
        deadline = time.monotonic() + timeout
        sent = False
        metadata = None
        attempt_id = None
        if request.get_method() == "POST":
            digest = getattr(request, "inference_input_hash", None) or hashlib.sha256(request.data or b"").hexdigest()
            config = self.request_config_hash or hashlib.sha256((self.provider + "\0" + self.base_url).encode()).hexdigest()
            # Duplicate inference is determined by the actual endpoint/payload.
            # Config may change while this operation still sends identical bytes
            # (reference ASR suppresses the main prompt; context budgets clamp).
            # Keep config only as audit metadata so UNKNOWN cannot be replayed.
            identity = [2, self.provider, self.origin, request.get_method(),
                        request.selector, self.request_role, digest]
            key = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
            metadata = dict(role=self.request_role, input_hash=digest, config_hash=config, request_key=key)
            if self.provider == "native_mlx_audio" and hasattr(request, "native_model"):
                metadata.update(native_model=request.native_model, native_setup_ms=request.native_setup_ms)

        def observe(phase, **details):
            nonlocal attempt_id
            if metadata is not None and self.request_observer is not None:
                event = dict(metadata, phase=phase, **details)
                if attempt_id is not None: event["attempt_id"] = attempt_id
                value = self.request_observer(event)
                if phase == "prepared": attempt_id = value
        observe("prepared")
        cls = http.client.HTTPSConnection if self._scheme == "https" else http.client.HTTPConnection
        connection = cls(self._host, self._port, timeout=min(self.connect_timeout, timeout))
        finished, canceled, expired = threading.Event(), threading.Event(), threading.Event()
        transport = {"socket": None}
        response = None

        def watch():
            while not finished.wait(0.025):
                if self.is_canceled is not None and self.is_canceled(): canceled.set()
                elif time.monotonic() >= deadline: expired.set()
                else: continue
                with suppress(OSError):
                    if transport["socket"] is not None:
                        transport["socket"].shutdown(socket.SHUT_RDWR)
                return

        def check():
            if canceled.is_set(): raise JobCanceledError()
            self._check_cancel()
            if expired.is_set() or time.monotonic() >= deadline:
                raise OmlxError(f"{self.service_name} 服务响应超时：服务可能正在加载模型或负载过高，请稍后重试或调大超时")

        watcher = threading.Thread(target=watch, name=f"yt2zh-{self.provider}-request", daemon=True)
        watcher.start()
        try:
            connection.connect()
            current_socket = connection.sock
            transport["socket"] = current_socket
            connection.auto_open = 0  # cancellation must not trigger a reconnect
            check()
            current_socket.settimeout(max(0.001, deadline - time.monotonic()))
            observe("sent")
            sent = True
            connection.request(request.get_method(), request.selector, body=request.data, headers=dict(request.header_items()))
            response = connection.getresponse()
            check()
            if not 200 <= response.status < 300:
                clone_rejected = False
                error_kind = None
                message = f"{self.service_name} 服务返回 HTTP {response.status}，请检查服务权限与请求配置"
                if self.provider != "native_mlx_audio" and response.status in (400, 422) and request.selector.endswith("/audio/speech") and request.data:
                    # Only an explicit extension rejection may replay without a
                    # voice reference. Model/auth/general validation errors do not.
                    deadline = min(deadline, time.monotonic() + 1.0)
                    error_bytes = bytearray()
                    while len(error_bytes) <= 16384:
                        check()
                        chunk = response.read1(min(4096, 16385 - len(error_bytes)))
                        if not chunk: break
                        error_bytes.extend(chunk)
                    check()
                    if len(error_bytes) <= 16384:
                        clone_rejected = _clone_field_rejected(bytes(error_bytes))
                if self._inspect_http_error(request, response.status):
                    # Optional provider hints cannot delay a known HTTP failure
                    # beyond one second or expose arbitrary service error text.
                    deadline = min(deadline, time.monotonic() + 1.0)
                    try:
                        size = response.getheader("Content-Length")
                        expected = int(size) if size is not None and not response.chunked else None
                        error_bytes, complete = bytearray(), False
                        if expected is None or 0 <= expected <= 16384:
                            while len(error_bytes) < 16384:
                                check()
                                chunk = response.read1(min(4096, 16384 - len(error_bytes)))
                                if not chunk:
                                    complete = True
                                    break
                                error_bytes.extend(chunk)
                            check()
                            if expected is not None:
                                complete = len(error_bytes) == expected
                            if complete:
                                hint = self._http_error_hint(bytes(error_bytes))
                                message = hint or message
                                error_kind = self._http_error_kind(hint)
                    except (OmlxError, OSError, http.client.HTTPException, ValueError):
                        # Inspection failure preserves the original HTTP status;
                        # cooperative cancellation still wins over every hint.
                        if canceled.is_set(): raise JobCanceledError()
                        self._check_cancel()
                raise OmlxError(message, status=response.status, clone_rejected=clone_rejected, execution_state="rejected" if response.status in (400, 401, 403, 404, 413, 415, 422, 429) else "unknown", error_kind=error_kind) from None
            size = response.getheader("Content-Length")
            expected = None
            if size is not None:
                try: expected = int(size)
                except ValueError: raise OmlxError(f"{self.service_name} 响应长度无效") from None
                if expected < 0 or expected > max_bytes: raise OmlxError(f"{self.service_name} 响应超出安全大小限制")
            raw = bytearray()
            while True:
                check()
                chunk = response.read1(min(65536, max_bytes - len(raw) + 1))
                if not chunk: break
                if len(raw) + len(chunk) > max_bytes: raise OmlxError(f"{self.service_name} 响应超出安全大小限制")
                raw.extend(chunk)
            check()
            if expected is not None and len(raw) != expected:
                raise OmlxError(f"{self.service_name} 响应已截断，请检查服务连接")
            finish_reason = None
            if request.get_method() == "POST" and request.selector.endswith("/audio/speech"):
                header = response.getheader("X-Finish-Reason")
                reasons = {part.strip().lower() for part in header.split(",")} if header is not None else set()
                if "length" in reasons:
                    finish_reason = "length"
                elif reasons == {"stop"}:
                    finish_reason = "stop"
                else:
                    finish_reason = "unknown"
                observe("received", tts_finish_reason=finish_reason, tts_finish_header_present=header is not None)
            else:
                observe("received")
        except JobCanceledError:
            observe("unknown" if sent else "not_sent")
            raise
        except OmlxError as exc:
            if exc.status is None:
                # Receiving success headers does not establish a complete body.
                exc.execution_state = "unknown" if sent else "not_sent"
            observe(exc.execution_state)
            raise
        except (OSError, http.client.HTTPException, ValueError) as exc:
            observe("unknown" if sent else "not_sent")
            if canceled.is_set() or (self.is_canceled and self.is_canceled()): raise JobCanceledError()
            # The deadline watcher shuts down the socket, which may surface as
            # RemoteDisconnected/OSError rather than socket.timeout. Preserve
            # cancellation priority and publish one terminal request event.
            if isinstance(exc, (socket.timeout, TimeoutError)) or expired.is_set() or time.monotonic() >= deadline:
                raise OmlxError(f"{self.service_name} 服务响应超时：服务可能仍在执行，请检查请求状态后再决定是否重新执行", execution_state="unknown" if sent else "not_sent") from None
            raise OmlxError(f"无法连接或读取 {self.service_name} 服务。请确认 {self.service_name} 服务已启动，并检查服务地址和认证配置", execution_state="unknown" if sent else "not_sent") from None
        finally:
            finished.set()
            if response is not None: response.close()
            connection.close()
            watcher.join(timeout=0.5)
        # A complete HTTP body has already been recorded as received. Do not
        # send this model-level failure through the transport-unknown handler.
        if finish_reason == "length":
            raise OmlxError("配音服务已返回完整响应，但生成达到长度上限；音频未采用",
                            status=response.status, execution_state="invalid_response",
                            error_kind="tts_generation_length")
        return bytes(raw)

    def _decode_json(self, raw: bytes) -> dict:
        try:
            payload = json.loads(raw.decode("utf-8"), parse_constant=lambda value: (_ for _ in ()).throw(ValueError("nonfinite JSON")))
            if not isinstance(payload, dict): raise ValueError("wrong shape")
            return payload
        except (ValueError, UnicodeError, RecursionError):
            raise OmlxError(f"{self.service_name} 响应不是有效的 JSON 对象，请检查服务协议与版本", execution_state="invalid_response") from None

    def _post_json(self, path: str, payload: dict) -> dict:
        raw = self._post_json_bytes(path, payload)
        return self._decode_json(raw)

    def _post_json_bytes(
        self, path: str, payload: dict, read_timeout: Optional[float] = None
    ) -> bytes:
        data = json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
        req = urllib.request.Request(
            self._url(path),
            data=data,
            headers=self._headers({"Content-Type": "application/json"}),
            method="POST",
        )
        req.inference_input_hash = hashlib.sha256(data).hexdigest()
        return self._open(req, read_timeout=read_timeout, max_bytes=AUDIO_RESPONSE_LIMIT if path == "/audio/speech" else JSON_RESPONSE_LIMIT)

    def _post_multipart(
        self,
        path: str,
        fields: list[tuple[str, str]],
        files: list[tuple[str, str, bytes, str]],
        read_timeout: Optional[float] = None,
    ) -> dict:
        """手工构造 multipart/form-data。

        fields: [(name, value)]（同名多值用重复条目，如 OpenAI 的
        timestamp_granularities[]）；files: [(field, filename, data, mime)]。
        """
        identity = {"fields": fields, "files": [(name, filename, hashlib.sha256(data).hexdigest(), mime) for name, filename, data, mime in files]}
        boundary = f"----yt2zh{uuid.uuid4().hex}"
        parts: list[bytes] = []
        for name, value in fields:
            parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                    f"{value}\r\n"
                ).encode("utf-8")
            )
        for field, filename, data, mime in files:
            filename = _ascii_filename(filename)
            head = (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{field}"; '
                f'filename="{filename}"\r\n'
                f"Content-Type: {mime}\r\n\r\n"
            ).encode("utf-8")
            parts.append(head + data + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)

        req = urllib.request.Request(
            self._url(path),
            data=body,
            headers=self._headers(
                {"Content-Type": f"multipart/form-data; boundary={boundary}"}
            ),
            method="POST",
        )
        req.inference_input_hash = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        raw = self._open(req, read_timeout=read_timeout)
        return self._decode_json(raw)

    def _get_json(self, path: str) -> dict:
        req = urllib.request.Request(self._url(path), headers=self._headers())
        raw = self._open(req)
        return self._decode_json(raw)

    # ------------------------------------------------------------------
    # OpenAI 兼容端点
    # ------------------------------------------------------------------
    def chat_completions(
        self, messages: list[dict], model: str, **kwargs: Any
    ) -> dict:
        """POST /chat/completions，返回完整响应 JSON。

        kwargs 原样并入请求体（如 temperature/max_tokens，以及 omlx/vLLM
        风格的 extra body 字段 chat_template_kwargs）。
        """
        payload = {"model": model, "messages": messages, **kwargs}
        return self._post_json("/chat/completions", payload)

    def audio_transcriptions(
        self,
        wav_path: str | Path,
        model: str,
        response_format: str = "verbose_json",
        timestamp_granularities: tuple[str, ...] | list[str] = ("word", "segment"),
        word_timestamps: bool = True,
        language: Optional[str] = None,
        prompt: Optional[str] = None,
        max_tokens: Optional[int] = None,
    ) -> dict:
        """POST /audio/transcriptions（multipart），返回 verbose_json dict。

        词级时间戳：omlx 用扩展表单字段 ``word_timestamps=true``（已对照
        源码核实；响应 words 内嵌在各 segment 里）；同时附带 OpenAI 约定的
        ``timestamp_granularities[]`` 以兼容其他 OpenAI 兼容服务器
        （omlx 会忽略未知表单字段，无副作用）。
        """
        self._check_cancel()
        if max_tokens is not None and (type(max_tokens) is not int or not 1 <= max_tokens <= 65536):
            raise OmlxError("oMLX 转写输出上限必须是1–65536的整数")
        upload = None
        fields: list[tuple[str, str]] = [
            ("model", model),
            ("response_format", response_format),
            # omlx 扩展：词级时间戳开关（源码 audio_routes.create_transcription）
            ("word_timestamps", "true" if word_timestamps else "false"),
        ]
        if language:
            fields.append(("language", language))
        if prompt:
            fields.append(("prompt", prompt))
        if max_tokens is not None:
            fields.append(("max_tokens", str(max_tokens)))
        # OpenAI 约定：multipart 数组字段用 name[] 重复条目表达
        for gran in timestamp_granularities:
            fields.append(("timestamp_granularities[]", gran))
        try:
            upload = self._prepare_upload(Path(wav_path))
            self._check_cancel()
            data = bounded_file_bytes(upload, self.max_upload_bytes, self._check_cancel)
            if not data or len(data) > self.max_upload_bytes:
                raise OmlxError("输入音轨为空或超过 oMLX 上传安全上限，请检查音轨或分段处理")
            self._check_cancel()
            files = [("file", upload.name, data, _mime_for(upload))]
            return self._post_multipart(
                "/audio/transcriptions", fields, files, read_timeout=self.audio_timeout
            )
        except OSError:
            raise OmlxError("无法读取转写音轨，请检查文件权限和存储状态") from None
        finally:
            # 转码产生的临时 m4a 上传完成后删除（本客户端创建的才删）
            if upload is not None and upload in self._owned_uploads:
                self._owned_uploads.discard(upload)
                with suppress(OSError): upload.unlink(missing_ok=True)

    def audio_speech(
        self,
        text: str,
        model: str,
        voice: str | None,
        out_path: str | Path,
        extra_fields: Optional[dict] = None,
    ) -> Path:
        """POST /audio/speech，把返回的音频字节写入 out_path，返回该路径。

        extra_fields 原样并入请求体，用于 omlx 扩展参数（音色克隆的
        ref_audio/ref_text——字段名已对照 omlx 源码 AudioSpeechRequest 核实）。
        """
        payload: dict[str, Any] = {
            "model": model,
            "input": text,
            "voice": voice,
            "response_format": "wav",
        }
        if extra_fields:
            payload.update(extra_fields)
        raw = self._post_json_bytes(
            "/audio/speech", payload, read_timeout=self.audio_timeout
        )
        wav_response_duration(raw)
        self._check_cancel()
        out = Path(out_path)
        temporary = None
        try:
            import tempfile
            out.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(prefix=".yt2zh-speech-", suffix=".wav", dir=out.parent, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(raw)
            self._check_cancel()
            os.replace(temporary, out)
        except OSError:
            raise OmlxError("无法保存 oMLX 配音产物，请检查权限和磁盘空间") from None
        finally:
            if temporary is not None:
                with suppress(OSError): temporary.unlink(missing_ok=True)
        return out

    def list_models(self) -> dict:
        """GET /models，返回 {"object": "list", "data": [...]}。"""
        payload = self._get_json("/models")
        inventory_model_ids(payload, self.service_name)
        return payload

    def list_voices(self, model: str) -> list[str]:
        """GET /audio/voices?model=...（omlx 扩展）：TTS 模型的预置音色清单。"""
        from urllib.parse import quote

        data = self._get_json(f"/audio/voices?model={quote(model, safe='')}")
        voices = data.get("voices")
        if not isinstance(voices, list) or any(not isinstance(voice, str) or not voice for voice in voices):
            raise OmlxError("oMLX 音色清单结构无效，请检查服务版本与配置")
        return voices

    # ------------------------------------------------------------------
    # 上传体积控制（omlx 转写上传默认上限 100MB，超出返回 413）
    # ------------------------------------------------------------------
    def _prepare_upload(self, audio_path: Path) -> Path:
        """超限 wav 自动转码为 m4a 再上传（ffmpeg 可用时）。

        1 小时 16kHz 单声道 wav ≈115MB > omlx 默认 100MB 上传上限；
        转码 m4a 后约为其 1/10。omlx 服务端对 m4a/视频容器走 ffmpeg 解码，
        不影响识别。ffmpeg 缺失时抛带操作建议的 OmlxError。
        转码函数可通过 ``transcoder`` 属性替换（测试注入）。
        """
        self._check_cancel()
        size = audio_path.stat().st_size
        if size <= AUDIO_UPLOAD_SOFT_LIMIT_BYTES:
            return audio_path
        transcoder = getattr(self, "transcoder", None)
        out = None
        try:
            if transcoder is not None:
                out = transcoder(audio_path)  # external adapter retains ownership
            else:
                out = _ffmpeg_transcode_m4a(audio_path, is_canceled=self.is_canceled)
                if out is not None: self._owned_uploads.add(out)
            self._check_cancel()
            if out is None or not 0 < out.stat().st_size < min(size, AUDIO_UPLOAD_HARD_LIMIT_BYTES + 1):
                raise OmlxError("转写音轨超过上传上限且转码失败或仍过大，请检查运行环境或 oMLX 的 max_audio_upload_size")
        except FileNotFoundError:
            if out is not None and out in self._owned_uploads:
                self._owned_uploads.discard(out)
                with suppress(OSError): out.unlink(missing_ok=True)
            raise OmlxError("大音轨需要转码压缩，当前转换工具或输入不可用；请检查运行环境或 oMLX 的 max_audio_upload_size") from None
        except BaseException:
            if out is not None and out in self._owned_uploads:
                self._owned_uploads.discard(out)
                with suppress(OSError): out.unlink(missing_ok=True)
            raise
        return out


# omlx 转写上传默认上限 100MB；留 10% 余量
AUDIO_UPLOAD_SOFT_LIMIT_BYTES = 90 * 1024 * 1024
AUDIO_UPLOAD_HARD_LIMIT_BYTES = 100 * 1024 * 1024

_MIME_BY_SUFFIX = {
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".mp4": "video/mp4",
}


def _mime_for(path: Path) -> str:
    return _MIME_BY_SUFFIX.get(path.suffix.lower(), "application/octet-stream")


def _ffmpeg_transcode_m4a(audio_path: Path, is_canceled=None) -> Optional[Path]:
    """Cancelable compression into a client-owned temporary file."""
    import shutil
    import subprocess
    import tempfile

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise FileNotFoundError("ffmpeg not found")
    # mkstemp 返回的 fd 必须显式关闭，否则每次转码泄漏一个描述符
    fd, tmp_name = tempfile.mkstemp(suffix=".m4a", prefix="yt2zh_upload_")
    os.close(fd)
    out = Path(tmp_name)
    proc = None
    keep = False
    from yt2zh.media_inspection import LOCAL_FORMATS, _stop_process
    deadline = time.monotonic() + 600
    try:
        if is_canceled is not None and is_canceled(): raise JobCanceledError()
        proc = subprocess.Popen(
            [ffmpeg, "-nostdin", "-v", "error", "-y", "-protocol_whitelist", "file",
             "-format_whitelist", LOCAL_FORMATS, "-i", str(audio_path), "-vn", "-c:a", "aac", "-b:a", "96k", str(out)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=(os.name == "posix"))
        while True:
            if is_canceled is not None and is_canceled(): raise JobCanceledError()
            if time.monotonic() >= deadline: raise OmlxError("转写音轨压缩超时，请检查输入文件或分段处理")
            try:
                code = proc.wait(timeout=.1)
                if code != 0: return None
                if is_canceled is not None and is_canceled(): raise JobCanceledError()
                keep = True
                return out
            except subprocess.TimeoutExpired:
                pass
    except OSError:
        raise OmlxError("无法启动音轨压缩工具，请检查运行环境") from None
    finally:
        if proc is not None: _stop_process(proc)
        if not keep:
            with suppress(OSError): out.unlink(missing_ok=True)
