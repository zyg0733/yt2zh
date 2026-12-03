"""Known-text multipart protocol, complete evidence and independent admission."""
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading

import pytest
from pydantic import ValidationError

from yt2zh.alignment_contracts import AlignmentEvidenceError, validate_alignment_words
from yt2zh.backends.factory import build_backends, service_client
from yt2zh.backends.forced_aligner import KnownTextAligner, canonical_alignment_language
from yt2zh.backends.omlx_client import OmlxError
from yt2zh.providers import AlignmentBinding, ProviderProfile, ServiceConfig, local_service_config
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, digest, request_scope
from yt2zh.schemas import JobOptions, Word
from yt2zh import runtime, wavutil


def configured(*, mode="dubbed"):
    config=local_service_config()
    config.alignment=AlignmentBinding(provider_id="audio", model_id="Qwen3-ForcedAligner-0.6B-8bit")
    if mode == "source_and_dubbed": config.alignment.source_language = "en"
    return JobOptions(services=config, forced_alignment=mode)


def test_disabled_default_preserves_four_roles_serialization_and_required_models():
    options=JobOptions();config=options.services
    assert "alignment" not in config.model_dump() and "forced_alignment" not in options.model_dump()
    assert set(config.roles)=={"asr","translate","rewrite","tts"}
    before={role:config.role_fingerprint(role) for role in config.roles}
    models=runtime.required_models(options)
    config.alignment=AlignmentBinding(provider_id="audio",model_id="Qwen3-ForcedAligner-0.6B-8bit")
    assert before=={role:config.role_fingerprint(role) for role in config.roles}
    assert runtime.required_models(options)==models
    assert build_backends(options).aligner is None
    assert all(row['role']!='alignment' for row in config.upload_summary())


@pytest.mark.parametrize('field,value',[('name','renamed'),('credential_env','PRIVATE_ALIGNMENT_KEY'),
    ('timeout',100),('audio_timeout',200),('concurrency',2)])
def test_alignment_fingerprint_excludes_transport_credentials_and_labels(field,value):
    config=configured().services;before=config.alignment_fingerprint()
    setattr(config.providers[0],field,value)
    assert config.alignment_fingerprint()==before


@pytest.mark.parametrize('change',['model','protocol','endpoint'])
def test_alignment_fingerprint_includes_actual_generation_contract(change):
    config=configured().services;before=config.alignment_fingerprint()
    if change=='model':config.alignment.model_id='different-aligner'
    elif change=='protocol':config.alignment.protocol='omlx_known_text'
    else:config.providers[0].base_url='http://127.0.0.1:9000/custom/v1'
    assert config.alignment_fingerprint()!=before


@pytest.mark.parametrize('dialect',['lmstudio','openai','siliconflow'])
def test_vendor_dialect_cannot_claim_unimplemented_known_text_protocol(dialect):
    raw=configured().services.model_dump()
    raw['providers'].append(dict(id='align',name='alignment',dialect=dialect,base_url='http://127.0.0.1:9010/v1'))
    raw['alignment']['provider_id']='align'
    with pytest.raises(ValidationError):ServiceConfig.model_validate(raw)


def test_missing_provider_and_conflicting_protocol_modes_are_rejected():
    raw=configured().services.model_dump();raw['alignment']['provider_id']='missing'
    with pytest.raises(ValidationError):ServiceConfig.model_validate(raw)
    with pytest.raises(ValidationError):JobOptions(services=configured().services,forced_alignment='dubbed',realign_subtitles=True)
    result=runtime.preflight(JobOptions(forced_alignment='dubbed'))
    assert not result['ok'] and result['error_code']=='ALIGNMENT_CONFIG_REQUIRED'


@pytest.mark.parametrize('mode,source_roles',[('dubbed',['asr']),('source_and_dubbed',['asr','alignment'])])
def test_alignment_uses_its_own_role_resource_and_upload_disclosure(mode,source_roles):
    options=configured(mode=mode)
    assert runtime._stage_roles('transcribe',options)==source_roles
    assert runtime._stage_roles('mux',options)==['alignment']
    assert runtime.stage_resource('mux',options)=='inference'
    binding=runtime.stage_model_bindings('mux',options)[0]
    assert binding['role']=='alignment' and binding['execution_scope']=='external_http'
    assert binding['provider_concurrency']==1 and runtime.stage_admission('mux',options)[0]==0
    row=next(row for row in runtime.preflight(options)['upload_summary'] if row['role']=='alignment')
    assert row['data_types']==(['dubbed_audio','actual_spoken_text'] if mode=='dubbed' else
                              ['source_audio','known_source_text','dubbed_audio','actual_spoken_text'])


