"""Native text configuration, local I/O, resource admission and request journal."""
import json
from pathlib import Path
import subprocess
import threading
import sys
import tempfile

import pytest
from pydantic import ValidationError

from yt2zh import capabilities, cli, cli_commands, managed_audio, managed_text, runtime, text_model
from yt2zh.backends.factory import service_client
from yt2zh.backends.omlx_client import OmlxError
from yt2zh.errors import JobCanceledError
from yt2zh.native_services import native_text_config
from yt2zh.providers import ServiceConfig, local_service_config
from yt2zh.request_state import RequestJournal, RequestReplayBlocked


def installed(tmp_path, role):
    folder = tmp_path / ("Index-Translate-9B-oQ4" if role == "translate" else "Index-Homura-9B")
    folder.mkdir()
    arch = ("qwen3_5", "Qwen3_5ForConditionalGeneration") if role == "translate" else ("qwen3_5_text", "Qwen3_5ForCausalLM")
    (folder / "config.json").write_text(json.dumps(dict(model_type=arch[0], architectures=[arch[1]])))
    (folder / "tokenizer_config.json").write_text('{"chat_template":"{{ messages[0].content }}"}')
    (folder / "tokenizer.json").write_text('{"model":{"type":"BPE","vocab":{}}}')
    tensors = {k: dict(dtype="I8", shape=[1], data_offsets=[i, i + 1])
               for i, k in enumerate(("model.embed_tokens.weight", "model.layers.0.test.weight"))}
    header = json.dumps(tensors).encode()
    (folder / "model.safetensors").write_bytes(len(header).to_bytes(8, "little") + header + b"xx")
    return folder


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.delenv("YT2ZH_MOCK", raising=False)
    monkeypatch.delenv("LMSTUDIO_BASE_URL", raising=False)
    monkeypatch.setattr(managed_text, "runtime_python", lambda: Path(sys.executable))
    monkeypatch.setattr(managed_text, "_verify_runtime", lambda *a, **k: None)
    monkeypatch.setenv("HOME", str(tmp_path))
    yield
    managed_text.close_text_workers()


def test_new_srt_uses_local_files_and_skips_unused_external_roles(tmp_path, monkeypatch):
    folder = installed(tmp_path, "translate")
    monkeypatch.setattr(text_model, "find_installed", lambda role, inspect: dict(inspect(folder), installation_source="oMLX"))
    def no_external(*args, **kwargs):
        pytest.fail("unexpected HTTP request or model process")
    monkeypatch.setattr(subprocess, "Popen", no_external)
    args = cli.build_parser().parse_args(["run", str(tmp_path / "clip.srt")])
    options = cli_commands.options_from_args(args)
    assert options.services.profile("translate").id == "local-text"
    assert options.services.roles["translate"].context_output == "prompt_json"
    report = runtime.preflight(options, probe=True)
    assert report["services"]["local-text"]["inventory_status"] == "local_files_verified"
    assert set(report["services"]) == {"local-text"}
    assert capabilities.discover_capabilities(options, probe_factory=no_external)["services"]["local-text"]["schema_status"] == "declared_only"
    assert runtime.stage_admission("translate", options)[0] >= 2
    assert runtime.stage_model_bindings("translate", options)[0]["execution_scope"] == "managed_local_process"
    assert "本机" in options.services.upload_summary()[2]["destination"]


def test_native_provider_rejects_external_or_unsupported_binding(tmp_path):
    config = native_text_config(local_service_config(), "translate", installed(tmp_path, "translate"))
    for scope, field, value in (("provider", "credential_env", "EXTERNAL_KEY"), ("provider", "base_url", "https://example.org/v1"),
                                ("role", "context_output", "json_schema"), ("role", "local_model_sha256", None),
                                ("role", "model_id", "other"), ("role", "quantization", "Q4_K_S")):
        cfg = config.model_dump()
        target = cfg["providers"][-1] if scope == "provider" else cfg["roles"]["translate"]
        target[field] = value
        with pytest.raises(ValidationError):
            ServiceConfig.model_validate(cfg)
    cfg = config.model_dump()
    cfg["roles"]["translate"]["max_tokens"] += 1
    assert ServiceConfig.model_validate(cfg).role_fingerprint("translate") != config.role_fingerprint("translate")


