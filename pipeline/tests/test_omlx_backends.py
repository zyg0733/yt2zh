"""omlx 后端测试：线程内假 omlx 服务（stdlib http.server）+ 真实 OmlxClient。

覆盖：
- 请求 payload 正确性（model / timestamp_granularities / enable_thinking=false）
- verbose_json → 契约 Segment 映射（含词级时间戳、缺 words 回退）
- TTS 音频写盘 + stdlib wave 时长、克隆扩展字段与 422 回退
- 连接失败的 OmlxError 提示文案
- factory 三种模式 + mock 向后兼容
"""

from __future__ import annotations

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from yt2zh import wavutil
from yt2zh.backends.base import Backends
from yt2zh.backends.factory import build_backends
from yt2zh.backends.omlx_asr import OmlxASR
from yt2zh.backends.omlx_client import OmlxClient, OmlxError
from yt2zh.backends.omlx_translate import OmlxTranslate
from yt2zh.backends.omlx_tts import OmlxTTS
from yt2zh.schemas import JobOptions, Segment, Word

from conftest import make_test_wav

# ---------------------------------------------------------------------------
# 假 omlx 服务
# ---------------------------------------------------------------------------

_TRANSCRIPT_VERBOSE = {
    "text": "Hello world. Second sentence here.",
    "segments": [
        {
            "id": 0,
            "start": 0.0,
            "end": 1.5,
            "text": " Hello world.",
            "words": [
                {"word": " Hello", "start": 0.0, "end": 0.6},
                {"word": " world.", "start": 0.6, "end": 1.5},
            ],
        },
        {
            "id": 1,
            "start": 2.0,
            "end": 4.0,
            "text": " Second sentence here.",
            "words": [
                {"word": " Second", "start": 2.0, "end": 2.8},
                {"word": " sentence", "start": 2.8, "end": 3.5},
                {"word": " here.", "start": 3.5, "end": 4.0},
            ],
        },
    ],
}


def _parse_multipart(body: bytes, content_type: str) -> tuple[dict, dict]:
    """极简 multipart 解析：返回 (fields: {name: [values]}, files: {name: (filename, bytes)})。"""
    boundary = content_type.split("boundary=", 1)[1].strip().encode()
    fields: dict[str, list[str]] = {}
    files: dict[str, tuple[str, bytes]] = {}
    for part in body.split(b"--" + boundary):
        part = part.strip(b"\r\n")
        if not part or part == b"--":
            continue
        head, _, content = part.partition(b"\r\n\r\n")
        disposition = next(
            (ln for ln in head.decode("utf-8", "replace").split("\r\n")
             if ln.lower().startswith("content-disposition")),
            "",
        )
        name = disposition.split('name="', 1)[1].split('"', 1)[0]
        if 'filename="' in disposition:
            filename = disposition.split('filename="', 1)[1].split('"', 1)[0]
            files[name] = (filename, content)
        else:
            fields.setdefault(name, []).append(content.decode("utf-8", "replace"))
    return fields, files


