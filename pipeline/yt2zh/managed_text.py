"""App-owned stdin/stdout text inference. Inspection never starts a worker."""
from __future__ import annotations

import atexit
import hashlib
import json
import os
from pathlib import Path
import secrets
import select
import subprocess
import threading
import time

from yt2zh.backends.omlx_client import OmlxClient, OmlxError
from yt2zh.errors import JobCanceledError
from yt2zh.managed_alignment import ManagedAlignmentProcess, _CALL_LOCK, _verify_runtime, runtime_python
from yt2zh.model_discovery import LinkedSnapshot
from yt2zh.text_model import MODEL_IDS, inspect_model, verify_model

CAPABILITIES = {"asr": "unsupported", "tts": "unsupported", "voice_clone": "unsupported", "chat": "declared"}
_LIMIT = 4 * 1024**2
_WORKERS = {}
_WORKERS_LOCK = threading.Lock()


def inspect_text(role, model_path=None):
    try:
        model = inspect_model(model_path, role=role)
    except LinkedSnapshot as error:
        return dict(available=False, role=role, issue="model_files", error=str(error))
    except (OSError, TypeError, ValueError, RuntimeError):
        model_id = MODEL_IDS.get(role)
        repo = {"translate": "mlx-community/Index-Translate-9B-MLX-mxfp8", "rewrite": "IndexTeam/Index-Homura-9B"}.get(role)
        return dict(available=False, role=role, issue="model_files", model_id=model_id,
                    error=f"未找到 {model_id or role} 的完整 safetensors 模型。请选择已有目录，或手动下载后重新检查。",
                    download_url=f"https://huggingface.co/{repo}" if repo else None)
    try:
        runtime_python()
    except (OSError, ValueError, OmlxError):
        return dict(available=False, role=role, issue="runtime", error="已找到文本模型，但 App 内置 MLX 运行环境不可用。")
    return dict(available=True, role=role, model_id=model["model_id"], model_path=model["model_path"],
                model_sha256=model["model_sha256"], installation_source=model.get("installation_source", "手动选择"),
                capabilities=dict(CAPABILITIES))


def _read_message(pipe, deadline, check_cancel, *, request_id=None, on_progress=None):
    line = bytearray()
    while time.monotonic() < deadline:
        check_cancel()
        if not select.select([pipe], [], [], .05)[0]:
            continue
        block = os.read(pipe.fileno(), min(65536, _LIMIT + 1 - len(line)))
        if not block:
            raise OSError("文本模型进程提前退出")
        line.extend(block)
        while (end := line.find(b"\n")) >= 0:
            if end >= _LIMIT:
                raise ValueError("文本模型响应过大")
            value = json.loads(line[:end])
            del line[:end + 1]
            if not isinstance(value, dict) or (request_id is not None and value.get("id") != request_id):
                raise ValueError("文本模型响应协议无效")
            if "progress" in value:
                if on_progress is None or set(value) != {"id", "progress"}:
                    raise ValueError("文本模型进度协议无效")
                on_progress(value["progress"])
                continue
            if line:
                raise ValueError("文本模型响应协议无效")
            return value
        if len(line) >= _LIMIT:
            raise ValueError("文本模型响应过大")
    raise TimeoutError("文本模型请求超时")


def _write_message(pipe, data, deadline, check_cancel):
    remaining = memoryview(data)
    while remaining and time.monotonic() < deadline:
        check_cancel()
        if select.select([], [pipe], [], .05)[1]:
            try:
                count = os.write(pipe.fileno(), remaining[:65536])
            except BlockingIOError:
                continue
            if not count:
                raise OSError("文本模型输入管道已关闭")
            remaining = remaining[count:]
    if remaining:
        raise TimeoutError("文本模型写入超时")


