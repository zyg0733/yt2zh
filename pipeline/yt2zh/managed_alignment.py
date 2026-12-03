"""Lifecycle for a project-owned, offline MLX alignment process.

Only an inference call starts the child. Read-only inspection and task queries
never construct a runner, load weights, or start a process. Ephemeral transport
details are excluded from all persisted inference identities.
"""
from __future__ import annotations

import atexit
from collections import deque
import json
import os
from pathlib import Path
import secrets
import select
import subprocess
import sys
import threading
import time

from yt2zh.alignment_model import inspect_model, verify_model
from yt2zh.model_discovery import LinkedSnapshot
from yt2zh.backends.omlx_client import OmlxClient, OmlxError
from yt2zh.errors import JobCanceledError
from yt2zh.release_mode import is_bundled

_WORKERS: dict[tuple, "ManagedAlignmentProcess"] = {}
_WORKERS_LOCK = threading.Lock()
_CALL_LOCK = threading.Lock()


def runtime_python() -> Path:
    if is_bundled():
        candidate = Path(sys.prefix).parent / "alignment-runtime/bin/python3"
    else:
        override = os.environ.get("YT2ZH_ALIGNMENT_PYTHON")
        candidate = Path(override) if override else Path(__file__).resolve().parents[2] / "build/alignment-runtime/bin/python3"
    if not candidate.is_absolute() or not candidate.is_file():
        raise OmlxError("本机字幕对齐运行环境缺失，请使用包含 MLX 对齐运行时的测试版", error_kind="ALIGNMENT_RUNTIME_MISSING")
    _verify_runtime(candidate, full=False)
    return candidate


def _verify_runtime(candidate, *, full):
    from yt2zh.alignment_runtime_integrity import verify_alignment_runtime, MANIFEST
    root = candidate.parent.parent
    if is_bundled() or (root / MANIFEST).exists():
        try:
            verify_alignment_runtime(candidate, full=full,
                source_root=Path(__file__).parent if is_bundled() else None)
        except (OSError, ValueError):
            raise OmlxError("本机字幕对齐运行环境校验失败，请重新安装完整测试版", error_kind="ALIGNMENT_RUNTIME_INVALID") from None


def inspect_alignment(model_path=None) -> dict:
    try:
        result = inspect_model(model_path)
    except LinkedSnapshot as error:
        return {"available": False, "issue": "model_files", "error": str(error)}
    except (OSError, ValueError, TypeError):
        return {"available": False, "issue": "model_files",
                "error": "未找到完整的 Qwen3 ForcedAligner，请选择已下载的模型目录。"}
    try:
        runtime_python()
    except (OSError, ValueError, OmlxError, TypeError):
        return {"available": False, "issue": "runtime",
                "error": "已找到对齐模型，但当前版本缺少本机 MLX 对齐运行环境。"}
    return {"available": True, **{key: result[key] for key in
            ("model_path", "model_id", "model_sha256", "installation_source") if key in result}}