def test_alignment_only_provider_is_discovered_by_explicit_local_preflight(monkeypatch):
    options=configured();config=options.services
    for profile in config.providers:profile.discovery='disabled'
    config.providers.append(ProviderProfile(id='align',name='known text',dialect='openai_compatible',
        base_url='http://127.0.0.1:9010/v1',discovery='disabled'))
    config.alignment.provider_id='align'
    result=runtime.preflight(options,probe=True)
    assert result['services']['align']['required_models']==['Qwen3-ForcedAligner-0.6B-8bit']
    assert result['services']['align']['inventory_status']=='not_probed'


def test_cloud_alignment_configuration_is_constructed_but_never_probed(monkeypatch):
    options=configured();config=options.services
    for profile in config.providers:profile.discovery='disabled'
    config.providers.append(ProviderProfile(id='align',name='explicit custom protocol',dialect='openai_compatible',
        base_url='https://alignment.example.invalid/v1',deployment='cloud'))
    config.alignment.provider_id='align'
    monkeypatch.setattr(type(service_client(config,'alignment')),'list_models',lambda self:pytest.fail('cloud query forbidden'))
    assert runtime.preflight(options,probe=True)['services']['align']['inventory_status']=='not_probed'
    assert build_backends(options).aligner.client.base_url=='https://alignment.example.invalid/v1'


@pytest.mark.parametrize('language,wire',[('en','English'),('English','English'),('zh','Chinese'),
    ('CHINESE','Chinese'),('yue','Cantonese'),('ja','Japanese'),('pt','Portuguese')])
def test_alignment_uses_explicit_official_language_names(language,wire):
    assert canonical_alignment_language(language)==wire


def test_complete_words_keep_units_and_allow_zero_duration_punctuation():
    words=[{'word':'你','start':.1,'end':.3},{'text':'好','start_time':.3,'end_time':.5},
           {'text':'。','start':.5,'end':.5}]
    result=validate_alignment_words(words,'你好。',1)
    assert tuple(w.text for w in result)==('你','好','。')
    assert validate_alignment_words(result,'你好。',1)==result


@pytest.mark.parametrize('words,duration',[
    ([{'text':'Hello','start':True,'end':.5}],1),
    ([{'text':'Hello','start':'0','end':.5}],1),
    ([{'text':'Hello','start':0,'end':float('nan')}],1),
    ([{'text':'Hello','start':0,'end':float('inf')}],1),
    ([{'text':'Hello','start':0,'end':1.01}],1),
    ([{'text':'Hello','start':.5,'end':.5}],1),
    ([{'text':'Hello','start':-.1,'end':.5}],1),
    ([{'text':'Hello','start':0,'end':.5},{'text':'!','start':.4,'end':.5}],1),
    ([{'text':'different','start':0,'end':.5}],1),
    ([{'text':'Hel','start':0,'end':.5}],1),
    ([{'text':'Hello','word':'other','start':0,'end':.5}],1),
    ([{'text':'Hello','start':0,'end':.5}],True),([],1),
])
def test_incomplete_invalid_or_ambiguous_word_evidence_never_passes(words,duration):
    with pytest.raises(AlignmentEvidenceError) as error:validate_alignment_words(words,'Hello',duration)
    assert error.value.execution_state=='invalid_response' and error.value.response_received
    assert 'Hello' not in str(error.value) and 'different' not in str(error.value)


@pytest.fixture
def loopback(tmp_path):
    requests=[];response={'words':[{'word':'Hello','start':.1,'end':.6}],'provider_extra':{'unit':'word'}}
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body=self.rfile.read(int(self.headers['Content-Length']))
            envelope=('Content-Type: '+self.headers['Content-Type']+'\r\nMIME-Version: 1.0\r\n\r\n').encode()+body
            parts=BytesParser(policy=policy.default).parsebytes(envelope)
            fields={p.get_param('name',header='content-disposition'):p.get_payload(decode=True) for p in parts.iter_parts()}
            requests.append(dict(path=self.path,fields=fields,authorization=self.headers.get('Authorization')))
            raw=json.dumps(response).encode();self.send_response(response.get('_http_status',200));self.send_header('Content-Length',str(len(raw)))
            if response.get('_location'):self.send_header('Location',response['_location'])
            self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(raw)
        def log_message(self,*args):pass
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler);thread=threading.Thread(target=lambda:server.serve_forever(poll_interval=.02),daemon=True);thread.start()
    options=configured();options.services.providers[0].base_url=f'http://127.0.0.1:{server.server_port}/gateway/v1'
    options.services.providers[0].credential_env='TEST_ALIGNMENT_KEY'
    client=service_client(options.services,'alignment')
    backend=KnownTextAligner(options.services.alignment.model_id,client=client)
    audio=tmp_path/'input.wav';wavutil.write_wav(audio,wavutil.sine(1))
    try:yield backend,audio,requests,response,tmp_path
    finally:server.shutdown();server.server_close();thread.join(2)


