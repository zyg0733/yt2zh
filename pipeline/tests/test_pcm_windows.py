from array import array
import wave

import pytest

from yt2zh import wavutil
from yt2zh.errors import JobCanceledError
from yt2zh.pcm_windows import MAX_SECONDS, MIN_SECONDS, PCMWindow, plan_pcm_windows, write_pcm_window


def test_pcm_partition_cuts_quiet_valleys_and_preserves_every_actual_frame(tmp_path):
    rate = 1000
    samples = wavutil.sine(26.345, sr=rate)
    for first, last in ((7000, 9000), (15000, 17000)):
        samples[first:last] = array('h', [0]) * (last - first)
    source = tmp_path / 'source.wav'; wavutil.write_wav(source, samples, rate)
    plan = plan_pcm_windows(source)
    assert plan.total_frames == len(samples)
    assert [window.index for window in plan.windows] == list(range(1, len(plan.windows) + 1))
    assert 7 <= plan.windows[0].end <= 9
    assert plan.windows[0].cut == 'quiet_energy_valley_not_word_boundary'
    complete = bytearray()
    for index, window in enumerate(plan.windows):
        if index: assert window.start_frame == plan.windows[index - 1].end_frame
        assert window.end - window.start <= MAX_SECONDS
        output = tmp_path / f'{index}.wav'; write_pcm_window(source, window, output)
        with wave.open(str(output), 'rb') as handle:
            assert handle.getnframes() == window.end_frame - window.start_frame
            complete.extend(handle.readframes(handle.getnframes()))
    assert plan.windows[0].start_frame == 0 and plan.windows[-1].end_frame == len(samples)
    assert bytes(complete) == samples.tobytes()


@pytest.mark.parametrize('seconds', [2.345, 12.001, 13, 24.001, 25.5, 60.125])
def test_pcm_partition_bounds_and_no_short_artificial_tail(tmp_path, seconds):
    source = tmp_path / 'source.wav'; wavutil.write_wav(source, wavutil.sine(seconds, sr=1000), 1000)
    plan = plan_pcm_windows(source)
    assert sum(window.end_frame - window.start_frame for window in plan.windows) == plan.total_frames
    assert all(0 < window.end - window.start <= MAX_SECONDS for window in plan.windows)
    assert len(plan.windows) == 1 or all(window.end - window.start >= MIN_SECONDS for window in plan.windows)


def test_pcm_silence_is_kept_as_real_frame_partition_not_fake_speech(tmp_path):
    source = tmp_path / 'source.wav'; wavutil.write_wav(source, wavutil.silence(20, 1000), 1000)
    plan = plan_pcm_windows(source)
    assert all(window.peak == window.rms == 0 for window in plan.windows)
    assert sum(window.end_frame - window.start_frame for window in plan.windows) == 20000


def test_pcm_scan_cancel_and_truncated_input_are_not_accepted(tmp_path):
    source = tmp_path / 'source.wav'; wavutil.write_wav(source, wavutil.sine(20, sr=1000), 1000)
    with pytest.raises(JobCanceledError): plan_pcm_windows(source, lambda: True)
    source.write_bytes(source.read_bytes()[:-10])
    with pytest.raises(ValueError, match='Truncated'): plan_pcm_windows(source)


def test_pcm_planner_refuses_linked_source(tmp_path):
    source = tmp_path / 'source.wav'; wavutil.write_wav(source, wavutil.sine(2, sr=1000), 1000)
    link = tmp_path / 'link.wav'; link.symlink_to(source)
    with pytest.raises(ValueError): plan_pcm_windows(link)


@pytest.mark.parametrize('first,last,rate', [(-1, 100, 1000), (10, 10, 1000),
    (100, 10, 1000), (0, 2001, 1000), (0.0, 100, 1000), (False, 100, 1000),
    (0, 100, 0), (0, 100, 800)])
@pytest.mark.parametrize('existing', [False, True])
def test_invalid_slice_never_creates_or_overwrites_output(tmp_path, first, last, rate, existing):
    source = tmp_path / 'source.wav'; wavutil.write_wav(source, wavutil.sine(2, sr=1000), 1000)
    target = tmp_path / 'target.wav'
    if existing: target.write_bytes(b'preserve this existing file')
    with pytest.raises(ValueError):
        write_pcm_window(source, PCMWindow(1, first, last, rate, 1, 1, 'test'), target)
    assert target.read_bytes() == b'preserve this existing file' if existing else not target.exists()


def test_truncated_slice_header_does_not_overwrite_destination(tmp_path):
    source = tmp_path / 'source.wav'; wavutil.write_wav(source, wavutil.sine(2, sr=1000), 1000)
    source.write_bytes(source.read_bytes()[:-2])
    target = tmp_path / 'target.wav'; target.write_bytes(b'keep')
    with pytest.raises(ValueError, match='truncated'):
        write_pcm_window(source, PCMWindow(1, 100, 2000, 1000, 1, 1, 'test'), target)
    assert target.read_bytes() == b'keep'


def test_source_cannot_be_used_as_its_own_destination(tmp_path):
    source = tmp_path / 'source.wav'; wavutil.write_wav(source, wavutil.sine(2, sr=1000), 1000)
    before = source.read_bytes()
    with pytest.raises(ValueError, match='destination'):
        write_pcm_window(source, PCMWindow(1, 0, 1000, 1000, 1, 1, 'test'), source)
    assert source.read_bytes() == before


def test_cancel_before_extraction_leaves_output_untouched(tmp_path):
    source = tmp_path / 'source.wav'; wavutil.write_wav(source, wavutil.sine(2, sr=1000), 1000)
    target = tmp_path / 'target.wav'; target.write_bytes(b'keep')
    with pytest.raises(JobCanceledError):
        write_pcm_window(source, PCMWindow(1, 0, 1000, 1000, 1, 1, 'test'), target, lambda: True)
    assert target.read_bytes() == b'keep'


@pytest.mark.parametrize('rate', [8000, 16000, 44100, 48000])
def test_multi_chunk_extraction_uses_exact_frames_at_each_rate(tmp_path, rate):
    samples = wavutil.sine(13.123, sr=rate)
    source = tmp_path / 'source.wav'; wavutil.write_wav(source, samples, rate)
    target = tmp_path / 'target.wav'
    first, last = 137, len(samples)-11
    write_pcm_window(source, PCMWindow(1, first, last, rate, 1, 1, 'test'), target)
    with wave.open(str(target), 'rb') as stream:
        assert stream.getframerate() == rate and stream.getnframes() == last-first
        assert stream.readframes(last-first) == samples[first:last].tobytes()