class ManagedAlignmentProcess:
    def __init__(self, binding):
        self.binding = binding
        self._lock = threading.Lock()
        self.process = None
        self.base_url = None
        self.token = None
        self._stderr = deque(maxlen=16)
        self._stderr_thread = None
        self.last_error = None
        self.last_exit_code = None

    def idle(self):
        """A health observation only; never starts, unloads or kills a model."""
        if self.process is None or self.process.poll() is not None:
            return True
        import http.client
        from urllib.parse import urlsplit
        connection = None
        try:
            target = urlsplit(self.base_url)
            connection = http.client.HTTPConnection(target.hostname, target.port, timeout=1)
            connection.request("GET", "/health", headers={"Authorization": "Bearer " + self.token})
            response = connection.getresponse()
            status = json.loads(response.read(8193))
            return (response.status == 200 and isinstance(status, dict)
                    and status.get("worker_protocol") == "yt2zh_known_text_v1"
                    and status.get("model_id") == self.binding.model_id and status.get("busy") is False)
        except (OSError, ValueError, TypeError, http.client.HTTPException):
            return False
        finally:
            if connection is not None: connection.close()

    def start(self, check_cancel=lambda: None):
        with self._lock:
            check_cancel()
            if self.process is not None and self.process.poll() is None:
                return self.base_url, self.token
            # A child ending during an earlier inference must never trigger a
            # replay here: request_state blocks that operation before a new POST.
            self.close()
            try: verify_model(self.binding.local_model_path, self.binding.local_model_sha256)
            except (OSError, ValueError, TypeError):
                self.last_error = "ALIGNMENT_MODEL_CHANGED"
                raise OmlxError("本机对齐模型缺失或已变化，请重新检查已下载模型目录", error_kind="ALIGNMENT_MODEL_CHANGED") from None
            try:
                interpreter = runtime_python()
                _verify_runtime(interpreter, full=True)
            except OmlxError as error:
                self.last_error = error.error_kind
                raise
            pipeline = str(Path(__file__).resolve().parents[1])
            bootstrap = "import sys;sys.path.insert(0," + repr(pipeline) + ");from yt2zh.alignment_worker import main;raise SystemExit(main())"
            env = {key: os.environ[key] for key in ("HOME", "TMPDIR", "LANG", "LC_ALL") if key in os.environ}
            self.token = secrets.token_urlsafe(32)
            env.update(PATH="/usr/bin:/bin:/usr/sbin:/sbin", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                       HF_HUB_DISABLE_TELEMETRY="1", TOKENIZERS_PARALLELISM="false", YT2ZH_ALIGNMENT_TOKEN=self.token)
            command = [str(interpreter), "-I", "-B", "-c", bootstrap, "--model-path", self.binding.local_model_path,
                       "--model-id", self.binding.model_id, "--model-sha256", self.binding.local_model_sha256,
                       "--parent-pid", str(os.getpid()), "--port", "0"]
            try:
                self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, env=env, close_fds=True, bufsize=0)
                child = self.process
                def drain():
                    for line in iter(child.stderr.readline, b""):
                        # Keep only short protocol diagnostics. Raw dependency
                        # tracebacks can contain paths or source text.
                        try: row = json.loads(line[:4096])
                        except (ValueError, UnicodeError): continue
                        if isinstance(row, dict) and row.get("event") in {"startup_failed", "model_load_failed", "alignment_failed"}:
                            entry = {"event": row["event"]}
                            for key in ("code", "error_type"):
                                value = row.get(key)
                                if isinstance(value, str) and value.isascii() and value.replace('_', '').isalnum() and len(value) <= 64:
                                    entry[key] = value
                            self._stderr.append(entry)
                self._stderr_thread = threading.Thread(target=drain, name="yt2zh-alignment-stderr", daemon=True)
                self._stderr_thread.start()
                deadline, raw = time.monotonic() + 45, bytearray()
                while time.monotonic() < deadline:
                    check_cancel()
                    if self.process.poll() is not None: raise ValueError("child_exited")
                    if select.select([self.process.stdout], [], [], 0.05)[0]:
                        chunk = os.read(self.process.stdout.fileno(), 4097 - len(raw))
                        if not chunk: raise ValueError("stdout_closed")
                        raw.extend(chunk)
                        if len(raw) > 4096: raise ValueError("ready_too_large")
                        if b"\n" not in raw: continue
                        row = json.loads(bytes(raw).split(b"\n", 1)[0])
                        if not isinstance(row, dict): raise ValueError("invalid_ready_shape")
                        from urllib.parse import urlsplit
                        endpoint = urlsplit(row.get("base_url", ""))
                        if (row.get("event") != "ready" or row.get("worker_protocol") != "yt2zh_known_text_v1" or row.get("pid") != self.process.pid
                                or row.get("model_id") != self.binding.model_id or endpoint.scheme != "http"
                                or endpoint.hostname != "127.0.0.1" or not endpoint.port
                                or endpoint.path != "/v1" or endpoint.query or endpoint.fragment or endpoint.username is not None or endpoint.password is not None):
                            raise ValueError("invalid_ready")
                        self.base_url = row["base_url"]
                        self.last_error = None
                        return self.base_url, self.token
                raise ValueError("startup_timeout")
            except JobCanceledError:
                self.close()
                raise
            except (OSError, ValueError, TypeError, UnicodeError, KeyError):
                self.last_error = "ALIGNMENT_START_FAILED"
                self.close()
                raise OmlxError("本机字幕对齐服务启动失败，请导出启动诊断日志", error_kind="ALIGNMENT_START_FAILED") from None

    def close(self):
        child, self.process = self.process, None
        self.base_url, self.token = None, None
        if child is None: return
        if child.stdin:
            try: child.stdin.close()
            except OSError: pass
        if child.poll() is None:
            child.terminate()
            try: child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
        self.last_exit_code = child.poll()
        if self._stderr_thread is not None and self._stderr_thread is not threading.current_thread():
            self._stderr_thread.join(timeout=1)
        for pipe in (child.stdout, child.stderr):
            if pipe:
                try: pipe.close()
                except OSError: pass