def test_actual_multipart_passes_known_text_language_and_complete_pcm_and_journals_alignment(loopback):
    backend,audio,requests,response,job=loopback;journal=RequestJournal(job);backend.client.set_request_observer(journal)
    with request_scope(None,'known-text-object','mux'):
        result=backend.align(audio,'Hello','en')
    assert result.raw_response==response and len(result.words)==1
    request=requests[0];assert request['path']=='/gateway/v1/audio/transcriptions'
    assert request['fields']=={'model':backend.model.encode(),'text':b'Hello','language':b'English',
        'response_format':b'verbose_json','file':audio.read_bytes()}
    rows=RequestJournal(job)._read()['attempts'];assert len(rows)==1 and rows[0]['role']=='alignment' and rows[0]['state']=='received'
    with pytest.raises(RequestReplayBlocked), request_scope(None,'known-text-object','mux'):backend.align(audio,'Hello','en')
    assert len(requests)==1


def test_job_runner_binds_alignment_observer_and_cancellation(loopback):
    from yt2zh.backends.mock import mock_backends
    from yt2zh.errors import JobCanceledError
    from yt2zh.job import JobRunner
    backend,audio,requests,response,job=loopback
    backends=mock_backends();backends.aligner=backend
    options=configured();options.mock=True
    runner=JobRunner(str(audio),options,backends,job/'jobs')
    with request_scope(None,'known-text-object','mux'):backend.align(audio,'Hello','en')
    rows=RequestJournal(runner.job_dir)._read()['attempts']
    assert len(rows)==1 and rows[0]['role']=='alignment' and rows[0]['state']=='received'
    runner.cancel()
    with pytest.raises(JobCanceledError):backend.align(audio,'Hello','en')
    assert len(requests)==1


def test_alignment_uses_only_configured_credential_and_does_not_follow_redirect(loopback):
    backend,audio,requests,response,job=loopback
    backend.client.api_key='synthetic_alignment_credential'
    response.update(_http_status=307,_location='http://127.0.0.1:9/elsewhere')
    with pytest.raises(OmlxError) as error:backend.align(audio,'Hello','en')
    assert error.value.status==307 and error.value.execution_state=='unknown'
    assert len(requests)==1 and requests[0]['authorization']=='Bearer synthetic_alignment_credential'
    assert 'synthetic_alignment_credential' not in str(error.value)


@pytest.mark.parametrize('shape',['items','nested_words'])
def test_documented_complete_word_shapes_are_preserved_without_source_text_echo(loopback,shape):
    backend,audio,requests,response,job=loopback
    response.clear()
    if shape=='items':response['items']=[{'text':'Hello','start_time':.1,'end_time':.6}]
    else:response['segments']=[{'text':'Hello','words':[{'word':'Hello','start':.1,'end':.6}]}]
    result=backend.align(audio,'Hello','English')
    assert result.words[0].text=='Hello' and result.raw_response==response


def test_coarse_asr_response_cannot_pass_as_known_text_word_alignment_and_raw_is_retained(loopback):
    backend,audio,requests,response,job=loopback
    response.clear();response.update(text='Hello',segments=[{'start':0,'end':1,'text':'Hello'}])
    with pytest.raises(AlignmentEvidenceError) as error:backend.align(audio,'Hello','en')
    assert error.value.raw_response==response and 'Hello' not in str(error.value)
    assert len(requests)==1


@pytest.mark.parametrize('language',[None,'','xx','en\n'])
def test_invalid_or_unavailable_language_never_submits_audio(loopback,language):
    backend,audio,requests,response,job=loopback
    with pytest.raises(OmlxError) as error:backend.align(audio,'Hello',language)
    assert error.value.execution_state=='not_sent' and not requests


def test_incomplete_pcm_input_stops_before_submission(loopback):
    backend,audio,requests,response,job=loopback
    audio.write_bytes(audio.read_bytes()[:-20])
    with pytest.raises(OmlxError):backend.align(audio,'Hello','en')
    assert not requests
