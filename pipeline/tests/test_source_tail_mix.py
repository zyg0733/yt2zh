"""A retained original tail must not receive its own background a second time."""
import math
import shutil

import pytest

from yt2zh import wavutil
from yt2zh.stages.mux import run_ffmpeg_mix


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="Actual local FFmpeg required")
def test_real_mix_preserves_reviewed_tail_exactly_and_mixes_only_narration_prefix(tmp_path):
    source, background, output = (tmp_path/name for name in ("dubbed.wav", "background.wav", "mixed.wav"))
    original = wavutil.sine(2, freq=440)
    wavutil.write_wav(source, original)
    wavutil.write_wav(background, wavutil.sine(2, freq=880))
    run_ffmpeg_mix(source, background, output, accompaniment_end=1)
    rate, actual = wavutil.read_wav(output)
    assert rate == wavutil.DEFAULT_SR and len(actual) == len(original)
    assert actual[:rate] != original[:rate]
    assert actual[rate:] == original[rate:]


@pytest.mark.parametrize("end", [-1, math.inf, math.nan, True])
def test_bad_background_boundary_is_rejected_before_any_output(tmp_path, end):
    with pytest.raises(ValueError):
        run_ffmpeg_mix(tmp_path/"missing.wav", tmp_path/"missing-bg.wav", tmp_path/"out.wav",
                       accompaniment_end=end)
    assert not (tmp_path/"out.wav").exists()