class FakeOmlxHandler(BaseHTTPRequestHandler):
    """实现 omlx 的四个 OpenAI 兼容端点（固定 JSON/wav 响应）。"""

    def log_message(self, *args):  # 静音
        pass

    # -- 响应辅助 ------------------------------------------------------
    def _json(self, obj: dict, status: int = 200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _bytes(self, data: bytes, content_type: str, status: int = 200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", 0))
        return self.rfile.read(length)

    # -- 端点 ----------------------------------------------------------
    def do_GET(self):
        srv = self.server  # type: ignore[assignment]
        if getattr(srv, "override", None) is not None:
            srv.requests.append(("GET", self.path, None, dict(self.headers)))
            srv.override(self, b"")
            return
        if self.path == "/v1/models":
            srv.requests.append(("GET", self.path, None, dict(self.headers)))
            self._json(
                {
                    "object": "list",
                    "data": [
                        {"id": "mlx-community/whisper-large-v3-turbo", "object": "model"},
                        {"id": "mlx-community/Qwen3-14B-4bit", "object": "model"},
                        {"id": "mlx-community/Qwen3-TTS-1.7B-Base-4bit", "object": "model"},
                    ],
                }
            )
        elif self.path.startswith("/v1/audio/voices"):
            srv.requests.append(("GET", self.path, None, dict(self.headers)))
            self._json({"model": "stub", "voices": ["Cherry", "Ryan"]})
        else:
            self._json({"error": {"message": "not found"}}, status=404)

    def do_POST(self):
        srv = self.server  # type: ignore[assignment]
        body = self._read_body()
        if getattr(srv, "override", None) is not None:
            srv.requests.append(("POST", self.path, body, dict(self.headers)))
            srv.override(self, body)
            return
        if self.path == "/v1/chat/completions":
            payload = json.loads(body.decode("utf-8"))
            srv.requests.append(("POST", self.path, payload, dict(self.headers)))
            content = self._chat_reply(payload)
            self._json(
                {
                    "id": "chatcmpl-fake",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": content},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                }
            )
        elif self.path == "/v1/audio/transcriptions":
            fields, files = _parse_multipart(body, self.headers["Content-Type"])
            srv.requests.append(
                ("POST", self.path, {"fields": fields, "files": files}, dict(self.headers))
            )
            resp = json.loads(json.dumps(_TRANSCRIPT_VERBOSE))  # deep copy
            if not srv.with_words:
                for seg in resp["segments"]:
                    seg.pop("words", None)
            self._json(resp)
        elif self.path == "/v1/audio/speech":
            payload = json.loads(body.decode("utf-8"))
            srv.requests.append(("POST", self.path, payload, dict(self.headers)))
            if "ref_audio" in payload and not srv.accept_clone:
                self._json(
                    {"error": {"message": "unknown field ref_audio"}},
                    status=srv.clone_reject_status,
                )
                return
            seconds = 0.5 + 0.05 * len(payload.get("input", ""))
            samples = wavutil.sine(seconds, freq=220.0, amp=0.2)
            import io
            import wave

            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(wavutil.DEFAULT_SR)
                wf.writeframes(samples.tobytes())
            self._bytes(buf.getvalue(), "audio/wav")
        else:
            self._json({"error": {"message": "not found"}}, status=404)

    @staticmethod
    def _chat_reply(payload: dict) -> str:
        system = payload["messages"][0]["content"]
        user = payload["messages"][-1]["content"]
        if '"summary"' in system:
            return json.dumps(
                {
                    "summary": "测试摘要",
                    "terms": ([{"en": "neural network", "zh": "神经网络"}] if "neural network" in user.casefold() else []),
                },
                ensure_ascii=False,
            )
        numbered = [ln for ln in user.splitlines() if ln.strip()]
        if numbered and all(
            ln.strip().split(".", 1)[0].strip().isdigit() for ln in numbered
        ):
            return "\n".join(f"{i}. 第{i}句中文译文" for i in range(1, len(numbered) + 1))
        return "压缩后的中文"


@pytest.fixture()
def fake_omlx():
    """线程内假 omlx 服务；yield (base_url, server)。"""
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeOmlxHandler)
    # ThreadingMixIn defaults request threads to non-daemon and waits for them in
    # server_close().  A host/container can therefore print a full PASS summary
    # and still keep pytest alive during interpreter teardown.  These request
    # workers are disposable test infrastructure, so never let them own process
    # lifetime.
    server.daemon_threads = True
    server.block_on_close = False
    server.requests = []  # type: ignore[attr-defined]
    server.with_words = True  # type: ignore[attr-defined]
    server.accept_clone = True  # type: ignore[attr-defined]
    server.clone_reject_status = 422  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    yield f"http://127.0.0.1:{port}/v1", server
    server.shutdown()
    thread.join(timeout=5)
    server.server_close()


def _client(fake_omlx) -> OmlxClient:
    base_url, _ = fake_omlx
    return OmlxClient(base_url=base_url, timeout=10.0)


# ---------------------------------------------------------------------------
# ASR
# ---------------------------------------------------------------------------


def test_transcriptions_payload_and_segment_mapping(fake_omlx, tmp_path):
    base_url, server = fake_omlx
    audio = make_test_wav(tmp_path / "in.wav", seconds=2.0)
    asr = OmlxASR(model="whisper-large-v3-turbo", client=_client(fake_omlx))

    segments = asr.transcribe(audio)

    # 请求 payload：multipart fields
    method, path, body, _ = server.requests[-1]
    assert path == "/v1/audio/transcriptions"
    fields = body["fields"]
    assert fields["model"] == ["whisper-large-v3-turbo"]
    assert fields["response_format"] == ["verbose_json"]
    assert fields["timestamp_granularities[]"] == ["word", "segment"]
    # omlx 扩展字段（已对照源码核实）：词级时间戳开关
    assert fields["word_timestamps"] == ["true"]
    assert body["files"]["file"][0] == "in.wav"

    # verbose_json → 契约 Segment（id 从 1 开始，词级时间戳映射）
    assert len(segments) == 2
    s1 = segments[0]
    assert s1.id == 1 and s1.start == 0.0 and s1.end == 1.5
    assert s1.text == "Hello world."
    assert [w.text for w in s1.words] == ["Hello", "world."]
    assert s1.words[1].start == 0.6 and s1.words[1].end == 1.5
    assert isinstance(s1.words[0], Word)
    assert segments[1].id == 2 and len(segments[1].words) == 3


def test_transcriptions_without_words_falls_back_to_segment_level(fake_omlx, tmp_path):
    base_url, server = fake_omlx
    server.with_words = False
    audio = make_test_wav(tmp_path / "in.wav", seconds=2.0)
    asr = OmlxASR(client=_client(fake_omlx))

    segments = asr.transcribe(audio)

    assert len(segments) == 2
    for seg in segments:
        assert seg.words == []  # 缺 words 字段：只用段级时间戳
        assert seg.end > seg.start
        assert seg.text


# ---------------------------------------------------------------------------
# 翻译
# ---------------------------------------------------------------------------

_SEGMENTS = [
    Segment(id=i, start=float(i), end=float(i) + 1.0, text=text)
    for i, text in enumerate(
        ["First sentence about a neural network.", "Second sentence.", "Third sentence."], start=1
    )
]


def test_summarize_terms_payload_and_enable_thinking(fake_omlx):
    _, server = fake_omlx
    tr = OmlxTranslate(
        model="mlx-community/Qwen3-14B-4bit", client=_client(fake_omlx)
    )
    data = tr.summarize_terms(_SEGMENTS)

    assert data["summary"] == "测试摘要"
    assert data["terms"] == [{"en": "neural network", "zh": "神经网络"}]

    _, path, payload, _ = server.requests[-1]
    assert path == "/v1/chat/completions"
    assert payload["model"] == "mlx-community/Qwen3-14B-4bit"
    # Qwen3 系：extra body 关闭 thinking
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert payload["messages"][0]["role"] == "system"
    assert payload["messages"][1]["role"] == "user"


def test_enable_thinking_only_for_qwen3(fake_omlx):
    _, server = fake_omlx
    tr = OmlxTranslate(model="mlx-community/other-model", client=_client(fake_omlx))
    tr.rewrite_shorter("一段很长的中文译文需要压缩", 10)
    _, _, payload, _ = server.requests[-1]
    assert "chat_template_kwargs" not in payload


def test_translate_batch_aligned(fake_omlx):
    tr = OmlxTranslate(client=_client(fake_omlx))
    terms = {"terms": [{"en": "x", "zh": "y"}], "context": {"prev": [], "next": []}}
    out = tr.translate(_SEGMENTS, terms, max_chars=20)
    assert len(out) == len(_SEGMENTS)  # 句数对齐
    assert [s.text_zh for s in out] == ["第1句中文译文", "第2句中文译文", "第3句中文译文"]
    assert out[0].id == _SEGMENTS[0].id  # 其余字段保留


def test_rewrite_shorter(fake_omlx):
    tr = OmlxTranslate(client=_client(fake_omlx))
    assert tr.rewrite_shorter("一段很长的中文译文", 10) == "压缩后的中文"


# ---------------------------------------------------------------------------
# TTS
# ---------------------------------------------------------------------------


def test_tts_speech_writes_wav_and_duration(fake_omlx, tmp_path):
    _, server = fake_omlx
    tts = OmlxTTS(model="Qwen3-TTS-1.7B-CustomVoice-8bit", voice="Cherry", client=_client(fake_omlx))
    out = tmp_path / "seg.wav"

    duration = tts.synthesize("你好世界", out, None, None)

    assert out.exists()
    expected = 0.5 + 0.05 * len("你好世界")
    assert abs(duration - expected) < 0.01
    assert abs(wavutil.wav_duration(out) - duration) < 0.01

    _, path, payload, _ = server.requests[-1]
    assert path == "/v1/audio/speech"
    assert payload["model"] == "Qwen3-TTS-1.7B-CustomVoice-8bit"
    assert payload["voice"] == "Cherry"
    assert payload["input"] == "你好世界"
    assert payload["response_format"] == "wav"
    assert "ref_audio" not in payload


def test_tts_clone_sends_reference_fields(fake_omlx, tmp_path):
    _, server = fake_omlx
    ref = make_test_wav(tmp_path / "ref.wav", seconds=1.0)
    tts = OmlxTTS(client=_client(fake_omlx))
    out = tmp_path / "seg.wav"

    tts.synthesize("克隆音色测试", out, ref, "参考文本")

    _, _, payload, _ = server.requests[-1]
    assert base64.b64decode(payload["ref_audio"]) == ref.read_bytes()
    assert payload["ref_text"] == "参考文本"


def test_tts_clone_422_falls_back_to_preset_voice(fake_omlx, tmp_path, caplog):
    _, server = fake_omlx
    server.accept_clone = False
    ref = make_test_wav(tmp_path / "ref.wav", seconds=1.0)
    tts = OmlxTTS(model="Qwen3-TTS-1.7B-CustomVoice-8bit", voice="Cherry", client=_client(fake_omlx))
    out = tmp_path / "seg.wav"

    with caplog.at_level("WARNING"):
        duration = tts.synthesize("克隆回退测试", out, ref, "参考文本")

    assert out.exists() and duration > 0
    assert any("422" in r.message or "克隆" in r.message for r in caplog.records)
    # 两次请求：第一次带克隆字段被拒，第二次回退为预置 voice
    payloads = [pl for m, p, pl, _ in server.requests if p == "/v1/audio/speech"]
    assert len(payloads) == 2
    assert "ref_audio" in payloads[0]
    assert "ref_audio" not in payloads[1]
    assert payloads[1]["voice"] == "Cherry"


@pytest.mark.parametrize("temperature", [None, 0.0, 0.3])
def test_factory_tts_temperature_reaches_clone_json_body(fake_omlx, tmp_path, temperature):
    from yt2zh.providers import local_service_config

    endpoint, server = fake_omlx
    services = local_service_config()
    services.profile("tts").base_url = endpoint
    services.profile("tts").credential_env = None
    services.roles["tts"].temperature = temperature
    options = JobOptions(backend_mode="omlx", services=services)
    backend = build_backends(options).tts
    reference = make_test_wav(tmp_path / "reference.wav", seconds=1.0)

    backend.synthesize("我想要的不只是即时生成的软件。", tmp_path / "candidate.wav", reference, "参考原文")

    payloads = [body for _, path, body, _ in server.requests if path == "/v1/audio/speech"]
    assert len(payloads) == 1
    payload = payloads[0]
    assert payload["input"] == "我想要的不只是即时生成的软件。"
    assert base64.b64decode(payload["ref_audio"]) == reference.read_bytes()
    assert payload["ref_text"] == "参考原文"
    assert payload["language"] == "Chinese"
    assert payload["voice"] is None
    if temperature is None:
        assert "temperature" not in payload
    else:
        assert payload["temperature"] == temperature


@pytest.mark.parametrize("temperature", [None, 0.0, 0.3])
def test_tts_temperature_reaches_preset_json_without_clone(fake_omlx, tmp_path, temperature):
    _, server = fake_omlx
    backend = OmlxTTS(model="Qwen3-TTS-1.7B-CustomVoice-8bit", client=_client(fake_omlx), temperature=temperature)

    backend.synthesize("输入原文保持不变。", tmp_path / "preset.wav", None, None)

    payloads = [body for _, path, body, _ in server.requests if path == "/v1/audio/speech"]
    assert len(payloads) == 1 and payloads[0]["input"] == "输入原文保持不变。"
    assert "ref_audio" not in payloads[0] and payloads[0]["voice"] == "Cherry"
    if temperature is None:
        assert "temperature" not in payloads[0]
    else:
        assert payloads[0]["temperature"] == temperature


@pytest.mark.parametrize("temperature", [0.0, 0.3])
def test_explicit_clone_rejection_preserves_temperature_on_preset_fallback(fake_omlx, tmp_path, temperature):
    _, server = fake_omlx
    server.accept_clone = False
    reference = make_test_wav(tmp_path / "reference.wav", seconds=1.0)
    backend = OmlxTTS(model="Qwen3-TTS-1.7B-CustomVoice-8bit", client=_client(fake_omlx),
                     language="zh", temperature=temperature)

    backend.synthesize("克隆字段拒绝后的同一原文。", tmp_path / "preset.wav", reference, "参考原文")

    payloads = [body for _, path, body, _ in server.requests if path == "/v1/audio/speech"]
    assert len(payloads) == 2
    assert "ref_audio" in payloads[0] and "ref_audio" not in payloads[1]
    assert payloads[1]["voice"] == "Cherry"
    assert all(body["input"] == "克隆字段拒绝后的同一原文。"
               and body["temperature"] == temperature and body["language"] == "Chinese" for body in payloads)


# ---------------------------------------------------------------------------
# 客户端通用行为
# ---------------------------------------------------------------------------


def test_list_models(fake_omlx):
    _, server = fake_omlx
    client = OmlxClient(base_url=fake_omlx[0], api_key="k-test", timeout=10.0)
    data = client.list_models()
    ids = [m["id"] for m in data["data"]]
    assert "mlx-community/Qwen3-14B-4bit" in ids
    # Bearer header
    _, _, _, headers = server.requests[-1]
    assert headers.get("Authorization") == "Bearer k-test"


def test_connection_error_hint():
    # 端口 1 必然连接失败
    client = OmlxClient(base_url="http://127.0.0.1:1/v1", timeout=2.0)
    with pytest.raises(OmlxError) as exc_info:
        client.list_models()
    msg = str(exc_info.value)
    assert "oMLX" in msg
    assert "认证配置" in msg
    assert exc_info.value.status is None


def test_http_error_carries_status(fake_omlx):
    client = _client(fake_omlx)
    with pytest.raises(OmlxError) as exc_info:
        client._get_json("/nope")
    assert exc_info.value.status == 404


def test_env_base_url_override(fake_omlx, monkeypatch):
    monkeypatch.setenv("OMLX_BASE_URL", fake_omlx[0])
    client = OmlxClient(timeout=10.0)
    assert client.base_url == fake_omlx[0]
    assert client.list_models()["object"] == "list"


# ---------------------------------------------------------------------------
# factory
# ---------------------------------------------------------------------------


def test_factory_omlx_mode(monkeypatch):
    monkeypatch.delenv("YT2ZH_MOCK", raising=False)
    backends = build_backends(JobOptions(backend_mode="omlx"))
    assert isinstance(backends, Backends)
    assert isinstance(backends.asr, OmlxASR)
    assert isinstance(backends.translator, OmlxTranslate)
    assert isinstance(backends.tts, OmlxTTS)
    assert backends.separator is None  # separate_vocals 默认关


def test_factory_rejects_embedded_before_optional_model_imports(monkeypatch):
    monkeypatch.delenv("YT2ZH_MOCK", raising=False)
    import builtins
    original_import = builtins.__import__
    def guarded_import(name, *args, **kwargs):
        if name in {"yt2zh.backends.mlx_lm_translate", "yt2zh.backends.mlx_whisper_asr", "yt2zh.backends.qwen3_tts", "yt2zh.backends.demucs_separator"}:
            pytest.fail("rejected embedded mode must not import model dependencies")
        return original_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", guarded_import)
    with pytest.raises(ValueError, match="旧embedded后端已停用"):
        build_backends(JobOptions(backend_mode="embedded", separate_vocals=True))


def test_factory_explicit_mock_mode_and_development_override(monkeypatch):
    monkeypatch.delenv("YT2ZH_MOCK", raising=False)
    from yt2zh.backends.mock import MockASRBackend

    # backend_mode="mock"
    assert isinstance(
        build_backends(JobOptions(backend_mode="mock")).asr, MockASRBackend
    )
    # An explicit test flag is not a failed-service fallback.
    assert isinstance(
        build_backends(JobOptions(backend_mode="omlx", mock=True)).asr,
        MockASRBackend,
    )
    # 环境变量强制 mock
    monkeypatch.setenv("YT2ZH_MOCK", "1")
    assert isinstance(
        build_backends(JobOptions(backend_mode="embedded")).asr, MockASRBackend
    )


def test_backend_mode_default_is_omlx():
    assert JobOptions().backend_mode == "omlx"
    with pytest.raises(Exception):
        JobOptions(backend_mode="bogus")


# ---------------------------------------------------------------------------
# 回归：TTS 参考音频截断 / 缺 ref_text 回退 / 400 回退（#12）
# ---------------------------------------------------------------------------


def test_tts_long_clone_reference_is_rejected_without_mismatching_text(fake_omlx, tmp_path):
    """后端不能把10秒完整参考文字配给静默截断的8秒音频。"""
    _, server = fake_omlx
    ref = make_test_wav(tmp_path / "long_ref.wav", seconds=10.0)
    out = tmp_path / "seg.wav"
    with pytest.raises(OmlxError, match="对应参考文本"):
        OmlxTTS(client=_client(fake_omlx)).synthesize("输入", out, ref, "完整十秒参考文本")
    assert not out.exists() and not server.requests


def test_tts_ref_audio_without_text_uses_preset_voice(fake_omlx, tmp_path, caplog):
    """有 ref_audio 无 ref_text：warn + 直接用预置音色，不发注定失败的克隆请求。"""
    _, server = fake_omlx
    ref = make_test_wav(tmp_path / "ref.wav", seconds=1.0)
    tts = OmlxTTS(model="Qwen3-TTS-1.7B-CustomVoice-8bit", voice="Cherry", client=_client(fake_omlx))
    out = tmp_path / "seg.wav"

    with caplog.at_level("WARNING"):
        duration = tts.synthesize("无参考文本", out, ref, None)

    assert out.exists() and duration > 0
    assert any("ref_text" in r.message for r in caplog.records)
    payloads = [pl for m, p, pl, _ in server.requests if p == "/v1/audio/speech"]
    assert len(payloads) == 1  # 只有一次请求
    assert "ref_audio" not in payloads[0]
    assert payloads[0]["voice"] == "Cherry"


def test_tts_clone_400_also_falls_back(fake_omlx, tmp_path, caplog):
    """克隆回退条件从仅 422 扩到 (400, 422)。"""
    _, server = fake_omlx
    server.accept_clone = False
    server.clone_reject_status = 400
    ref = make_test_wav(tmp_path / "ref.wav", seconds=1.0)
    tts = OmlxTTS(model="Qwen3-TTS-1.7B-CustomVoice-8bit", voice="Cherry", client=_client(fake_omlx))
    out = tmp_path / "seg.wav"

    with caplog.at_level("WARNING"):
        tts.synthesize("四百回退", out, ref, "参考文本")

    assert out.exists()
    payloads = [pl for m, p, pl, _ in server.requests if p == "/v1/audio/speech"]
    assert len(payloads) == 2
    assert "ref_audio" not in payloads[1]


# ---------------------------------------------------------------------------
# 回归：ASR verbose_json 容错（#13）
# ---------------------------------------------------------------------------


def test_asr_top_level_words_merged_by_time():
    """OpenAI 标准形态：words 在响应顶层，按时间归并进各 segment。"""
    from yt2zh.backends.omlx_asr import verbose_json_to_segments

    result = {
        "text": "Hello world. Bye now.",
        "segments": [
            {"start": 0.0, "end": 1.0, "text": "Hello world."},
            {"start": 1.5, "end": 2.5, "text": "Bye now."},
        ],
        "words": [
            {"word": "Hello", "start": 0.0, "end": 0.5},
            {"word": "world.", "start": 0.5, "end": 1.0},
            {"word": "Bye", "start": 1.5, "end": 2.0},
            {"word": "now.", "start": 2.0, "end": 2.5},
        ],
    }
    segments = verbose_json_to_segments(result)
    assert len(segments) == 2
    assert [w.text for w in segments[0].words] == ["Hello", "world."]
    assert [w.text for w in segments[1].words] == ["Bye", "now."]


def test_asr_no_segments_but_text_fallback_single_segment():
    """segments 缺失但有顶层 text → 构造单段兜底。"""
    from yt2zh.backends.omlx_asr import verbose_json_to_segments

    result = {"text": "Only text here.", "duration": 3.2}
    segments = verbose_json_to_segments(result)
    assert len(segments) == 1
    assert segments[0].text == "Only text here."
    assert segments[0].start == 0.0 and segments[0].end == 3.2

    # 既无 segments 又无 text → 空列表（由 transcribe stage 报 ASR_FAILED）
    assert verbose_json_to_segments({}) == []


def test_asr_word_with_none_timestamps_skipped():
    """word 的 start/end 为 None → 跳过该词回退段级。"""
    from yt2zh.backends.omlx_asr import verbose_json_to_segments

    result = {
        "segments": [
            {
                "start": 0.0,
                "end": 1.0,
                "text": "Hello world.",
                "words": [
                    {"word": "Hello", "start": 0.0, "end": 0.5},
                    {"word": "world.", "start": None, "end": None},
                ],
            }
        ]
    }
    segments = verbose_json_to_segments(result)
    assert [w.text for w in segments[0].words] == ["Hello"]


# ---------------------------------------------------------------------------
# 回归：translate finish_reason=length（#15）
# ---------------------------------------------------------------------------


class _LengthTruncatedClient:
    def chat_completions(self, messages, model, **kwargs):
        return {
            "choices": [
                {
                    "message": {"role": "assistant", "content": "1. 半截译文"},
                    "finish_reason": "length",
                }
            ]
        }


def test_translate_finish_reason_length_raises_omlx_error():
    tr = OmlxTranslate(client=_LengthTruncatedClient())
    with pytest.raises(OmlxError) as exc_info:
        tr.translate(_SEGMENTS, {"terms": []}, max_chars=20)
    msg = str(exc_info.value)
    assert "finish_reason" in msg and "max_tokens" in msg


# ---------------------------------------------------------------------------
# 回归：client 超时文案 / multipart 文件名 ASCII（#14）
# ---------------------------------------------------------------------------


def test_timeout_error_message_distinct_from_connection_refused(monkeypatch):
    """socket 超时不得提示「请启动 oMLX」（误导），应与连接被拒区分。"""
    import socket as _socket
    import http.client

    def _timeout(self):
        raise _socket.timeout("timed out")

    monkeypatch.setattr(http.client.HTTPConnection, "connect", _timeout)
    client = OmlxClient(base_url="http://127.0.0.1:9/v1", timeout=5.0)
    with pytest.raises(OmlxError) as exc_info:
        client.list_models()
    msg = str(exc_info.value)
    assert "超时" in msg
    assert "brew install" not in msg  # 不误导为「未启动」
    assert exc_info.value.status is None


def test_connection_refused_still_hints_start_omlx():
    """连接被拒仍提示启动 oMLX（与超时文案区分）。"""
    client = OmlxClient(base_url="http://127.0.0.1:1/v1", timeout=2.0, connect_timeout=1.0)
    with pytest.raises(OmlxError) as exc_info:
        client.list_models()
    assert "oMLX 服务已启动" in str(exc_info.value)


def test_audio_endpoints_use_audio_timeout(fake_omlx):
    """audio 端点读超时独立（默认 600s），与普通 timeout 分离。"""
    client = _client(fake_omlx)
    assert client.audio_timeout == 600.0
    assert client.connect_timeout == 10.0
    assert client.timeout == 10.0  # 测试注入


def test_multipart_filename_sanitized_to_ascii(fake_omlx, tmp_path):
    """非 ASCII 文件名在 multipart 头中被 ASCII 化。"""
    _, server = fake_omlx
    audio = make_test_wav(tmp_path / "中文音频.wav", seconds=1.0)
    client = _client(fake_omlx)
    client.audio_transcriptions(audio, "whisper-large-v3-turbo")
    _, _, body, _ = server.requests[-1]
    filename = body["files"]["file"][0]
    assert filename.isascii() and filename


def test_ascii_filename_helper():
    from yt2zh.backends.omlx_client import _ascii_filename

    assert _ascii_filename("01_source.wav") == "01_source.wav"
    assert _ascii_filename("中文.wav") == ".wav"
    assert _ascii_filename("纯中文") == "audio.wav"


@pytest.mark.parametrize("reply", ["http_error", "invalid_json", "wrong_shape"])
def test_service_failures_never_echo_response_or_configuration(fake_omlx, reply):
    _, server = fake_omlx
    marker = "fake-private-source-and-key"
    def respond(handler, _):
        if reply == "http_error": handler._bytes(marker.encode(), "text/plain", status=401)
        elif reply == "invalid_json": handler._bytes(marker.encode(), "application/json")
        else: handler._json([marker])
    server.override = respond
    client = OmlxClient(base_url=fake_omlx[0], api_key=marker)
    with pytest.raises(OmlxError) as error: client.list_models()
    assert marker not in str(error.value) and fake_omlx[0] not in str(error.value)


def test_inference_redirect_is_blocked_before_sending_credentials_again(fake_omlx):
    _, server = fake_omlx
    def respond(handler, _):
        if handler.path == "/v1/models":
            handler.send_response(302); handler.send_header("Location", "/redirected"); handler.end_headers()
        else: handler._json(dict(data=[]))
    server.override = respond
    client = OmlxClient(base_url=fake_omlx[0], api_key="fake-secret")
    with pytest.raises(OmlxError): client.list_models()
    assert len(server.requests) == 1


@pytest.mark.parametrize("configuration", [
    dict(base_url="file:///tmp/private"), dict(base_url="http://user:fake-secret@localhost/v1"),
    dict(base_url="http://localhost/v1?key=fake-secret"), dict(base_url="http://localhost:invalid/v1"),
    dict(api_key="fake secret"), dict(api_key="fake\x01secret"), dict(api_key="fake\nsecret"), dict(api_key="fake秘密"),
])
def test_inference_rejects_invalid_configuration_without_echoing_it(configuration):
    with pytest.raises(OmlxError) as error: OmlxClient(**configuration)
    assert not any(value in str(error.value) for value in configuration.values())


def test_client_cancel_interrupts_waiting_headers_without_replaying_post(fake_omlx):
    import time
    from yt2zh.errors import JobCanceledError
    _, server = fake_omlx
    entered, release, cancel = threading.Event(), threading.Event(), threading.Event()
    def respond(handler, _):
        entered.set(); release.wait(5)
        try: handler._json(dict(choices=[]))
        except (BrokenPipeError, ConnectionResetError): pass
    server.override = respond
    client = OmlxClient(base_url=fake_omlx[0], timeout=5, is_canceled=cancel.is_set)
    failures = []
    def call():
        try: client.chat_completions([], "fake-model")
        except BaseException as error: failures.append(error)
    worker = threading.Thread(target=call, daemon=True)
    try:
        worker.start(); assert entered.wait(2)
        start = time.monotonic(); cancel.set(); worker.join(1)
        assert not worker.is_alive() and time.monotonic() - start < 1
        assert len(failures) == 1 and isinstance(failures[0], JobCanceledError)
        assert len(server.requests) == 1
    finally:
        release.set(); worker.join(2)


def test_cancel_during_timeout_setup_has_one_connection_owner(monkeypatch):
    import http.client
    from yt2zh.errors import JobCanceledError
    cancel, shutdown = threading.Event(), threading.Event()
    created = []
    class Socket:
        def settimeout(self, value):
            cancel.set(); assert shutdown.wait(1)
        def shutdown(self, how): shutdown.set()
        def sendall(self, body):
            assert shutdown.is_set(); raise OSError("connection was canceled")
    class Connection:
        def __init__(self, *a, **kw): self.sock = None; self.close_calls = 0; self.requests = 0; created.append(self)
        def connect(self): self.sock = Socket()
        def request(self, *a, **kw): self.requests += 1; self.sock.sendall(b"")
        def close(self): self.close_calls += 1; self.sock = None
    monkeypatch.setattr(http.client, "HTTPConnection", Connection)
    client = OmlxClient(is_canceled=cancel.is_set)
    with pytest.raises(JobCanceledError): client.chat_completions([], "fake-model")
    assert created[0].requests == 1 and created[0].close_calls == 1
    assert not any(thread.name == "yt2zh-omlx-request" for thread in threading.enumerate())


@pytest.mark.parametrize("content", [dict(fake_private="marker"), ["fake_private"], None])
def test_translate_rejects_non_text_chat_content_without_echo(content):
    class Client:
        def chat_completions(self, *a, **kw):
            return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}
    with pytest.raises(OmlxError) as error: OmlxTranslate(client=Client()).rewrite_shorter("输入", 5)
    assert "fake_private" not in str(error.value)


@pytest.mark.parametrize("payload", [
    {"text": "text with no timestamps"},
    {"segments": [{"start": float("nan"), "end": 2, "text": "text"}]},
    {"segments": [{"start": 2, "end": 1, "text": "text"}]},
    {"segments": [{"start": 0, "end": 2, "text": {"fake_private": "marker"}}]},
])
def test_asr_rejects_untrusted_text_or_timing(payload):
    from yt2zh.backends.omlx_asr import verbose_json_to_segments
    with pytest.raises(OmlxError) as error: verbose_json_to_segments(payload)
    assert "fake_private" not in str(error.value)


@pytest.mark.parametrize("damage", ["invalid", "empty", "truncated"])
def test_tts_rejects_invalid_response_before_replacing_output(fake_omlx, tmp_path, damage):
    _, server = fake_omlx
    source = make_test_wav(tmp_path / "source.wav", seconds=1)
    if damage == "invalid": raw = b"fake-private-response"
    elif damage == "empty":
        import io, wave
        buf = io.BytesIO()
        with wave.open(buf, "wb") as handle:
            handle.setnchannels(1); handle.setsampwidth(2); handle.setframerate(16000); handle.writeframes(b"")
        raw = buf.getvalue()
    else: raw = source.read_bytes()[:-100]
    server.override = lambda handler, _: handler._bytes(raw, "audio/wav")
    output = tmp_path / "existing.wav"; output.write_bytes(source.read_bytes()); before = output.read_bytes()
    with pytest.raises(OmlxError) as error:
        _client(fake_omlx).audio_speech("输入", "fake-model", "Cherry", output)
    assert output.read_bytes() == before and "fake-private" not in str(error.value)


@pytest.mark.parametrize("selection", ["same", "different", "explicit"])
def test_environment_credential_is_sent_only_to_its_service_origin(fake_omlx, monkeypatch, selection):
    _, server = fake_omlx
    monkeypatch.setenv("OMLX_BASE_URL", fake_omlx[0] if selection == "same" else "http://127.0.0.1:1/v1")
    monkeypatch.setenv("OMLX_API_KEY", "fake-env-key")
    kwargs = dict(api_key="  fake-explicit-key  ") if selection == "explicit" else {}
    OmlxClient(base_url=fake_omlx[0], **kwargs).list_models()
    expected = "Bearer fake-env-key" if selection == "same" else "Bearer fake-explicit-key" if selection == "explicit" else None
    assert server.requests[-1][3].get("Authorization") == expected


def test_inference_connection_ignores_environment_proxies(fake_omlx, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", ""); monkeypatch.setenv("no_proxy", "")
    assert _client(fake_omlx).list_models()["data"]


def test_slow_response_body_has_a_total_deadline_and_no_post_retry(fake_omlx):
    import time
    _, server = fake_omlx
    def respond(handler, _):
        body = b'{"choices":[]}'
        handler.send_response(200); handler.send_header("Content-Length", str(len(body))); handler.end_headers()
        try:
            for byte in body:
                handler.wfile.write(bytes([byte])); handler.wfile.flush(); time.sleep(.04)
        except (BrokenPipeError, ConnectionResetError): pass
    server.override = respond
    client = OmlxClient(base_url=fake_omlx[0], timeout=.18)
    started = time.monotonic()
    with pytest.raises(OmlxError, match="超时"): client.chat_completions([], "fake-model")
    assert time.monotonic() - started < 1 and len(server.requests) == 1


def test_tts_validation_failure_does_not_trigger_clone_fallback(fake_omlx, tmp_path):
    _, server = fake_omlx
    server.override = lambda handler, _: handler._json(dict(error=dict(message="model unavailable")), status=422)
    ref = make_test_wav(tmp_path / "ref.wav", seconds=1)
    with pytest.raises(OmlxError) as error:
        OmlxTTS(client=_client(fake_omlx)).synthesize("输入", tmp_path / "out.wav", ref, "参考")
    assert error.value.status == 422 and len(server.requests) == 1


def test_tts_cancellation_does_not_trigger_clone_fallback(fake_omlx, tmp_path):
    from yt2zh.errors import JobCanceledError
    _, server = fake_omlx
    cancel = threading.Event()
    def respond(handler, _):
        cancel.set(); handler._json(dict(error=dict(message="unknown field ref_audio")), status=422)
    server.override = respond
    ref = make_test_wav(tmp_path / "ref.wav", seconds=1)
    with pytest.raises(JobCanceledError):
        OmlxTTS(client=OmlxClient(base_url=fake_omlx[0], is_canceled=cancel.is_set)).synthesize("输入", tmp_path / "out.wav", ref, "参考")
    assert len(server.requests) == 1 and not (tmp_path / "out.wav").exists()


def test_default_upload_transcode_cancellation_reaps_process_and_tempfile(tmp_path, monkeypatch):
    import os, tempfile, time
    from yt2zh.backends import omlx_client as oc
    from yt2zh.errors import JobCanceledError
    script = tmp_path / "ffmpeg"
    pid_file = tmp_path / "child.pid"
    script.write_text(
        '#!/bin/sh\n'
        'for output in "$@"; do :; done\n'
        'printf partial > "$output"\n'
        'printf "%s" "$$" > "$TEST_TRANSCODE_PID"\n'
        'exec /bin/sleep 30\n'
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    monkeypatch.setenv("TEST_TRANSCODE_PID", str(pid_file))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    cancel = threading.Event(); failures = []
    def transcode():
        try: oc._ffmpeg_transcode_m4a(tmp_path / "input.wav", is_canceled=cancel.is_set)
        except BaseException as error: failures.append(error)
    worker = threading.Thread(target=transcode, daemon=True)
    worker.start()
    try:
        # Wait for readiness separately from the two-second cancellation guarantee.
        deadline = time.monotonic() + 10
        while worker.is_alive() and not pid_file.exists() and time.monotonic() < deadline: time.sleep(.01)
        assert pid_file.exists(), failures
        assert next(tmp_path.glob("yt2zh_upload_*.m4a")).read_bytes() == b"partial"
        cancel.set(); worker.join(2)
        assert not worker.is_alive() and len(failures) == 1 and isinstance(failures[0], JobCanceledError)
        assert not list(tmp_path.glob("yt2zh_upload_*.m4a"))
        with pytest.raises(ProcessLookupError): os.kill(int(pid_file.read_text()), 0)
    finally:
        cancel.set(); worker.join(2)


@pytest.mark.parametrize("entry", ["new", "restore"])
def test_direct_and_restored_runner_cancel_reaches_omlx_client(fake_omlx, tmp_path, entry):
    from yt2zh.errors import JobCanceledError
    from yt2zh.job import JobRunner
    from yt2zh.providers import local_service_config
    options = JobOptions(services=local_service_config(audio_url=fake_omlx[0], text_url=fake_omlx[0]))
    runner = JobRunner("unused", options, build_backends(options), tmp_path / "jobs")
    if entry == "restore":
        runner = JobRunner.from_existing(runner.job_dir, build_backends(options))
    runner.cancel()
    with pytest.raises(JobCanceledError): runner.backends.translator.rewrite_shorter("输入", 3)
    assert not fake_omlx[1].requests


def test_reused_tts_backend_refreshes_changed_voice_reference(fake_omlx, tmp_path):
    ref = make_test_wav(tmp_path / "voice_ref.wav", seconds=1)
    tts = OmlxTTS(client=_client(fake_omlx))
    tts.synthesize("第一句", tmp_path / "first.wav", ref, "参考一")
    wavutil.write_wav(ref, wavutil.sine(1.5, freq=770))
    tts.synthesize("第二句", tmp_path / "second.wav", ref, "参考二")
    payload = fake_omlx[1].requests[-1][2]
    assert base64.b64decode(payload["ref_audio"]) == ref.read_bytes()


# ---------------------------------------------------------------------------
# 回归：factory 按 tts_backend 映射 omlx 模型（#18）
# ---------------------------------------------------------------------------


def test_factory_tts_uses_explicit_role_model_without_preset_mapping(monkeypatch):
    monkeypatch.delenv("YT2ZH_MOCK", raising=False)
    options = JobOptions()
    options.services.roles["tts"].model_id = "explicit-base-voice-model"
    b = build_backends(options)
    assert isinstance(b.tts, OmlxTTS)
    assert b.tts.model == "explicit-base-voice-model"
    assert b.tts.client.request_role == "tts"
    options.services.roles["tts"].model_id = "explicit-second-model"
    assert build_backends(options).tts.model == "explicit-second-model"


def test_unsupported_mock_tts_choice_is_rejected_without_model_fallback(monkeypatch):
    from yt2zh.runtime import option_issue
    monkeypatch.delenv("YT2ZH_MOCK", raising=False)
    issue = option_issue(JobOptions(backend_mode="omlx", tts_backend="mock"))
    assert issue is not None and issue[0] == "CONFIG_UNSUPPORTED"
    with pytest.raises(ValueError):
        build_backends(JobOptions(backend_mode="omlx", tts_backend="mock"))


# ---------------------------------------------------------------------------
# omlx 源码核实后的契约修正回归（ref_audio/ref_text、word_timestamps、上传压缩）
# ---------------------------------------------------------------------------


def test_transcription_small_wav_uploaded_as_is(fake_omlx, tmp_path):
    """未超上传上限的 wav：原样上传，不触发转码。"""
    base_url, server = fake_omlx
    wav = tmp_path / "speech.wav"
    make_test_wav(wav, seconds=2.0)
    client = OmlxClient(base_url=base_url)
    client.audio_transcriptions(wav, "whisper-large-v3-turbo")
    _, _, body, _ = server.requests[-1]
    assert body["files"]["file"][0] == "speech.wav"


def test_transcription_oversize_wav_transcoded(fake_omlx, tmp_path, monkeypatch):
    """超上传上限（测试中 monkeypatch 阈值）→ 走注入的 transcoder 转 m4a 上传。"""
    from yt2zh.backends import omlx_client as oc

    monkeypatch.setattr(oc, "AUDIO_UPLOAD_SOFT_LIMIT_BYTES", 1)  # 任何文件都算超限
    wav = tmp_path / "long.wav"
    make_test_wav(wav, seconds=2.0)
    fake_m4a = tmp_path / "long_upload.m4a"
    fake_m4a.write_bytes(b"\x00" * 100)  # 远小于原 wav

    base_url, server = fake_omlx
    client = OmlxClient(base_url=base_url)
    client.transcoder = lambda p: fake_m4a  # 注入转码器
    client.audio_transcriptions(wav, "whisper-large-v3-turbo")
    _, _, body, _ = server.requests[-1]
    assert body["files"]["file"][0] == "long_upload.m4a"


def test_transcription_oversize_no_ffmpeg_clear_error(tmp_path, monkeypatch):
    """超限且无 ffmpeg：OmlxError 文案指引调大 max_audio_upload_size。"""
    from yt2zh.backends import omlx_client as oc

    monkeypatch.setattr(oc, "AUDIO_UPLOAD_SOFT_LIMIT_BYTES", 1)
    wav = tmp_path / "long.wav"
    make_test_wav(wav, seconds=2.0)

    client = OmlxClient(base_url="http://127.0.0.1:1/v1")  # 不会真的发请求
    client.transcoder = lambda p: (_ for _ in ()).throw(FileNotFoundError("ffmpeg"))
    with pytest.raises(OmlxError, match="max_audio_upload_size"):
        client.audio_transcriptions(wav, "whisper-large-v3-turbo")


def test_list_voices_parses_response(fake_omlx):
    """GET /v1/audio/voices（omlx 扩展）：返回预置音色清单。"""
    base_url, _ = fake_omlx
    client = OmlxClient(base_url=base_url)
    voices = client.list_voices("mlx-community/Qwen3-TTS-1.7B-Base-4bit")
    assert voices == ["Cherry", "Ryan"]


def test_transcription_temp_m4a_unlinked_after_upload(fake_omlx, tmp_path, monkeypatch):
    """转码临时 m4a（yt2zh_upload_ 前缀）上传完成后删除，不泄漏临时文件。"""
    from yt2zh.backends import omlx_client as oc

    monkeypatch.setattr(oc, "AUDIO_UPLOAD_SOFT_LIMIT_BYTES", 1)  # 任何文件都算超限
    wav = tmp_path / "long.wav"
    make_test_wav(wav, seconds=2.0)
    fake_m4a = tmp_path / "yt2zh_upload_test.m4a"
    fake_m4a.write_bytes(b"\x00" * 100)

    base_url, server = fake_omlx
    client = OmlxClient(base_url=base_url)
    monkeypatch.setattr(oc, "_ffmpeg_transcode_m4a", lambda p, **kw: fake_m4a)
    client.audio_transcriptions(wav, "whisper-large-v3-turbo")
    _, _, body, _ = server.requests[-1]
    assert body["files"]["file"][0] == "yt2zh_upload_test.m4a"  # 确实上传了转码件
    assert not fake_m4a.exists()  # 上传后已清理


def test_transcription_non_temp_transcode_kept(fake_omlx, tmp_path, monkeypatch):
    """非本客户端创建的转码件（无 yt2zh_upload_ 前缀）不被误删。"""
    from yt2zh.backends import omlx_client as oc

    monkeypatch.setattr(oc, "AUDIO_UPLOAD_SOFT_LIMIT_BYTES", 1)
    wav = tmp_path / "long.wav"
    make_test_wav(wav, seconds=2.0)
    fake_m4a = tmp_path / "long_upload.m4a"
    fake_m4a.write_bytes(b"\x00" * 100)

    base_url, _ = fake_omlx
    client = OmlxClient(base_url=base_url)
    client.transcoder = lambda p: fake_m4a
    client.audio_transcriptions(wav, "whisper-large-v3-turbo")
    assert fake_m4a.exists()  # 不动外部文件


def test_ffmpeg_transcode_m4a_closes_mkstemp_fd(tmp_path, monkeypatch):
    """_ffmpeg_transcode_m4a 的 mkstemp fd 显式关闭（无描述符泄漏）。"""
    import os
    import shutil
    import subprocess
    from types import SimpleNamespace

    from yt2zh.backends import omlx_client as oc

    closed: list[int] = []
    real_close = os.close

    def spy_close(fd):
        closed.append(fd)
        return real_close(fd)

    # shutil/subprocess 在 _ffmpeg_transcode_m4a 内局部 import，直接补丁全局模块
    monkeypatch.setattr(shutil, "which", lambda name: "/fake/ffmpeg")
    monkeypatch.setattr(oc.os, "close", spy_close)

    def fake_run(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"\x00" * 100)
        return SimpleNamespace(wait=lambda **kw: 0, poll=lambda: 0)

    monkeypatch.setattr(subprocess, "Popen", fake_run)
    from yt2zh import media_inspection
    monkeypatch.setattr(media_inspection, "_stop_process", lambda process: None)
    wav = tmp_path / "a.wav"
    make_test_wav(wav, seconds=1.0)
    out = oc._ffmpeg_transcode_m4a(wav)
    assert out is not None and out.exists()
    assert closed, "mkstemp fd 必须显式 os.close"
    out.unlink(missing_ok=True)


# 四模型接线：使用内存 fake client，不访问真实 oMLX。
class _AudioContractClient:
    def __init__(self, transcription=None, failure=None):
        self.transcription = transcription
        self.failure = failure
        self.calls = []
        self.is_canceled = None

    def audio_transcriptions(self, audio, model, **kwargs):
        self.calls.append(("asr", audio, model, kwargs))
        if self.failure: raise self.failure
        return self.transcription

    def audio_speech(self, text, model, voice, out_path, extra_fields=None):
        self.calls.append(("tts", model, voice, extra_fields))
        if self.failure: raise self.failure
        wavutil.write_wav(out_path, wavutil.sine(1))
        return out_path


def test_qwen_asr_uses_actual_pcm_duration_without_inventing_words(tmp_path):
    audio = make_test_wav(tmp_path / "synthetic.wav", 6.25)
    client = _AudioContractClient(transcription={"text": "A complete test sentence."})
    asr = OmlxASR(client=client)
    segments = asr.transcribe(audio)
    assert asr.model == "Qwen3-ASR-1.7B-8bit"
    assert len(segments) == 1 and segments[0].end == 6.25 and segments[0].words == []
    assert segments[0].quality_flags == ["ASR_TIMING_ESTIMATED"]
    assert asr.last_quality_flags == ["ASR_TIMING_ESTIMATED"]
    assert client.calls[0][-1]["word_timestamps"] is False
    assert client.calls[0][-1]["timestamp_granularities"] == ()


@pytest.mark.parametrize("damage", ["not_wav", "truncated"])
def test_qwen_asr_does_not_trust_unreadable_pcm_duration(tmp_path, damage):
    audio = make_test_wav(tmp_path / "synthetic.wav", 6)
    audio.write_bytes(b"invalid" if damage == "not_wav" else audio.read_bytes()[:-100])
    client = _AudioContractClient(transcription={"text": "No trusted timing."})
    with pytest.raises(OmlxError): OmlxASR(client=client).transcribe(audio)


def test_qwen_asr_invalid_response_duration_is_not_hidden_by_local_pcm(tmp_path):
    audio = make_test_wav(tmp_path / "synthetic.wav", 6)
    client = _AudioContractClient(transcription={"text": "Test.", "duration": float("nan")})
    with pytest.raises(OmlxError): OmlxASR(client=client).transcribe(audio)


def test_text_only_asr_segment_uses_actual_pcm_length_over_remote_estimate(tmp_path):
    audio = make_test_wav(tmp_path / "synthetic.wav", 6.25)
    client = _AudioContractClient(transcription={"text": "Test.", "duration": 30})
    segments = OmlxASR(client=client).transcribe(audio)
    assert segments[0].end == 6.25 and segments[0].words == []
    assert segments[0].quality_flags == ["ASR_TIMING_ESTIMATED"]


def test_qwen_asr_cancellation_during_local_pcm_scan_prevents_request(tmp_path):
    from yt2zh.errors import JobCanceledError
    audio = make_test_wav(tmp_path / "synthetic.wav", 6)
    client = _AudioContractClient(transcription={"text": "Test."})
    client.is_canceled = lambda: True
    with pytest.raises(JobCanceledError): OmlxASR(client=client).transcribe(audio)
    assert not client.calls


@pytest.mark.parametrize("status", [400, 422])
def test_qwen_tts_base_clone_rejection_never_retries_as_cherry(tmp_path, status):
    client = _AudioContractClient(failure=OmlxError("克隆字段被拒绝", status, clone_rejected=True))
    ref = make_test_wav(tmp_path / "ref.wav", 5)
    output = tmp_path / "output.wav"
    tts = OmlxTTS(client=client)
    with pytest.raises(OmlxError) as error: tts.synthesize("合成测试", output, ref, "参考文字")
    assert error.value.status == status and len(client.calls) == 1 and not output.exists()
    assert client.calls[0][1] == "Qwen3-TTS-1.7B-Base-8bit"
    assert client.calls[0][2] is None
    assert base64.b64decode(client.calls[0][3]["ref_audio"]) == ref.read_bytes()


@pytest.mark.parametrize("reference", ["missing_audio", "missing_text", "blank_text"])
def test_qwen_tts_base_requires_a_complete_reference_pair(tmp_path, reference):
    client = _AudioContractClient()
    ref = make_test_wav(tmp_path / "ref.wav", 5)
    audio = None if reference == "missing_audio" else ref
    text = None if reference == "missing_text" else "  " if reference == "blank_text" else "参考文字"
    tts = OmlxTTS(client=client)
    with pytest.raises(OmlxError, match="需要有效参考音频"): tts.synthesize("输入", tmp_path / "out.wav", audio, text)
    assert not client.calls and tts.last_quality_flags == ["VOICE_REFERENCE_UNAVAILABLE"]


def test_clone_cancellation_never_becomes_preset_fallback(tmp_path):
    from yt2zh.errors import JobCanceledError
    client = _AudioContractClient(failure=JobCanceledError())
    ref = make_test_wav(tmp_path / "ref.wav", 5)
    tts = OmlxTTS(model="Qwen3-TTS-1.7B-CustomVoice-8bit", client=client)
    with pytest.raises(JobCanceledError): tts.synthesize("输入", tmp_path / "out.wav", ref, "参考")
    assert len(client.calls) == 1


@pytest.mark.parametrize("model", ["unknown-customvoice", "Qwen3-TTS-1.7B-Base-CustomVoice", "arbitrary-model"])
def test_unknown_tts_model_cannot_assume_a_preset_voice(tmp_path, model):
    client = _AudioContractClient()
    with pytest.raises(OmlxError):
        OmlxTTS(model=model, client=client).synthesize("输入", tmp_path / "out.wav", None, None)
    assert not client.calls