def test_explicit_external_configuration_and_missing_native_model(tmp_path):
    parser = cli.build_parser()
    source = str(tmp_path / "test.srt")
    for args in (["--translate-execution", "external"], ["--translate-model", "test-remote-id"]):
        options = cli_commands.options_from_args(parser.parse_args(["run", source, *args]))
        assert options.services.profile("translate").dialect == "lmstudio"
    with pytest.raises(ValueError, match="safetensors"):
        cli_commands.options_from_args(parser.parse_args(["run", source, "--native-translate-model-path", str(tmp_path)]))


@pytest.mark.parametrize("alias", [Path("/var"), Path("/tmp")], ids=["var", "tmp"])
def test_macos_system_model_directory_alias_preserves_digest_and_rejects_nested_links(tmp_path, alias):
    if sys.platform == "darwin":
        root = Path("/private") / alias.name
        assert alias.resolve(strict=True) == root
        if alias.name == "var":
            system_temp = Path(tempfile.gettempdir()).resolve(strict=True)
            parent = system_temp if system_temp.is_relative_to(root) else root / "tmp"
        else:
            parent = root
    else:
        # Other platforms do not canonicalize arbitrary aliases.
        root, parent = tmp_path, tmp_path
    with tempfile.TemporaryDirectory(dir=parent) as directory:
        real = Path(directory).resolve(strict=True)
        selected = alias / real.relative_to(root) if sys.platform == "darwin" else real
        folder = installed(real, "translate")
        report = managed_text.inspect_text("translate", selected / folder.name)
        assert report["available"] and report["model_path"] == str(folder)
        assert report["model_sha256"] == text_model.inspect_model(folder, role="translate")["model_sha256"]
        (real / "linked-parent").symlink_to(real, target_is_directory=True)
        assert not managed_text.inspect_text("translate", selected / "linked-parent" / folder.name)["available"]
        (folder / "saved-vocab.json").write_bytes((folder / "tokenizer.json").read_bytes())
        (folder / "tokenizer.json").unlink()
        (folder / "tokenizer.json").symlink_to(folder / "saved-vocab.json")
        assert not managed_text.inspect_text("translate", selected / folder.name)["available"]


def test_changed_model_and_link_never_trigger_inference(tmp_path, monkeypatch):
    folder = installed(tmp_path, "rewrite")
    config = native_text_config(local_service_config(), "rewrite", folder)
    client = service_client(config, "rewrite")
    target = folder / "tokenizer_config.json"
    target.write_text('{"chat_template":"changed"}')
    with pytest.raises(OmlxError, match="变化"):
        client.validate_configuration()
    target.unlink()
    target.symlink_to(folder / "config.json")
    assert managed_text.inspect_text("rewrite", folder)["available"] is False
    assert managed_text.inspect_text("translate", folder)["available"] is False


@pytest.mark.parametrize("mode,states", [("ok", ["prepared", "sent", "received"]),
                                         ("eof", ["prepared", "sent", "unknown"]),
                                         ("cancel", ["prepared", "sent", "unknown"]),
                                         ("reject", ["prepared", "sent", "rejected"])])
