import importlib.util
import json
from argparse import Namespace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("soak_runtime", ROOT / "tools/soak_runtime.py")
soak = importlib.util.module_from_spec(spec)
spec.loader.exec_module(soak)


@pytest.mark.parametrize("value", ["nan", "inf", "-1", "0"])
def test_soak_requires_bounded_positive_duration(value):
    with pytest.raises(Exception): soak.positive(value)


def test_soak_rejects_nonlocal_or_credentialed_url():
    for url in ("http://example.com", "http://user:secret@localhost", "http://localhost?token=secret", "file:///tmp/x"):
        with pytest.raises(ValueError): soak.validate_base_url(url)


def test_observe_needs_token_and_exports_no_exception_secret(tmp_path, monkeypatch):
    monkeypatch.delenv("YT2ZH_TOKEN", raising=False)
    output = tmp_path / "report.json"
    assert soak.main(["--mode", "observe", "--base-url", "http://localhost:1", "--duration", "1", "--output", str(output)]) == 1
    report = json.loads(output.read_text())
    assert report["status"] == "FAIL" and report["error"] == "ValueError"
    assert output.stat().st_mode & 0o777 == 0o600


def test_observe_safe_projection_and_failure_reporting(monkeypatch):
    monkeypatch.setenv("YT2ZH_TOKEN", "never-export-token")
    class Response:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self, n):
            return json.dumps({"secret": "never-export-token", "resources": {name: {"active": 0, "limit": 1, "waiting": 0} for name in ("inference", "media_cpu", "download")}, "memory": {}}).encode()
    class Opener:
        def open(self, req, timeout): return Response()
    monkeypatch.setattr(soak.urllib.request, "build_opener", lambda *args: Opener())
    result = soak.observe(Namespace(base_url="http://localhost:1", duration=.02, interval=.1))
    assert result["status"] == "PASS"
    assert "never-export-token" not in json.dumps(result)