class ManagedTextProcess(ManagedAlignmentProcess):
    # All starts, calls, role changes and idle evictions are under _CALL_LOCK.
    def start(self, role, deadline, check_cancel):
        if self.process is not None and self.process.poll() is None:
            return self.process
        self.close()
        interpreter = runtime_python()
        _verify_runtime(interpreter, full=True)
        source = str(Path(__file__).resolve().parents[1])
        bootstrap = ("import sys;sys.path.insert(0," + repr(source) +
                     ");from yt2zh.text_worker import main;raise SystemExit(main())")
        binding = self.binding
        env = {k: os.environ[k] for k in ("HOME", "TMPDIR", "LANG", "LC_ALL") if k in os.environ}
        env.update(PATH="/usr/bin:/bin:/usr/sbin:/sbin", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                   HF_HUB_DISABLE_TELEMETRY="1", TOKENIZERS_PARALLELISM="false")
        self.process = subprocess.Popen([
            str(interpreter), "-I", "-B", "-c", bootstrap, "--role", role, "--model-id", binding.model_id,
            "--model-path", binding.local_model_path, "--model-sha256", binding.local_model_sha256,
            "--parent-pid", str(os.getpid())], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, close_fds=True, bufsize=0, env=env)
        os.set_blocking(self.process.stdin.fileno(), False)
        ready = _read_message(self.process.stdout, deadline, check_cancel)
        if (ready.get("ready") is not True or ready.get("protocol") != "yt2zh_text_v1"
                or ready.get("model") != binding.model_id):
            raise OmlxError("本机文本模型加载失败，请检查权重、内存和运行环境", error_kind="TEXT_MODEL_LOAD_FAILED")
        return self.process

    def idle(self):
        # Called exclusively by the owner of the shared native inference lock.
        return True


def close_text_workers():
    with _WORKERS_LOCK:
        for worker in _WORKERS.values():
            worker.close()
        _WORKERS.clear()


def _worker_for(binding, role):
    key = role, binding.local_model_path, binding.local_model_sha256
    with _WORKERS_LOCK:
        if key in _WORKERS:
            return _WORKERS[key]
    close_text_workers()
    # Some stages interleave rewrite, TTS and alignment. Reclaim weights before
    # loading text, retaining ownership of remote/busy operations and evidence.
    from yt2zh import managed_alignment, managed_audio
    for registry in (managed_audio, managed_alignment):
        with registry._WORKERS_LOCK:
            if any(not worker.idle() for worker in registry._WORKERS.values()):
                raise OmlxError("本机音频或对齐仍在推理，请稍后重试", error_kind="NATIVE_BUSY")
            for worker in registry._WORKERS.values():
                worker.close()
            registry._WORKERS.clear()
    with _WORKERS_LOCK:
        worker = ManagedTextProcess(binding)
        _WORKERS[key] = worker
        return worker


atexit.register(close_text_workers)


