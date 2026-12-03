"""CLI v2 configuration replaces retired direct-runner and old-route tests.

Subprocess vertical, ownership and export coverage lives in test_cli_core.
"""
from __future__ import annotations
import json
import pytest
from yt2zh import cli, cli_commands
from yt2zh.job import JobRunner
from conftest import make_test_wav


def arguments(tmp_path, *extra):
    return cli.build_parser().parse_args(["run", "/synthetic/source.wav", "--out", str(tmp_path / "jobs"),
        "--asr-execution", "external", "--tts-execution", "external",
        "--translate-execution", "external", "--rewrite-execution", "external", *extra])


def test_external_services_are_default_and_bad_environment_never_falls_back_to_mock(monkeypatch):
    monkeypatch.delenv("YT2ZH_BACKEND", raising=False)
    assert cli._resolve_backend(None) == "omlx"
    monkeypatch.setenv("YT2ZH_BACKEND", "misspelled")
    with pytest.raises(ValueError):
        cli._resolve_backend(None)
    assert cli._resolve_backend("mock") == "mock"


def test_new_cli_config_uses_independent_versioned_audio_and_text_roles(tmp_path, monkeypatch):
    for variable in ("YT2ZH_BACKEND", "OMLX_BASE_URL", "LMSTUDIO_BASE_URL"):
        monkeypatch.delenv(variable, raising=False)
    options = cli_commands.options_from_args(arguments(tmp_path))
    assert options.config_version == 2 and not options.mock
    assert options.services.roles["asr"].provider_id == options.services.roles["tts"].provider_id == "audio"
    assert options.services.roles["translate"].provider_id == options.services.roles["rewrite"].provider_id == "text"
    assert options.services.roles["asr"].model_id == "Qwen3-ASR-1.7B-8bit"
    assert options.services.roles["tts"].model_id == "Qwen3-TTS-12Hz-1.7B-Base-8bit"
    assert options.services.roles["translate"].model_id == "index-translate-9b"
    assert options.services.roles["rewrite"].model_id == "index-homura-9b"


def test_model_and_language_overrides_change_only_explicit_roles(tmp_path):
    options = cli_commands.options_from_args(arguments(tmp_path, "--asr-model", "speech-new", "--rewrite-model", "duration-new", "--source-language", "en", "--asr-prompt", "MLX terminology"))
    assert options.services.roles["asr"].model_id == "speech-new"
    assert options.services.roles["asr"].language == "en" and options.services.roles["asr"].prompt == "MLX terminology"
    assert options.services.roles["rewrite"].model_id == "duration-new"
    assert options.services.roles["translate"].model_id == "index-translate-9b"


def test_high_quality_never_silently_substitutes_models(tmp_path):
    normal = cli_commands.options_from_args(arguments(tmp_path))
    high = cli_commands.options_from_args(arguments(tmp_path, "--quality", "high"))
    assert normal.services.model_dump() == high.services.model_dump()


def test_empty_rewrite_explicitly_disables_role_without_main_fallback(tmp_path):
    options = cli_commands.options_from_args(arguments(tmp_path, "--rewrite-model", ""))
    assert options.services.roles["rewrite"] is None
    assert options.services.roles["translate"].model_id == "index-translate-9b"


def test_rerun_without_existing_job_rejects_before_root_creation(tmp_path, capsys):
    root = tmp_path / "jobs"
    result = cli.main(["run", "/synthetic/source.wav", "--mock", "--out", str(root), "--rerun-from", "translate"])
    assert result == 2 and json.loads(capsys.readouterr().out)["error"]["code"] == "CONFIG_INVALID"
    assert not root.exists()


def test_keyboard_interrupt_persists_canceled_and_uses_exit_130(tmp_path, monkeypatch, capsys):
    source = make_test_wav(tmp_path / "input.wav", seconds=2)
    root = tmp_path / "jobs"
    def interrupt(runner, value):
        runner.status.state = "running"
        runner.status.current_stage = "download"
        runner.status.stages["download"] = "running"
        runner._save()
        raise KeyboardInterrupt()
    monkeypatch.setattr(JobRunner, "run", interrupt)
    result = cli.main(["run", str(source), "--mock", "--no-clone", "--output", "wav", "--out", str(root)])
    captured = capsys.readouterr()
    assert result == 130 and "Traceback" not in captured.out + captured.err
    output = json.loads(captured.out)
    record = json.loads((root / output["job_id"] / "job.json").read_text())
    assert record["state"] == "canceled" and record["current_stage"] is None
    assert record["stages"]["download"] == "pending"


def test_cmd_run_delegates_to_shared_adapter(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(cli_commands, "dispatch", lambda args: seen.append(args.command) or 5)
    assert cli.cmd_run(arguments(tmp_path)) == 5 and seen == ["run"]
