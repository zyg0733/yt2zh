"""Bounded PCM energy windows; energy valleys are not speech/word alignment.

The windows partition every input frame exactly once. Quiet regions are used
only to select a cut; no audible or quiet samples are discarded. The midpoint
of a valley supplies natural quiet padding without overlapping ASR inputs.
"""
from __future__ import annotations

from array import array
from dataclasses import dataclass
import math
from pathlib import Path
import stat
import sys
import wave

from yt2zh.errors import JobCanceledError

MIN_SECONDS = 4.0
TARGET_SECONDS = 8.0
MAX_SECONDS = 12.0
HOP_SECONDS = 0.02


def _cancel(is_canceled):
    if is_canceled is not None and is_canceled():
        raise JobCanceledError()


def pcm_stamp(path: Path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('PCM source must be a regular file')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass(frozen=True)
class PCMWindow:
    index: int
    start_frame: int
    end_frame: int
    sample_rate: int
    rms: float
    peak: int
    cut: str

    @property
    def start(self):
        return self.start_frame / self.sample_rate

    @property
    def end(self):
        return self.end_frame / self.sample_rate


@dataclass(frozen=True)
class PCMPlan:
    sample_rate: int
    total_frames: int
    stamp: tuple
    quiet_rms: float
    windows: tuple[PCMWindow, ...]


def plan_pcm_windows(path: Path, is_canceled=None) -> PCMPlan:
    """Scan complete mono PCM16 with bounded chunks, then plan <=12s windows."""
    before = pcm_stamp(path)
    energies = []
    with wave.open(str(path), 'rb') as source:
        rate, channels, width = source.getframerate(), source.getnchannels(), source.getsampwidth()
        total = source.getnframes()
        if rate <= 0 or channels != 1 or width != 2 or total <= 0 or source.getcomptype() != 'NONE':
            raise ValueError('Expected nonempty mono PCM16')
        hop = max(1, round(rate * HOP_SECONDS))
        seen = 0
        while raw := source.readframes(hop):
            _cancel(is_canceled)
            samples = array('h'); samples.frombytes(raw)
            if sys.byteorder != 'little': samples.byteswap()
            if not samples: break
            squares = sum(sample * sample for sample in samples)
            energies.append((seen, seen + len(samples), squares, max(map(abs, samples))))
            seen += len(samples)
        if seen != total:
            raise ValueError('Truncated PCM source')
    if pcm_stamp(path) != before:
        raise ValueError('PCM source changed during planning')
    rms_values = sorted(math.sqrt(row[2] / (row[1] - row[0])) for row in energies)
    # Conservative valley threshold, never a speech/no-speech classifier.
    quiet = max(64.0, min(256.0, 2 * rms_values[len(rms_values) // 10]))
    minimum, target, maximum = (round(rate * value) for value in (MIN_SECONDS, TARGET_SECONDS, MAX_SECONDS))
    boundaries = [0]
    cuts = []
    start = 0
    while total - start > maximum:
        _cancel(is_canceled)
        lower, upper = start + minimum, min(start + maximum, total - minimum)
        preferred = min(start + target, upper)
        # Complete analysis hops inside this one window only; do not rescan
        # the entire track for every cut on a long recording.
        eligible = energies[(lower + hop - 1) // hop:upper // hop]
        valleys, run = [], []
        for row in eligible:
            if math.sqrt(row[2] / (row[1] - row[0])) <= quiet:
                run.append(row)
            elif run:
                if run[-1][1] - run[0][0] >= round(rate * 0.12):
                    valleys.append((run[0][0] + run[-1][1]) // 2)
                run = []
        if run and run[-1][1] - run[0][0] >= round(rate * 0.12):
            valleys.append((run[0][0] + run[-1][1]) // 2)
        if valleys:
            cut = min(valleys, key=lambda point: (abs(point - preferred), point))
            reason = 'quiet_energy_valley_not_word_boundary'
        elif eligible:
            near = [row for row in eligible if abs((row[0] + row[1]) // 2 - preferred) <= rate]
            selected = min(near or eligible, key=lambda row: (row[2] / (row[1] - row[0]), abs((row[0] + row[1]) // 2 - preferred)))
            cut = (selected[0] + selected[1]) // 2
            reason = 'lowest_energy_bounded_cut_not_word_boundary'
        else:
            cut = preferred
            reason = 'bounded_frame_cut_not_word_boundary'
        cut = min(upper, max(lower, cut))
        boundaries.append(cut); cuts.append(reason); start = cut
    boundaries.append(total); cuts.append('complete_source_tail')
    windows = []
    cursor = 0
    for index, (first, last, reason) in enumerate(zip(boundaries, boundaries[1:], cuts), 1):
        squares, peak = 0, 0
        # Boundary midpoints can bisect an energy frame. An overlapping frame
        # conservatively contributes its whole energy/peak; PCM is not trimmed.
        while cursor < len(energies) and energies[cursor][1] <= first: cursor += 1
        position = cursor
        count = 0
        while position < len(energies) and energies[position][0] < last:
            row = energies[position]; squares += row[2]; count += row[1] - row[0]; peak = max(peak, row[3]); position += 1
        windows.append(PCMWindow(index, first, last, rate, math.sqrt(squares / count) if count else 0.0, peak, reason))
    return PCMPlan(rate, total, before, quiet, tuple(windows))


def write_pcm_window(source_path: Path, window: PCMWindow, destination: Path, is_canceled=None):
    """Write one complete local window. Caller owns the fresh destination."""
    _cancel(is_canceled)
    if (type(window.start_frame) is not int or type(window.end_frame) is not int
            or type(window.sample_rate) is not int or window.sample_rate <= 0
            or not 0 <= window.start_frame < window.end_frame):
        raise ValueError('Invalid PCM window frame range')
    before = pcm_stamp(source_path)
    if destination.exists() or destination.is_symlink():
        output = destination.lstat()
        if (not stat.S_ISREG(output.st_mode) or output.st_nlink != 1
                or (output.st_dev, output.st_ino) == before[:2]):
            raise ValueError('PCM destination is not a fresh regular file')
    with wave.open(str(source_path), 'rb') as source:
        if (source.getnchannels() != 1 or source.getsampwidth() != 2
                or source.getframerate() != window.sample_rate or source.getcomptype() != 'NONE'):
            raise ValueError('PCM format changed')
        if window.end_frame > source.getnframes():
            raise ValueError('PCM window exceeds source frame range')
        source.setpos(window.start_frame)
        # Validate the requested last frame before touching an existing output.
        # A corrupt WAV header must not turn an impossible slice into a partial
        # result or overwrite a file merely because its range looked plausible.
        source.setpos(window.end_frame - 1)
        if len(source.readframes(1)) != 2:
            raise ValueError('PCM window is truncated')
        source.setpos(window.start_frame)
        if pcm_stamp(source_path) != before:
            raise ValueError('PCM source changed before window extraction')
        with wave.open(str(destination), 'wb') as target:
            target.setparams((1, 2, window.sample_rate, 0, 'NONE', 'not compressed'))
            remaining = window.end_frame - window.start_frame
            while remaining:
                _cancel(is_canceled)
                raw = source.readframes(min(65536, remaining))
                if not raw or len(raw) % 2:
                    raise ValueError('PCM window is truncated')
                target.writeframesraw(raw)
                remaining -= len(raw) // 2
        if pcm_stamp(source_path) != before:
            raise ValueError('PCM source changed during window extraction')