def test_stdio_worker_authoritative_completion_and_cleanup(tmp_path, monkeypatch, mode, states):
    config = native_text_config(local_service_config(), "translate", installed(tmp_path, "translate"))
    client = service_client(config, "translate")
    seen, processes = [], []
    cancel = threading.Event()
    client.set_cancel_event(cancel)
    popen = subprocess.Popen
    def launch(args, **kwargs):
        assert "--model-sha256" in args and kwargs["env"]["HF_HUB_OFFLINE"] == "1"
        assert not {"HTTP_PROXY", "OMLX_API_KEY", "LMSTUDIO_API_KEY"} & kwargs["env"].keys()
        source = """import sys,json
model=sys.argv[1]
print(json.dumps({'ready':True,'protocol':'yt2zh_text_v1','model':model}), flush=True)
for line in sys.stdin:
    data=json.loads(line)
    if sys.argv[2]=='eof':sys.exit(1)
    response={'id':data['id'],'ok':True,'response':{'model':model,'choices':[{'message':{'content':'你好。'}}]}}
    if sys.argv[2]=='ok' and data['progress']:
        response['response']['usage']={'completion_tokens':2,'worker_peak_bytes':12345}
        for phase in ('generate','complete'):
            print(json.dumps({'id':data['id'],'progress':dict(phase=phase,prompt_tokens=9,generated_tokens=2,cached_tokens=0)}),flush=True)
    if sys.argv[2]=='reject':response={'id':data['id'],'ok':False,'error':{'code':'TEXT_CONTEXT_LIMIT','message':'private text'}}
    print(json.dumps(response),flush=True)
"""
        process = popen([sys.executable, "-I", "-B", "-c", source, client.binding.model_id, mode], **kwargs)
        processes.append(process)
        return process
    monkeypatch.setattr(subprocess, "Popen", launch)
    def observe(row):
        seen.append(row)
        if mode == "cancel" and row["phase"] == "sent":
            cancel.set()
        return journal(row) if mode == "eof" else "attempt-1"
    journal = RequestJournal(tmp_path)
    client.set_request_observer(observe)
    def run():
        return client.chat_completions([{"role":"user","content":"hello"}], client.binding.model_id)
    if mode == "ok":
        result = run()
        assert result["choices"][0]["message"]["content"] == "你好。"
        assert result["usage"] == {"completion_tokens": 2}
        assert seen[0]["native_model"] == {"model_id": client.binding.model_id,
                                           "weights_sha256": client.binding.local_model_sha256}
        usage = seen[2]["native_usage"]
        assert usage["first_token_ms"] > 0
        assert {k:v for k,v in usage.items() if k != "first_token_ms"} == {
            "prompt_tokens": 9, "generated_tokens": 2, "cached_tokens": 0, "worker_peak_bytes": 12345}
        assert run()["model"] == client.binding.model_id and len(processes) == 1
        assert managed_audio.release_idle_native_workers() == 1
        assert processes[0].poll() is not None
    elif mode == "cancel":
        with pytest.raises(JobCanceledError):
            run()
        assert processes[0].poll() is not None
    else:
        with pytest.raises(OmlxError) as exc:
            run()
        assert exc.value.execution_state == states[-1]
        assert processes[0].poll() is not None
    assert [event["phase"] for event in seen[:3]] == states
    assert seen[1]["attempt_id"]
    if mode == "eof":
        with pytest.raises(RequestReplayBlocked):
            run()
        assert len(processes) == 1
    assert seen[1]["config_hash"] == config.role_fingerprint("translate")


