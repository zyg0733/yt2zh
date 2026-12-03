"""Native audio inspection is read-only; no model libraries are imported."""
import json
from pathlib import Path
import pytest
from yt2zh import audio_model as models


def weights(path,names):
    header={name:{'dtype':'F32','shape':[1],'data_offsets':[n*4,n*4+4]} for n,name in enumerate(names)}
    raw=json.dumps(header,separators=(',',':')).encode();raw+=b' '*((-len(raw))%8)
    path.write_bytes(len(raw).to_bytes(8,'little')+raw+b'\0'*len(names)*4)


def installed(root,role):
    root.mkdir()
    config={'model_type':'qwen3_asr' if role=='asr' else 'qwen3_tts'}
    if role=='asr':config['thinker_config']={'model_type':'qwen3_asr'}
    if role=='tts':config.update(tts_model_type='base',speaker_encoder_config={'hidden_size':8})
    (root/'config.json').write_text(json.dumps(config))
    for name in ('tokenizer_config.json','preprocessor_config.json','vocab.json'):(root/name).write_text('{}')
    (root/'merges.txt').write_text('# test BPE\na b\n')
    names=['audio_tower.weight','model.weight'] if role=='asr' else ['speaker_encoder.weight','talker.weight']
    weights(root/'model.safetensors',names)
    (root/'model.safetensors.index.json').write_text(json.dumps({'weight_map':{name:'model.safetensors' for name in names}}))
    if role=='tts':
        codec=root/'speech_tokenizer';codec.mkdir()
        (codec/'config.json').write_text(json.dumps({'model_type':'qwen3_tts_tokenizer_12hz','encoder_config':{'hidden_size':8},'decoder_config':{'hidden_size':8},'input_sample_rate':24000,'output_sample_rate':24000}))
        weights(codec/'model.safetensors',['encoder.weight','decoder.weight'])
    return root


@pytest.fixture(params=['asr','tts'])
def model(tmp_path,request):return installed(tmp_path/request.param,request.param),request.param


def test_digest_covers_every_consumed_component_and_readme_is_not_generation(model):
    path,role=model;initial=models.inspect_model(path,role=role)
    assert initial['model_id']==models.MODEL_IDS[role] and initial['role']==role
    assert initial['capability_status']=='declared_from_local_files_not_inference'
    (path/'README.md').write_text('notes only')
    assert models.inspect_model(path,role=role)['model_sha256']==initial['model_sha256']
    for file in initial['files']:
        name=file['name'];before=(path/name).read_bytes()
        (path/name).write_bytes(before[:-1]+bytes([before[-1]^1]) if name.endswith('.safetensors') else before+b' ')
        assert models.inspect_model(path,role=role)['model_sha256']!=initial['model_sha256']
        with pytest.raises(ValueError):models.verify_model(path,initial['model_sha256'],role=role)
        (path/name).write_bytes(before)


@pytest.mark.parametrize('name',['config.json','model.safetensors','vocab.json','tokenizer_config.json'])
def test_component_symlinks_are_rejected(model,name):
    path,role=model;file=path/name;other=path.parent/'outside';file.rename(other);file.symlink_to(other)
    with pytest.raises((ValueError,OSError)):models.inspect_model(path,role=role)


def test_unindexed_extra_weights_cannot_be_implicitly_loaded(model):
    path,role=model;(path/'unregistered.safetensors').write_bytes(b'extra')
    with pytest.raises(ValueError):models.inspect_model(path,role=role)


def test_index_cannot_reference_parent(model):
    path,role=model;(path/'model.safetensors.index.json').write_text('{"weight_map":{"x":"../outside.safetensors"}}')
    with pytest.raises(ValueError):models.inspect_model(path,role=role)


def test_roles_cannot_be_interchanged(model):
    path,role=model
    with pytest.raises(ValueError):models.inspect_model(path,role='tts' if role=='asr' else 'asr')


def test_no_model_code_execution_is_declared(model):
    path,role=model;(path/'tokenizer_config.json').write_text('{"auto_map":{"AutoTokenizer":"custom.Tokenizer"}}')
    with pytest.raises(ValueError):models.inspect_model(path,role=role)


@pytest.mark.parametrize('broken',['encoder','decoder','speaker','codec_link','root_link'])
def test_voice_clone_requires_actual_complete_components(tmp_path,broken):
    path=installed(tmp_path/'tts','tts');config=json.loads((path/'config.json').read_text())
    codec=json.loads((path/'speech_tokenizer/config.json').read_text())
    if broken=='encoder':codec.pop('encoder_config')
    if broken=='decoder':codec.pop('decoder_config')
    if broken=='speaker':config.pop('speaker_encoder_config')
    (path/'config.json').write_text(json.dumps(config));(path/'speech_tokenizer/config.json').write_text(json.dumps(codec))
    if broken=='codec_link':
        (path/'speech_tokenizer').rename(tmp_path/'outside');(path/'speech_tokenizer').symlink_to(tmp_path/'outside')
    if broken=='root_link':
        path.rename(tmp_path/'outside');path.symlink_to(tmp_path/'outside')
    with pytest.raises((ValueError,OSError)):models.inspect_model(path,role='tts')


def test_forced_aligner_is_not_accepted_as_transcription_model(tmp_path):
    path=installed(tmp_path/'asr','asr')
    value=json.loads((path/'config.json').read_text());value['thinker_config']['model_type']='qwen3_forced_aligner'
    (path/'config.json').write_text(json.dumps(value))
    with pytest.raises(ValueError):models.inspect_model(path,role='asr')