class NativeTextClient(OmlxClient):
    provider = "managed_mlx_text"
    service_name = "App 内置文本"

    def __init__(self, binding, role, **params):
        super().__init__(**params)
        self.binding = binding
        self.role = role
        self.cache_scope = secrets.token_hex(16)

    @property
    def origin(self):
        return "native-mlx-text://local-text/" + self.role

    def _open(self, *args, **kwargs):
        raise OmlxError("App 内置文本仅接受本机进程推理")

    def validate_configuration(self):
        try:
            verify_model(self.binding.local_model_path, self.binding.local_model_sha256, role=self.role)
        except (OSError, ValueError, TypeError, RuntimeError):
            raise OmlxError("本机文本权重缺失或已变化，请重新检查目录", error_kind="TEXT_MODEL_CHANGED") from None

    def chat_completions(self, messages, model, **kwargs):
        if model != self.binding.model_id or set(kwargs) - {"max_tokens", "temperature"}:
            raise OmlxError("本机文本请求含未支持的模型或参数")
        payload = {"model": model, "messages": messages, "max_tokens": kwargs.get("max_tokens", self.binding.max_tokens),
                   "temperature": kwargs.get("temperature", self.binding.temperature or 0)}
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        from yt2zh.text_worker import MAX_LINE_BYTES
        if len(raw) > MAX_LINE_BYTES - 192:
            raise OmlxError("本机文本请求超过大小上限")
        digest = hashlib.sha256(raw).hexdigest()
        identity = [self.provider, self.role, self.binding.local_model_sha256, digest]
        key = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
        operation_role = self.request_role if self.request_role != "inference" else self.role
        metadata = dict(role=operation_role, input_hash=digest, request_key=key, config_hash=self.request_config_hash)
        from yt2zh.request_state import inference_activity_sink
        from yt2zh.schemas import NativeTextMetrics
        activity_sink = inference_activity_sink()
        measure = bool(activity_sink or self.request_observer)
        request_id = secrets.token_hex(16)
        def emit_activity(metrics):
            if activity_sink:
                stage, emit = activity_sink
                emit(dict(type="inference", stage=stage, request_id=request_id, role=operation_role,
                          model=model, activity=metrics))
        finished = None
        first_token_ms = None
        def progress(value):
            nonlocal finished, first_token_ms
            metrics = NativeTextMetrics.model_validate(value).model_dump(exclude_none=True)
            if metrics["phase"] == "complete":
                finished = metrics
            elif metrics["phase"] in ("prefill", "generate"):
                if metrics["phase"] == "generate" and metrics.get("generated_tokens", 0) > 0 and first_token_ms is None:
                    first_token_ms = round((time.monotonic() - request_started) * 1000, 2)
                emit_activity(metrics)
            else:
                raise ValueError("文本模型进度阶段无效")
        def observe(phase, **fields):
            if self.request_observer:
                return self.request_observer(dict(metadata, phase=phase, **fields))
        self._check_cancel()
        while not _CALL_LOCK.acquire(timeout=.05):
            self._check_cancel()
        try:
            # Excludes waiting for the native queue. Includes validation, a cold
            # worker start and prefill until its first nonempty generation event.
            request_started = time.monotonic()
            attempt = observe("prepared", native_model={"model_id": model, "weights_sha256": self.binding.local_model_sha256})
            if attempt is not None:
                metadata["attempt_id"] = attempt
            sent = False
            worker = None
            try:
                self._check_cancel()
                self.validate_configuration()
                worker = _worker_for(self.binding, self.role)
                deadline = time.monotonic() + self.timeout
                if worker.process is None or worker.process.poll() is not None:
                    emit_activity({"phase": "loading"})
                child = worker.start(self.role, deadline, self._check_cancel)
                wire = json.dumps(dict(payload, id=request_id, cache_scope=self.cache_scope,
                                       progress=measure), separators=(",", ":"), allow_nan=False).encode() + b"\n"
                self._check_cancel()
                observe("sent")
                sent = True
                _write_message(child.stdin, wire, deadline, self._check_cancel)
                reply = _read_message(child.stdout, deadline, self._check_cancel, request_id=request_id,
                                      on_progress=progress if measure else None)
                if reply.get("ok") is False and isinstance(reply.get("error"), dict):
                    codes = {"TEXT_CONTEXT_LIMIT": "文本超过模型上下文，请缩短输入或调整输出预算",
                             "TEXT_REQUEST_INVALID": "本机文本请求的消息或参数无效",
                             "TEXT_GENERATION_FAILED": "文本模型生成失败，请检查模型文件和可用内存"}
                    code = reply["error"].get("code")
                    if not isinstance(code, str) or code not in codes:
                        code = "TEXT_GENERATION_FAILED"
                    state = "unknown" if code == "TEXT_GENERATION_FAILED" else "rejected"
                    raise OmlxError(codes[code], execution_state=state, error_kind=code)
                response = reply.get("response")
                if reply.get("ok") is not True or not isinstance(response, dict) or response.get("model") != model:
                    raise ValueError("文本模型返回无效响应")
            except (OSError, ValueError, RecursionError, JobCanceledError, OmlxError) as error:
                emit_activity({"phase": "stopped"})
                if worker:
                    worker.close()
                state = "rejected" if isinstance(error, OmlxError) and error.execution_state == "rejected" else "unknown" if sent else "not_sent"
                observe(state)
                if isinstance(error, JobCanceledError):
                    raise
                if isinstance(error, OmlxError):
                    error.execution_state = state
                    raise
                raise OmlxError("本机文本请求超时或进程中断" if sent else "本机文本运行环境启动失败",
                                execution_state=state, error_kind="TEXT_WORKER_FAILED") from None
            usage = {name: finished[name] for name in ("prompt_tokens", "generated_tokens", "cached_tokens")
                     if finished is not None and name in finished}
            reported_usage = response.get("usage")
            if isinstance(reported_usage, dict):
                peak = reported_usage.pop("worker_peak_bytes", None)
                if type(peak) is int and peak > 0:
                    usage["worker_peak_bytes"] = peak
            if first_token_ms is not None:
                usage["first_token_ms"] = first_token_ms
            observe("received", **({"native_usage": usage} if usage else {}))
            if finished is not None:
                emit_activity(finished)
            return response
        finally:
            _CALL_LOCK.release()