def worker_for(binding):
    # The inference caller holds _CALL_LOCK. Never wait on network/exit while
    # holding the short registry lock used by read-only diagnostics.
    key = (binding.local_model_path, binding.local_model_sha256, binding.model_id)
    with _WORKERS_LOCK:
        if key in _WORKERS: return _WORKERS[key]
        previous = tuple(_WORKERS.items())
    if any(not worker.idle() for _, worker in previous):
        raise OmlxError("本机对齐服务仍在处理上一任务，请等待完成后再更换模型目录", error_kind="ALIGNMENT_BUSY")
    for _, worker in previous: worker.close()
    with _WORKERS_LOCK:
        if tuple(_WORKERS.items()) != previous:
            raise OmlxError("本机对齐进程状态已变化，请重试", error_kind="ALIGNMENT_BUSY")
        _WORKERS.clear()
        return _WORKERS.setdefault(key, ManagedAlignmentProcess(binding))


def close_alignment_workers():
    with _WORKERS_LOCK:
        values = list(_WORKERS.values())
        _WORKERS.clear()
    for worker in values: worker.close()


def alignment_diagnostics():
    with _WORKERS_LOCK:
        workers = list(_WORKERS.values())
    return [{"state": "running" if worker.process is not None and worker.process.poll() is None else "stopped",
             "exit_code": worker.last_exit_code, "error_code": worker.last_error,
             "events": list(worker._stderr)} for worker in workers]


atexit.register(close_alignment_workers)


class NativeAlignmentClient(OmlxClient):
    provider = "native_mlx"
    service_name = "本机字幕对齐"

    def __init__(self, binding, **params):
        super().__init__(**params)
        self.binding = binding

    def validate_configuration(self):
        try: verify_model(self.binding.local_model_path, self.binding.local_model_sha256)
        except (OSError, ValueError, TypeError):
            raise OmlxError("本机对齐模型缺失或已变化，请重新检查模型目录", error_kind="ALIGNMENT_MODEL_CHANGED") from None

    @property
    def timestamp_quantum_ms(self):
        return verify_model(self.binding.local_model_path, self.binding.local_model_sha256)["timestamp_quantum_ms"]

    def _inspect_http_error(self, request, status):
        return request.selector == "/v1/audio/transcriptions"

    def _http_error_hint(self, raw):
        try: code = json.loads(raw).get("error", {}).get("code")
        except (ValueError, TypeError, AttributeError): return None
        hints = {"ALIGNMENT_MODEL_LOAD_FAILED": "本机对齐模型加载失败，请导出对齐服务诊断",
                 "ALIGNMENT_INFERENCE_FAILED": "本机对齐推理失败，原请求已保留，请查看对齐服务诊断",
                 "ALIGNMENT_BUSY": "本机对齐服务仍在处理上一请求，请等待完成后再执行",
                 "MODEL_FILES_CHANGED": "本机对齐模型文件已变化，请重新检查模型目录"}
        return hints.get(code)

    @property
    def origin(self):
        return "native-mlx://local-alignment"

    def _open(self, request, read_timeout=None, max_bytes=4 * 1024 * 1024):
        if request.get_method() != "POST" or request.selector != "/v1/audio/transcriptions":
            raise OmlxError("本机对齐传输仅接受明确的已知文本对齐请求")
        while not _CALL_LOCK.acquire(timeout=0.05): self._check_cancel()
        try:
            self._check_cancel()
            return self._owned_open(request, read_timeout, max_bytes)
        finally: _CALL_LOCK.release()

    def _owned_open(self, request, read_timeout, max_bytes):
        from yt2zh.managed_text import close_text_workers
        close_text_workers()
        endpoint, token = worker_for(self.binding).start(self._check_cancel)
        from urllib.parse import urlsplit
        selected = urlsplit(endpoint)
        self._scheme, self._host, self._port = selected.scheme, selected.hostname, selected.port
        # Rebuild the URL because the multipart request was constructed before
        # the worker started. Its path/body, durable identity and observer stay.
        import urllib.request
        redirected = urllib.request.Request(endpoint + request.selector.removeprefix("/v1"), data=request.data,
            headers={k: v for k, v in request.header_items() if k.lower() not in {"authorization", "host"}}, method=request.get_method())
        redirected.add_header("Authorization", "Bearer " + token)
        if hasattr(request, "inference_input_hash"):
            redirected.inference_input_hash = request.inference_input_hash
        return super()._open(redirected, read_timeout=read_timeout, max_bytes=max_bytes)
