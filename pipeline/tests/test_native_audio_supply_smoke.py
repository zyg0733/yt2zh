"""Native smoke provenance rejects missing/external audio paths; not native PASS."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import pytest
ROOT=Path(__file__).resolve().parents[2];sys.path.insert(0,str(ROOT/'tools'))
import alignment_runtime_supply as supply
import macho_runtime


@pytest.mark.parametrize('fault',['missing_tts','external_codec','missing_worker','external_text_worker','missing_qwen_text','import_failed'])
def test_native_smoke_rejects_incomplete_or_external_audio_import_provenance(tmp_path,monkeypatch,fault):
    root=tmp_path/'runtime';root.mkdir()
    monkeypatch.setattr(supply.platform,'system',lambda:'Darwin');monkeypatch.setattr(supply.platform,'machine',lambda:'arm64')
    monkeypatch.setattr(supply,'check',lambda *args:None);monkeypatch.setattr(macho_runtime,'inspect_runtime',lambda *args:([],[]))
    names={'prefix','base','stdlib','package','mlx_audio','transformers','native_asr','native_tts','codec','speaker','audio_io','audio_model','audio_worker','managed_audio'}
    names.update({'mlx_lm', 'qwen_text', 'text_worker', 'text_model', 'text_response'})
    values={name:str(root/name) for name in names}
    if fault=='missing_qwen_text':values.pop('qwen_text')
    if fault=='external_text_worker':values['text_worker']=str(tmp_path/'outside-text.py')
    if fault=='missing_tts':values.pop('native_tts')
    if fault=='missing_worker':values.pop('audio_worker')
    if fault=='external_codec':values['codec']=str(tmp_path/'outside-codec.py')
    def run(command,**kwargs):
        assert command[1:3]==['-I','-B'] and kwargs['env']['HF_HUB_OFFLINE']=='1'
        return SimpleNamespace(returncode=1 if fault=='import_failed' else 0,
            stdout=json.dumps(values),stderr='synthetic missing audio dependency' if fault=='import_failed' else '')
    monkeypatch.setattr(supply.subprocess,'run',run)
    with pytest.raises(supply.supply.SupplyError):supply.native_check(root)
