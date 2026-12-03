"""Independent S4 boundary checks using only owned, synthetic PCM fixtures."""
from __future__ import annotations

from array import array
import base64
from copy import deepcopy
import hashlib
import io
import json
import math
from pathlib import Path
import sys
import wave

import pytest

from yt2zh import reference_audio, reference_processing as processing, reference_settings, review
from yt2zh.schemas import JobOptions


def recipe(*, normalize=False, trim=False):
    return {"version": 1, "normalize_peak": normalize, "trim_edges": trim}


def pcm(values):
    values = array("h", values)
    if sys.byteorder != "little":
        values.byteswap()
    return values.tobytes()


def samples(value):
    result = array("h")
    result.frombytes(value)
    if sys.byteorder != "little":
        result.byteswap()
    return list(result)


def wav_bytes(value, rate=16000, channels=1):
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setparams((channels, 2, rate, 0, "NONE", "not compressed"))
        stream.writeframes(value)
    return output.getvalue()


def snapshot(folder):
    result = {}
    for path in sorted(folder.rglob("*")):
        if path.is_file():
            info = path.stat()
            result[str(path.relative_to(folder))] = (
                path.read_bytes(), info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return result


@pytest.fixture
def case(tmp_path):
    folder = tmp_path / "jobs" / "synthetic-edge-case"
    folder.mkdir(parents=True)
    source = tmp_path / "external.wav"
    source.write_bytes(wav_bytes(pcm([0] * 3200 + [700, -700] * 3200 + [0] * 3200)))
    options = JobOptions(mock=True, output="wav", clone_voice=True,
                         voice_ref_path=str(source), voice_ref_text="The saved reference.")
    record = {"job_id": folder.name, "state": "done", "options": options.model_dump()}
    (folder / "job.json").write_text(json.dumps(record))
    return folder, record, source


def request(case, *, source=None, parameters=None, text="The saved reference."):
    folder, record, external = case
    source = source or external
    with wave.open(str(source), "rb") as audio:
        count = audio.getnframes()
    inspected = reference_audio.inspect_reference(str(source), start_frame=0, end_frame=count)
    return dict(expected_token=reference_settings.get_settings(folder, record)["token"],
                source=str(source), start_frame=0, end_frame=count, text=text,
                selection_token=inspected["selection"]["token"],
                recipe=parameters or recipe(normalize=True, trim=True))


def save(case, *, parameters=None):
    folder, record, _ = case
    arguments = request(case, parameters=parameters)
    candidate = processing.preview(folder, record, **arguments)
    options = processing.prepare_save(folder, record, preview_token=candidate["token"], **arguments)
    record["options"] = options.model_dump()
    (folder / "job.json").write_text(json.dumps(record))
    return options, candidate


@pytest.mark.parametrize("amplitude", [0, 1, 99])
@pytest.mark.parametrize("parameters", [recipe(), recipe(normalize=True), recipe(trim=True), recipe(normalize=True, trim=True)])
def test_silent_or_weak_original_is_never_rescued_by_processing(amplitude, parameters):
    with pytest.raises(review.ReviewError):
        processing.transform(pcm([amplitude, -amplitude] * 8000), 16000, 1, parameters)


def test_trim_threshold_does_not_promote_constant_subthreshold_energy():
    with pytest.raises(review.ReviewError):
        processing.transform(pcm([103, -103] * 8000), 16000, 1, recipe(trim=True))
    raw = pcm([104, -104] * 8000)
    output, detail = processing.transform(raw, 16000, 1, recipe(trim=True))
    assert output == raw
    assert detail["removed_start_frames"] == detail["removed_end_frames"] == 0


def test_antiphase_stereo_and_internal_pause_keep_exact_original_samples():
    mono = [0] * 3200 + [1200, -1200] * 1600 + [0] * 1600 + [1200, -1200] * 1600 + [0] * 4800
    raw = pcm(value for sample in mono for value in (sample, -sample))
    output, detail = processing.transform(raw, 16000, 2, recipe(trim=True))
    assert detail["removed_start_frames"] == 1600
    assert detail["removed_end_frames"] == 3200
    assert output == raw[1600 * 4:12800 * 4]
    decoded = samples(output)
    assert all(left == -right for left, right in zip(decoded[::2], decoded[1::2]))
    # The complete 100 ms pause inside the two active spans remains present.
    assert decoded[(6400 - 1600) * 2:(8000 - 1600) * 2] == [0] * 3200


@pytest.mark.parametrize("trailing_frames", [1, 37, 159, 160, 161])
def test_short_final_analysis_block_keeps_tail_without_one_block_cut(trailing_frames):
    raw = pcm([0] * 16000 + [20000] * trailing_frames)
    output, detail = processing.transform(raw, 16000, 1, recipe(trim=True))
    assert detail["removed_end_frames"] == 0
    assert samples(output)[-trailing_frames:] == [20000] * trailing_frames
    assert output == raw[detail["removed_start_frames"] * 2:]


def test_upward_gain_is_capped_at_twelve_db_and_is_common_to_stereo_channels():
    raw = pcm([200, -400, -200, 400] * 8000)
    output, detail = processing.transform(raw, 16000, 2, recipe(normalize=True))
    assert detail["gain_db"] == pytest.approx(12, abs=1e-12)
    expected = [796, -1592, -796, 1592]
    assert samples(output) == expected * 8000


def test_full_scale_negative_sample_attenuates_without_overflow_and_keeps_clipping_warning():
    raw = pcm([-32768, 32767] * 8000)
    output, detail = processing.transform(raw, 16000, 1, recipe(normalize=True))
    target = math.floor(32767 * 10 ** (-3 / 20))
    assert max(abs(value) for value in samples(output)) <= target
    assert detail["gain_db"] < 0
    assert detail["warnings"] == ["REFERENCE_ORIGINAL_CLIPPING_NOT_REPAIRED"]


def test_same_base_is_deterministic_and_caller_pcm_and_recipe_are_unchanged():
    raw = pcm([0] * 3200 + [700, -700] * 3200 + [0] * 3200)
    parameters = recipe(normalize=True, trim=True)
    original_parameters = deepcopy(parameters)
    first = processing.transform(raw, 16000, 1, parameters)
    assert all(processing.transform(raw, 16000, 1, parameters) == first for _ in range(5))
    assert parameters == original_parameters
    assert raw == pcm([0] * 3200 + [700, -700] * 3200 + [0] * 3200)


@pytest.mark.parametrize("value,rate,channels", [
    (b"", 16000, 1), (b"\0", 16000, 1), (b"\0\0", 16000, 2),
    (pcm([500] * 160), True, 1), (pcm([500] * 160), 16000, True),
    (pcm([500] * 160), 7999, 1), (pcm([500] * 160), 48001, 1),
    (bytearray(pcm([500] * 160)), 16000, 1), (pcm([500] * (8 * 16000 + 1)), 16000, 1),
])
def test_pcm_boundary_rejects_incomplete_or_coerced_dimensions(value, rate, channels):
    with pytest.raises(review.ReviewError):
        processing.transform(value, rate, channels, recipe(normalize=True))


def test_preview_is_deterministic_zero_task_write_and_saves_no_candidate_files(case):
    folder, record, source = case
    arguments = request(case)
    before = snapshot(folder)
    source_before = source.read_bytes()
    first = processing.preview(folder, record, **arguments)
    assert all(processing.preview(folder, record, **arguments) == first for _ in range(3))
    assert snapshot(folder) == before
    assert source.read_bytes() == source_before


def test_after_commit_original_is_independent_and_undo_survives_external_deletion(case):
    folder, record, external = case
    options, candidate = save(case)
    descriptor = processing.get_processing(folder, options)
    original = Path(descriptor["original"]["path"])
    assert original.read_bytes() == base64.b64decode(candidate["original"]["wav_base64"])
    external.unlink()
    before = snapshot(folder)
    restored = processing.prepare_undo(folder, record,
        expected_token=reference_settings.get_settings(folder, record)["token"])
    assert restored.voice_ref_processing is None
    assert restored.voice_ref_path == str(original)
    assert restored.voice_ref_text == "The saved reference."
    assert (restored.voice_ref_start_frame, restored.voice_ref_end_frame) == (0, candidate["original"]["frames"])
    assert snapshot(folder) == before  # The shared preparation is read only.


def test_reprocessing_requires_preserved_base_and_never_accumulates(case):
    folder, record, _ = case
    options, candidate = save(case)
    descriptor = processing.get_processing(folder, options)
    active_arguments = request(case, source=Path(descriptor["processed"]["path"]))
    with pytest.raises(review.ReviewError):
        processing.preview(folder, record, **active_arguments)
    original_arguments = request(case, source=Path(descriptor["original"]["path"]))
    again = processing.preview(folder, record, **original_arguments)
    assert again["processed"]["pcm_sha256"] == candidate["processed"]["pcm_sha256"]
    before = snapshot(folder)
    result = processing.prepare_save(folder, record, preview_token=again["token"], **original_arguments)
    assert result == options
    assert snapshot(folder) == before


def test_disabled_candidate_and_unprocessed_undo_are_zero_write_noops(case):
    folder, record, _ = case
    arguments = request(case, parameters=recipe())
    candidate = processing.preview(folder, record, **arguments)
    assert candidate["changes_audio"] is False
    before = snapshot(folder)
    old = JobOptions.model_validate(record["options"])
    assert processing.prepare_save(folder, record, preview_token=candidate["token"], **arguments) == old
    assert processing.prepare_undo(folder, record, expected_token=arguments["expected_token"]) == old
    assert snapshot(folder) == before


def test_source_change_between_inspection_and_pcm_read_is_rejected_without_writes(case, monkeypatch):
    folder, record, source = case
    arguments = request(case)
    before = snapshot(folder)
    inspect = reference_audio.inspect_reference
    def change_after_inspection(*args, **kwargs):
        result = inspect(*args, **kwargs)
        source.write_bytes(wav_bytes(pcm([1500, -1500] * 6400)))
        return result
    monkeypatch.setattr(reference_audio, "inspect_reference", change_after_inspection)
    with pytest.raises(review.ReviewError):
        processing.preview(folder, record, **arguments)
    assert snapshot(folder) == before


def test_source_change_during_dsp_is_rejected_before_candidate_is_exposed(case, monkeypatch):
    folder, record, source = case
    arguments = request(case)
    before = snapshot(folder)
    transform = processing.transform
    def change_during_transform(*args, **kwargs):
        result = transform(*args, **kwargs)
        source.write_bytes(wav_bytes(pcm([1500, -1500] * 6400)))
        return result
    monkeypatch.setattr(processing, "transform", change_during_transform)
    with pytest.raises(review.ReviewError):
        processing.preview(folder, record, **arguments)
    assert snapshot(folder) == before


@pytest.mark.parametrize("object_kind", ["original", "processed", "descriptor"])
def test_saved_objects_and_descriptor_reject_symlink_substitution(case, tmp_path, object_kind):
    folder, _, _ = case
    options, _ = save(case)
    descriptor = processing.get_processing(folder, options)
    target = (folder / processing.DIRECTORY / f"{options.voice_ref_processing}.json"
              if object_kind == "descriptor" else Path(descriptor[object_kind]["path"]))
    outside = tmp_path / f"outside-{object_kind}"
    outside.write_bytes(target.read_bytes())
    target.unlink()
    target.symlink_to(outside)
    before = outside.read_bytes()
    with pytest.raises(review.ReviewError):
        processing.get_processing(folder, options)
    assert outside.read_bytes() == before


@pytest.mark.parametrize("directory", [".reference-inputs", processing.DIRECTORY])
def test_publish_rejects_linked_parent_without_writing_outside(case, tmp_path, directory):
    folder, record, _ = case
    arguments = request(case)
    candidate = processing.preview(folder, record, **arguments)
    outside = tmp_path / "outside"
    outside.mkdir()
    (folder / directory).symlink_to(outside, target_is_directory=True)
    with pytest.raises(review.ReviewError):
        processing.prepare_save(folder, record, preview_token=candidate["token"], **arguments)
    assert list(outside.iterdir()) == []


def rewrite_descriptor(folder, options, value, *, active=None):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    pointer = hashlib.sha256(data).hexdigest()
    (folder / processing.DIRECTORY / f"{pointer}.json").write_bytes(data)
    fields = {**options.model_dump(), "voice_ref_processing": pointer}
    if active is not None:
        fields.update(voice_ref_path=str(folder / active["path"]), voice_ref_token=active["selection_token"],
                      voice_ref_end_frame=active["frames"])
    return JobOptions.model_validate(fields)


@pytest.mark.parametrize("dimension", ["sample_rate", "channels"])
def test_descriptor_cannot_change_audio_dimensions_even_with_self_consistent_hashes(case, dimension):
    folder, _, _ = case
    options, _ = save(case, parameters=recipe(normalize=True))
    value = json.loads((folder / processing.DIRECTORY / f"{options.voice_ref_processing}.json").read_text())
    active = value["processed"]
    with wave.open(str(folder / active["path"]), "rb") as audio:
        content = audio.readframes(audio.getnframes())
    changed_rate = 8000 if dimension == "sample_rate" else active["sample_rate"]
    changed_channels = 2 if dimension == "channels" else active["channels"]
    changed_frames = len(content) // (2 * changed_channels)
    changed_wav = wav_bytes(content, changed_rate, changed_channels)
    digest = hashlib.sha256(changed_wav).hexdigest()
    changed_path = folder / ".reference-inputs" / f"{digest}.wav"
    changed_path.write_bytes(changed_wav)
    check = reference_audio.inspect_reference(str(changed_path), start_frame=0, end_frame=changed_frames)
    active.update(path=f".reference-inputs/{digest}.wav", wav_sha256=digest,
                  sample_rate=changed_rate, channels=changed_channels, frames=changed_frames,
                  selection_token=check["selection"]["token"])
    forged = rewrite_descriptor(folder, options, value, active=active)
    with pytest.raises(review.ReviewError):
        processing.get_processing(folder, forged)


@pytest.mark.parametrize("change", ["extra", "missing_source_token", "invalid_source_token", "invalid_preview_token",
    "boolean_gain", "fractional_trim", "warnings_type", "unknown_warning", "wrong_pcm_hash"])
def test_rehashed_metadata_still_has_to_satisfy_the_descriptor_contract(case, change):
    folder, _, _ = case
    options, _ = save(case)
    value = json.loads((folder / processing.DIRECTORY / f"{options.voice_ref_processing}.json").read_text())
    if change == "extra": value["unrecognized"] = 1
    elif change == "missing_source_token": value.pop("source_selection_token")
    elif change == "invalid_source_token": value["source_selection_token"] = "invalid"
    elif change == "invalid_preview_token": value["preview_token"] = "invalid"
    elif change == "boolean_gain": value["gain_db"] = False
    elif change == "fractional_trim": value["removed_start_frames"] += .5
    elif change == "warnings_type": value["warnings"] = "REFERENCE_EDGE_TRIM_NOT_WORD_BOUNDARIES"
    elif change == "unknown_warning": value["warnings"].append("UNKNOWN")
    elif change == "wrong_pcm_hash": value["original"]["pcm_sha256"] = "0" * 64
    forged = rewrite_descriptor(folder, options, value)
    with pytest.raises(review.ReviewError):
        processing.get_processing(folder, forged)


def test_descriptor_bytes_cannot_be_rewritten_under_the_original_pointer(case):
    folder, _, _ = case
    options, _ = save(case)
    path = folder / processing.DIRECTORY / f"{options.voice_ref_processing}.json"
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(review.ReviewError):
        processing.get_processing(folder, options)