def test_http_new_job_missing_model_and_read_only_inspection(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from yt2zh.server import create_app
    app = create_app(jobs_root=tmp_path / "jobs", token="t")
    headers = {"X-YT2ZH-Token":"t"}
    with TestClient(app) as client:
        response = client.post("/text/inspect", headers=headers, json={"role":"translate","model_path":str(tmp_path)})
        assert response.json()["issue"] == "model_files" and response.headers["cache-control"] == "no-store"
        assert client.post("/text/inspect", headers=headers, json={"role":"tts"}).status_code == 422
        assert client.post("/text/inspect", json={"role":"translate"}).status_code == 401
        for path in ("/runtime/preflight", "/runtime/capabilities"):
            missing = client.post(path, headers=headers, json={"options":{"config_version":2, "output":"srt", "subtitle_input_path":str(tmp_path/"test.srt")}})
            assert missing.status_code == 422 and "index-translate-9b" in missing.json()["error"]["message"]
        missing = client.post("/jobs", headers=headers, json={"url":str(tmp_path/"test.srt")})
        assert missing.status_code == 422 and missing.json()["error"]["code"] == "LOCAL_MODEL_UNAVAILABLE"
    assert not list((tmp_path/"jobs").glob("*/job.json"))


def test_native_context_protocol_changes_only_built_in_translate_fingerprint(monkeypatch, tmp_path):
    from yt2zh import providers

    external = local_service_config()
    config = native_text_config(external, "translate", str(installed(tmp_path, "translate")))
    config = native_text_config(config, "rewrite", str(installed(tmp_path, "rewrite")))
    baseline = {role: config.role_fingerprint(role) for role in config.roles}
    external_baseline = {role: external.role_fingerprint(role) for role in external.roles}
    monkeypatch.setattr(providers, "MANAGED_TEXT_CONTEXT_VERSION", 2)
    assert config.role_fingerprint("translate") != baseline["translate"]
    assert all(config.role_fingerprint(role) == baseline[role] for role in ("asr", "rewrite", "tts"))
    assert all(external.role_fingerprint(role) == digest for role, digest in external_baseline.items())


def test_partial_and_coalesced_inference_frames_keep_identifiers_and_hide_content():
    import os
    import time
    from yt2zh.schemas import NativeTextMetrics
    sample = {"phase":"generate", "prompt_tokens":20, "cached_tokens":8, "generated_tokens":3}
    done = {"id":"rid", "ok":True, "response":{"model":"test"}}
    def receive(data, progress):
        r, w = os.pipe()
        with os.fdopen(r, "rb", buffering=0) as reader, os.fdopen(w, "wb", buffering=0) as writer:
            writer.write(data)
            writer.close()
            return managed_text._read_message(reader, time.monotonic()+1, lambda:None, request_id="rid", on_progress=progress)
    def frame(data):
        return (json.dumps(data)+"\n").encode()
    notes=[]
    def report(data):
        notes.append(NativeTextMetrics.model_validate(data).model_dump(exclude_none=True))
    assert receive(frame({"id":"rid","progress":sample}) + frame(done), report) == done
    assert notes == [sample]
    with pytest.raises(ValueError):
        receive(frame({"id":"wrong","progress":sample})+frame(done), report)
    with pytest.raises(ValidationError):
        receive(frame({"id":"rid","progress":dict(sample, text="must stay private")}), report)
    assert notes == [sample]


def test_native_rewrite_route_reuses_verified_translator_and_survives_resume(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from yt2zh import native_rewrite_route
    from yt2zh.backends.factory import build_backends
    from yt2zh.schemas import JobOptions

    config = local_service_config()
    external = JobOptions(services=config)
    assert runtime.compact_rewrite_admission(external, 28.7) is None
    for role in ("translate", "rewrite"):
        config = native_text_config(config, role, installed(tmp_path, role))
    options = JobOptions(services=config)
    monkeypatch.setattr(runtime, "_spec_estimate", lambda owner, *args:
                        {"native_translate": 6., "native_rewrite": 28.7}.get(owner, 3.))
    assert runtime.preflight(options)["stage_footprints_gb"]["align"] == 6.
    assert runtime.preflight(options)["preferred_alignment_gb"] == 28.7
    journal = RequestJournal(tmp_path)
    original = build_backends(options)
    original.translator.client.set_request_observer(journal)
    (tmp_path / "04_translation.json").write_text('{"_review":{"number":2}}')
    memory = [19.]
    scheduler = runtime.ResourceScheduler(memory_provider=lambda: runtime.MemorySnapshot(64, memory[0], "test"))
    def reserve(gb, models, bindings, **kwargs):
        return scheduler.acquire(job_id="test", resource="inference", is_canceled=lambda: False,
                                 memory_gb=gb, models=models, model_bindings=bindings, **kwargs)
    events = []
    for available in (19., 43.):
        memory[0] = available
        ctx = SimpleNamespace(job_dir=tmp_path, options=options, backends=original, emit=events.append)
        with native_rewrite_route.acquire(ctx, reserve, 28.7, ["preferred"], []):
            assert scheduler.snapshot()["memory"]["reserved_active_gb"] == 6.
            actual = ctx.backends.rewriter
            assert actual is not original.rewriter and actual.compact_reviewed_text
            assert actual.client.role == "translate" and actual.client.request_role == "rewrite"
            assert actual.client.request_config_hash == config.role_fingerprint("translate")
            assert actual.client.request_observer is journal and original.translator.client.request_role == "translate"
        assert "6.0 GiB" in events[-1]["message"]
    record = json.loads((tmp_path / "06_rewrite_route.json").read_text())
    assert record["role"] == "translate" and len(record["generation"]) == 64
    (tmp_path / "06_rewrite_route.json").write_text('{"role":"bad"}')
    with pytest.raises(Exception, match="模型记录无效"):
        native_rewrite_route.acquire(ctx, reserve, 28.7, [], [])


def test_compact_duration_prompt_preserves_open_cause_cost_and_context_terms():
    from types import SimpleNamespace
    from yt2zh.backends.omlx_translate import OmlxTranslate

    rewriter = OmlxTranslate(model="index-translate-9b", rewrite_model="index-translate-9b",
                            client=SimpleNamespace(provider="managed_mlx_text", role="translate"))
    seen = []
    def generate(*messages, **kwargs):
        seen.append(messages[-1])
        return "现在无法部署"
    rewriter._chat = generate
    result = rewriter.rewrite_for_duration("We can't deploy it because they are.", "现在无法部署，因为他们", 12, {})
    assert str(result) == "现在无法部署，因为他们……" and result.audit.raw_text == "现在无法部署"
    assert "because they are" not in seen[-1] and "因为他们" not in seen[-1]
    rewriter._chat = lambda *args, **kwargs: "可以更频繁运行"
    with pytest.raises(OmlxError, match="成本限定"):
        rewriter.rewrite_for_duration("It is now affordable to run more often.", "现在成本允许更频繁运行", 10, {})
    rewriter._chat = lambda *args, **kwargs: "浪费代币"
    with pytest.raises(OmlxError, match="本句术语"):
        rewriter.rewrite_for_duration("It wastes tokens.", "这会浪费词元", 6, {"duration_senses":["model_tokens"]})
    rewriter._chat = lambda *args, **kwargs: "Foreign answer"
    with pytest.raises(OmlxError, match="中文句子"):
        rewriter.rewrite_for_duration("They left because it is.", "他们走了，因为这", 12, {})


def test_cost_comparison_retains_past_limit_without_inventing_a_request():
    from yt2zh.duration_semantics import comparison_for_dubbing
    source = "Let us measure production to a far greater extent than was formerly affordable."
    assert comparison_for_dubbing(source, "我们能够扩大检测范围，以前负担不起。").startswith(
        "We can measure production on a larger scale.")
    assert comparison_for_dubbing(source, "让我们扩大生产检测，过去成本太高。").startswith("Let us ")
    for untouched in (source.replace("affordable", "possible"),
                      source.replace("Let us", "We might"), source+" Is this right?"):
        assert comparison_for_dubbing(untouched, "过去成本太高") == untouched
    assert comparison_for_dubbing(source, "我们检测生产情况。") == source
    from yt2zh.duration_semantics import comparison_after_subject
    assert comparison_after_subject(source, "Costs have fallen because these instruments.").startswith("We can measure")
    assert comparison_after_subject(source, "The speaker then said.").startswith("Let us ")
    assert comparison_after_subject("Let us celebrate!", "Costs fell because the instruments.") == "Let us celebrate!"
