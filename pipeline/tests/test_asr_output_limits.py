"""oMLX output caps are positive wire limits, not completeness certification."""
import math

import pytest

from test_omlx_backends import fake_omlx, _parse_multipart
from yt2zh import wavutil
from yt2zh.backends.cloud_client import OpenAIClient, OpenAICompatibleClient, SiliconFlowClient
from yt2zh.backends.factory import build_backends
from yt2zh.backends.omlx_asr import OmlxASR
from yt2zh.backends.omlx_client import OmlxClient, OmlxError
from yt2zh.schemas import JobOptions


def capture(server):
    posts = []
    def receive(handler, body):
        fields, files = _parse_multipart(body, handler.headers['Content-Type'])
        posts.append((fields, files))
        handler._json({'text': 'A complete synthetic test phrase.', 'duration': 3.0})
    server.override = receive
    return posts


@pytest.mark.parametrize('seconds,configured,expected', [
    (0.001, None, 128), (2, None, 128), (8, None, 224), (12, None, 320),
    (12.001, None, None), (13, None, None),
    (8, 64, 64), (8, 1, 1), (8, 4096, 224), (13, 512, 512),
])
def test_pcm_duration_and_explicit_config_choose_actual_multipart_limit(
        tmp_path, fake_omlx, seconds, configured, expected):
    url, server = fake_omlx
    posts = capture(server)
    audio = tmp_path/'source.wav'
    wavutil.write_wav(audio, wavutil.sine(seconds, sr=1000), 1000)
    client = OmlxClient(url, api_key='', timeout=2, audio_timeout=2)
    backend = OmlxASR(client=client, max_tokens=configured, language='en', prompt='Synthetic vocabulary')
    segments = backend.transcribe(audio)
    assert len(posts) == len(server.requests) == 1
    fields, files = posts[0]
    assert fields.get('max_tokens') == ([str(expected)] if expected is not None else None)
    assert fields['language'] == ['en'] and fields['prompt'] == ['Synthetic vocabulary']
    assert files['file'][1] == audio.read_bytes()
    assert segments[0].words == [] and 'ASR_TIMING_ESTIMATED' in segments[0].quality_flags


@pytest.mark.parametrize('configured,expected', [(None, None), (4096, 4096), (64, 64)])
def test_opaque_compressed_input_does_not_invent_a_local_pcm_budget(tmp_path, fake_omlx, configured, expected):
    url, server = fake_omlx
    posts = capture(server)
    # Opaque synthetic protocol fixture, not a claim of valid compressed media
    # or a real model decode. The local PCM inspector cannot infer its length.
    audio = tmp_path/'opaque.m4a'
    audio.write_bytes(b'Synthetic opaque compressed-upload protocol fixture.')
    backend = OmlxASR(client=OmlxClient(url, api_key='', timeout=2), max_tokens=configured)
    backend.transcribe(audio)
    assert len(posts) == 1
    assert posts[0][0].get('max_tokens') == ([str(expected)] if expected is not None else None)
    assert posts[0][1]['file'][1] == audio.read_bytes()


def test_reference_uses_its_own_dynamic_cap_without_source_language_or_prompt(tmp_path, fake_omlx):
    url, server = fake_omlx
    posts = capture(server)
    audio = tmp_path/'reference.wav'
    wavutil.write_wav(audio, wavutil.sine(7.25, sr=1000), 1000)
    backend = OmlxASR(client=OmlxClient(url, api_key='', timeout=2), max_tokens=4096,
                      language='en', prompt='Main source terminology')
    backend.transcribe_reference(audio)
    fields = posts[0][0]
    assert fields['max_tokens'] == [str(max(128, math.ceil(7.25*24)+32))]
    assert 'language' not in fields and 'prompt' not in fields
    assert backend.language == 'en' and backend.prompt == 'Main source terminology'


@pytest.mark.parametrize('invalid', [0, -1, True, False, 1.5, '128', 65537])
def test_invalid_output_limits_fail_before_any_http_request(tmp_path, fake_omlx, invalid):
    url, server = fake_omlx
    posts = capture(server)
    client = OmlxClient(url, api_key='', timeout=2)
    with pytest.raises(ValueError, match='ASR输出上限'):
        OmlxASR(client=client, max_tokens=invalid)
    with pytest.raises(OmlxError, match='转写输出上限'):
        client.audio_transcriptions(tmp_path/'missing.wav', 'synthetic-asr', max_tokens=invalid)
    assert not posts and not server.requests


def test_existing_direct_client_signature_omits_limit_when_not_supplied(tmp_path, fake_omlx):
    url, server = fake_omlx
    posts = capture(server)
    audio = tmp_path/'source.wav'
    wavutil.write_wav(audio, wavutil.sine(2, sr=1000), 1000)
    client = OmlxClient(url, api_key='', timeout=2)
    client.audio_transcriptions(audio, 'synthetic-asr', 'verbose_json', (), False, 'en', 'Term')
    assert len(posts) == 1 and 'max_tokens' not in posts[0][0]
    assert posts[0][0]['language'] == ['en'] and posts[0][0]['prompt'] == ['Term']


def test_factory_role_output_cap_reaches_wire_and_preserves_tts_temperature(tmp_path, fake_omlx):
    url, server = fake_omlx
    posts = capture(server)
    options = JobOptions(mock=False)
    next(profile for profile in options.services.providers if profile.id == 'audio').base_url = url
    options.services.roles['asr'].max_tokens = 180
    backends = build_backends(options)
    audio = tmp_path/'source.wav'
    wavutil.write_wav(audio, wavutil.sine(8, sr=1000), 1000)
    backends.asr.transcribe(audio)
    assert backends.asr.max_tokens == 180 and posts[0][0]['max_tokens'] == ['180']
    assert backends.tts.temperature == options.services.roles['tts'].temperature


@pytest.mark.parametrize('client_type', [OpenAIClient, OpenAICompatibleClient, SiliconFlowClient])
def test_omlx_extension_is_not_sent_to_cloud_dialects(tmp_path, client_type):
    audio = tmp_path/'source.wav'
    wavutil.write_wav(audio, wavutil.sine(3, sr=1000), 1000)
    client = client_type(base_url='http://localhost:9876/v1', api_key='')
    posts = []
    def post(path, fields, files, **kwargs):
        posts.append((path, dict(fields), files))
        return {'text': 'Synthetic transcript.', 'duration': 3}
    client._post_multipart = post
    OmlxASR(client=client, max_tokens=4096).transcribe(audio)
    assert len(posts) == 1 and 'max_tokens' not in posts[0][1]
