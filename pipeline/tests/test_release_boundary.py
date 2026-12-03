"""Sealed application resources must never enter the development update path."""
import os
from pathlib import Path

import pytest
from yt2zh import engine, cli
from yt2zh.errors import StageError


def test_release_cli_never_restores_homebrew(monkeypatch, tmp_path):
    monkeypatch.setattr(cli.sys, 'prefix', str(tmp_path))
    monkeypatch.setattr(cli.os.path, 'isdir', lambda _: True)
    env = {'YT2ZH_BUNDLED_RUNTIME': '1', 'PATH': '/opt/homebrew/bin:/evil:/usr/bin'}
    assert cli._prepend_subprocess_paths(env) == [str(tmp_path / 'bin'), '/usr/bin', '/bin', '/usr/sbin', '/sbin']


def test_release_updater_rejected_before_spawn(monkeypatch):
    monkeypatch.setenv('YT2ZH_BUNDLED_RUNTIME', '1')
    updater = engine.EngineUpdater()
    with pytest.raises(StageError) as caught:
        updater.start()
    assert caught.value.code == 'ENGINE_BUNDLED_READ_ONLY'
    assert updater.thread is None and updater.busy is False


def test_direct_packaged_python_detected_by_manifest(monkeypatch, tmp_path):
    from yt2zh.release_mode import is_bundled
    monkeypatch.delenv('YT2ZH_BUNDLED_RUNTIME',raising=False)
    monkeypatch.setattr(engine.sys,'prefix',str(tmp_path))
    (tmp_path/'runtime-manifest.json').write_text('{}')
    assert is_bundled()
    assert engine._is_managed(str(tmp_path/'bin/yt-dlp')) is False


def test_release_finder_never_uses_user_tool(monkeypatch,tmp_path):
    monkeypatch.setenv('YT2ZH_BUNDLED_RUNTIME','1')
    monkeypatch.setattr(engine.sys,'prefix',str(tmp_path/'runtime'))
    monkeypatch.setattr(engine,'MANAGED_BIN_DIR',tmp_path)
    user=tmp_path/'yt-dlp';user.write_text('unsafe');user.chmod(0o755)
    monkeypatch.setattr(engine.shutil,'which',lambda name:str(user))
    assert engine._find_ytdlp() is None


def test_release_download_entry_also_readonly(monkeypatch,tmp_path):
    monkeypatch.setenv('YT2ZH_BUNDLED_RUNTIME','1')
    monkeypatch.setattr(engine,'MANAGED_BIN_DIR',tmp_path/'new')
    with pytest.raises(StageError,match='内置引擎'): engine.download_managed_binary()
    assert not (tmp_path/'new').exists()


def test_release_update_api_cannot_be_bypassed(monkeypatch,tmp_path):
    from fastapi.testclient import TestClient
    from yt2zh.server import create_app
    monkeypatch.setenv('YT2ZH_BUNDLED_RUNTIME','1')
    def forbidden(*a,**k): raise AssertionError('read-only decision must precede subprocess/probe')
    monkeypatch.setattr(engine,'ytdlp_info',forbidden)
    with TestClient(create_app(tmp_path/'jobs',token='t'),headers={'X-YT2ZH-Token':'t'}) as client:
        response=client.post('/engine/update')
        assert response.status_code==409
        assert response.json()['error']['code']=='ENGINE_BUNDLED_READ_ONLY'


@pytest.mark.parametrize('receipt',[b'',b'invalid yt-dlp_macos\n',b'0'*63+b' yt-dlp_macos\n'])
def test_update_without_valid_receipt_preserves_original(monkeypatch,tmp_path,receipt):
    monkeypatch.delenv('YT2ZH_BUNDLED_RUNTIME',raising=False)
    monkeypatch.setattr(engine,'MANAGED_BIN_DIR',tmp_path)
    original=tmp_path/'yt-dlp';original.write_bytes(b'original')
    blob=b'x'*(engine.MIN_BINARY_BYTES+1)
    monkeypatch.setattr(engine,'_fetch_bytes',lambda url,timeout=0: receipt if 'SHA2' in url else blob)
    with pytest.raises(StageError): engine.download_managed_binary()
    assert original.read_bytes()==b'original' and not list(tmp_path.glob('*.tmp'))


def test_cancel_or_network_receipt_failure_never_replaces_binary(monkeypatch,tmp_path):
    monkeypatch.setattr(engine,'MANAGED_BIN_DIR',tmp_path)
    original=tmp_path/'yt-dlp';original.write_bytes(b'old')
    def fetch(url,timeout=0):
        if 'SHA2' in url: raise OSError('checksum server offline')
        return b'x'*(engine.MIN_BINARY_BYTES+1)
    monkeypatch.setattr(engine,'_fetch_bytes',fetch)
    with pytest.raises(OSError): engine.download_managed_binary()
    assert original.read_bytes()==b'old'


def test_downloader_ignores_exec_config_and_plugins(monkeypatch):
    from types import SimpleNamespace
    from yt2zh.stages import download
    commands=[]
    monkeypatch.setattr(download.shutil,'which',lambda n:'/locked/bin/yt-dlp')
    monkeypatch.setattr(download,'_run_cancellable',lambda args,**kw:(commands.append(args) or SimpleNamespace(returncode=0,stderr='')))
    download.run_yt_dlp(['https://youtube.com/watch?v=12345678901'])
    assert commands[0][1:4]==['--ignore-config','--no-plugin-dirs','--no-remote-components']


@pytest.mark.parametrize('option',[{'backend_mode':'embedded'},{'separate_vocals':True}])
def test_release_optional_models_fail_before_execution(monkeypatch,option):
    from yt2zh.runtime import option_issue
    from yt2zh.schemas import JobOptions
    monkeypatch.setenv('YT2ZH_BUNDLED_RUNTIME','1')
    monkeypatch.delenv('YT2ZH_MOCK',raising=False)
    expected = 'CONFIG_UNSUPPORTED' if option.get('backend_mode') == 'embedded' else 'RUNTIME_PROFILE_UNSUPPORTED'
    assert option_issue(JobOptions(**option))[0] == expected


def test_explicit_mock_remains_available_in_release(monkeypatch):
    from yt2zh.runtime import option_issue
    from yt2zh.schemas import JobOptions
    monkeypatch.setenv('YT2ZH_BUNDLED_RUNTIME','1')
    assert option_issue(JobOptions(mock=True,separate_vocals=True)) is None
