"""Compile and execute Swift against live Python API fixtures, not regex checks."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from yt2zh.runtime import MemorySnapshot
from yt2zh.schemas import JobOptions
from yt2zh.server import create_app


def test_python_payloads_decode_in_swift(tmp_path):
    compiler = shutil.which("swiftc")
    if not compiler: pytest.skip("Swift compiler is unavailable; native gate not claimed")
    root = Path(__file__).resolve().parents[2]
    app = create_app(tmp_path / "jobs", token="test")
    app.state.manager.scheduler._memory_provider = lambda: MemorySnapshot(64, 40, "fixture")
    runner = app.state.manager.create("local-fixture", JobOptions(mock=True))
    (runner.job_dir / "07_outputs.json").write_text(json.dumps({"audio": "07_output.wav", "srt_zh": "07_subtitles.zh.srt"}))
    old = JobOptions().model_dump(); old.pop("priority")
    with TestClient(app) as client:
        client.headers["X-YT2ZH-Token"] = "test"
        waiting = runner.status.model_dump()
        waiting.update(state="awaiting_review", current_stage=None,
                       review_checkpoint={"revision":"a"*64,"revision_number":1,"approved":False})
        fixtures = {"normal_options": old,
            "high_options": JobOptions(priority="high", review_before_tts=True, review_before_translate=True).model_dump(),
            "waiting_status": waiting,
            "outputs": client.get(f"/jobs/{runner.job_id}/artifacts/mux").json(),
            "metrics": client.get(f"/jobs/{runner.job_id}/metrics").json(),
            "capabilities": client.post("/runtime/capabilities", json={"options": JobOptions(mock=True).model_dump()}).json(),
            "preflight": client.post("/runtime/preflight", json={"options": JobOptions(mock=True).model_dump()}).json()}
        app.state.manager.scheduler._memory_provider = lambda: MemorySnapshot(0, 0, "unavailable")
        fixtures["unknown_memory"] = client.post("/runtime/preflight", json={"options": JobOptions(mock=True).model_dump()}).json()
        from yt2zh.schemas import JobStatus, SourceReviewCheckpoint
        source_waiting = runner.status.model_dump()
        source_waiting.update(state="awaiting_review", review_checkpoint_kind="source",
                              source_review_checkpoint=SourceReviewCheckpoint(token="b"*64, source_revision="c"*64,
                                  source_revision_number=0, glossary_token="d"*64).model_dump())
        fixtures["source_waiting_status"] = JobStatus.model_validate(source_waiting).model_dump()
    path = tmp_path / "fixtures.json"; path.write_text(json.dumps(fixtures))
    executable = tmp_path / "contract-smoke"
    result = subprocess.run([compiler, "-swift-version", "6",
        str(root / "app/yt2zh/Core/ProviderConfiguration.swift"), str(root / "app/yt2zh/Core/ManagedAlignmentConfiguration.swift"),
        str(root / "app/yt2zh/Core/ManagedAudioConfiguration.swift"), str(root / "app/yt2zh/Core/TranscriptionRecovery.swift"),
        str(root / "app/yt2zh/Core/ReviewContracts.swift"), str(root / "app/yt2zh/Core/SourceReview.swift"), str(root / "app/yt2zh/Core/SourceStructure.swift"),
        str(root / "app/yt2zh/Core/ReviewEditing.swift"),
        str(root / "app/yt2zh/Core/VoiceReferenceContracts.swift"),
        str(root / "app/yt2zh/Core/ReferenceProcessing.swift"),
        str(root / "app/yt2zh/Models/Contract.swift"), str(root / "app/yt2zh/Models/RuntimeContracts.swift"),
        str(root / "verifier/v11/contract_smoke.swift"), "-o", str(executable)], capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stderr
    result = subprocess.run([str(executable), str(path)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert "PASS:" in result.stdout