@pytest.mark.parametrize('part',['main_speaker','codec_encoder','codec_type','truncated','index_keys','empty_component'])
def test_structurally_incomplete_clone_is_not_declared_usable(tmp_path,part):
    path=installed(tmp_path/'tts','tts')
    if part=='main_speaker':
        weights(path/'model.safetensors',['talker.weight']);(path/'model.safetensors.index.json').write_text('{"weight_map":{"talker.weight":"model.safetensors"}}')
    elif part=='codec_encoder':weights(path/'speech_tokenizer/model.safetensors',['decoder.weight'])
    elif part=='codec_type':
        file=path/'speech_tokenizer/config.json';value=json.loads(file.read_text());value['model_type']='different_codec';file.write_text(json.dumps(value))
    elif part=='truncated':
        file=path/'speech_tokenizer/model.safetensors';file.write_bytes(file.read_bytes()[:-1])
    elif part=='index_keys':(path/'model.safetensors.index.json').write_text('{"weight_map":{"speaker_encoder.nonexistent":"model.safetensors","talker.weight":"model.safetensors"}}')
    else:
        file=path/'speech_tokenizer/model.safetensors';header={'encoder.weight':{'dtype':'F32','shape':[0],'data_offsets':[0,0]},'decoder.weight':{'dtype':'F32','shape':[1],'data_offsets':[0,4]}}
        raw=json.dumps(header).encode();file.write_bytes(len(raw).to_bytes(8,'little')+raw+b'\0'*4)
    with pytest.raises(ValueError):models.inspect_model(path,role='tts')


@pytest.fixture
def discovery_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in ("OMLX_BASE_PATH", "OMLX_MODEL_DIR", "HF_HOME", "HF_HUB_CACHE", "UNSLOTH_STUDIO_HOME", "UNSLOTH_HOME"):
        monkeypatch.delenv(key, raising=False)
    return tmp_path


def test_discovery_falls_through_invalid_engine_copy_and_honors_explicit_path(discovery_home):
    from yt2zh import model_discovery as discovery
    name = discovery.MODEL_NAMES["asr"]
    wrong = discovery_home / ".omlx/models/mlx-community" / name
    wrong.parent.mkdir(parents=True)
    installed(wrong, "tts")
    lm = discovery_home / ".lmstudio"
    lm.mkdir()
    custom = discovery_home / "已有模型"
    (lm / "settings.json").write_text(json.dumps({"downloadsFolder": str(custom)}), encoding="utf-8-sig")
    match = custom / "mlx-community" / name
    match.parent.mkdir(parents=True)
    installed(match, "asr")
    result = models.inspect_model(role="asr")
    assert result["installation_source"] == "LM Studio"
    assert result["model_path"] == str(match)
    assert result["model_sha256"] == models.inspect_model(match, role="asr")["model_sha256"]
    with pytest.raises(ValueError):
        models.inspect_model(wrong, role="asr")
    with pytest.raises(FileNotFoundError):
        models.inspect_model(discovery_home / "explicit-missing", role="asr")


def test_discovery_reads_configured_omlx_library_and_skips_redirected_root(discovery_home):
    from yt2zh import model_discovery as discovery
    name = discovery.MODEL_NAMES["tts"]
    base = discovery_home / "engine"
    base.mkdir()
    bootstrap = discovery_home / "Library/Application Support/oMLX/base-path"
    bootstrap.parent.mkdir(parents=True)
    bootstrap.write_text(str(base))
    root = discovery_home / "shared-mlx"
    root.mkdir()
    forbidden = discovery_home / "redirect"
    forbidden.symlink_to(root, target_is_directory=True)
    (base / "settings.json").write_text(json.dumps({"model": {"model_dirs": [str(forbidden)]}}))
    match = installed(root / name, "tts")
    with pytest.raises(FileNotFoundError):
        models.inspect_model(role="tts")
    (base / "settings.json").write_text(json.dumps({"model": {"model_dirs": [str(forbidden), str(root)]}}))
    result = models.inspect_model(role="tts")
    assert (result["installation_source"], result["model_path"]) == ("oMLX", str(match))


def test_discovery_hub_ref_is_bounded_and_linked_snapshot_does_not_block_other_copy(discovery_home, monkeypatch):
    from yt2zh import model_discovery as discovery
    name = discovery.MODEL_NAMES["asr"]
    hub = discovery_home / "hf"
    monkeypatch.setenv("HF_HUB_CACHE", str(hub))
    repo = hub / ("models--mlx-community--" + name)
    ref = repo / "refs/main"
    ref.parent.mkdir(parents=True)
    commit = "a" * 40
    snapshot = repo / "snapshots" / commit
    snapshot.parent.mkdir(parents=True)
    installed(snapshot, "asr")
    ref.write_text("../" + commit)
    with pytest.raises(FileNotFoundError):
        models.inspect_model(role="asr")
    ref.write_text(commit)
    assert models.inspect_model(role="asr")["installation_source"] == "Hugging Face"
    cfg = snapshot / "config.json"
    blob = discovery_home / "outside"
    cfg.rename(blob)
    cfg.symlink_to(blob)
    with pytest.raises(discovery.LinkedSnapshot):
        models.inspect_model(role="asr")
    with pytest.raises((ValueError, OSError)):
        models.inspect_model(snapshot, role="asr")
    custom = discovery_home / ".mlx-serve/models/mlx-community" / name
    custom.parent.mkdir(parents=True)
    installed(custom, "asr")
    assert models.inspect_model(role="asr")["installation_source"] == "mlx-serve"
