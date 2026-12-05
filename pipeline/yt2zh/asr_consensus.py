"""Recheck disagreements between two actual ASR readings of the same English speech."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from pathlib import Path
import re
import tempfile

from yt2zh import quality
from yt2zh.errors import StageError
from yt2zh.schemas import ASRReading
from yt2zh.pcm_windows import pcm_stamp, write_pcm_window

_WORD = re.compile(r"[^\W_]+(?:['’][^\W_]+)*", re.UNICODE)
MAX_RECHECK_WINDOWS = 16
CONTEXT_SECONDS = 5


def _tokens(text):
    return [m[0].casefold().replace("’", "'") for m in _WORD.finditer(text)]


@dataclass(frozen=True)
class Proposal:
    piece: int
    start: int
    end: int
    before: str
    after: str
    left: tuple
    right: tuple
    corroborated_list: bool


def proposals(coarse, entries):
    long_text = " ".join(segment.text for segment in coarse)
    long_matches = list(_WORD.finditer(long_text))
    whole = _tokens(long_text)
    local, locations = [], []
    for entry_index, entry in enumerate(entries):
        for piece_index, part in enumerate(entry["pieces"]):
            for m in _WORD.finditer(part.text):
                local.append(m[0].casefold().replace("’", "'"))
                locations.append((entry_index, piece_index, m.start(), m.end()))
    if not local or max(len(local), len(whole)) > 12000:
        return {}
    frequency = Counter(local)
    # Previously spoken coordinated phrases help disambiguate a conjunction
    # fused with the next word. Require the two component collocations and
    # their coordination in both full-context and independent window readings.
    def occurs(tokens, phrase):
        return any(tokens[i:i+len(phrase)] == phrase for i in range(len(tokens)-len(phrase)+1))

    edits = defaultdict(list)
    alignments = SequenceMatcher(None, local, whole, autojunk=False).get_opcodes()
    for n, (op, a, b, c, d) in enumerate(alignments):
        if op != "replace" or not 1 <= max(b-a, d-c) <= 2 or min(b-a, d-c) < 1:
            continue
        if n == 0 or n+1 >= len(alignments):
            continue
        # Two consecutive unchanged words on BOTH sides make placement
        # independently identifiable again in the new, longer audio input.
        previous, following = alignments[n-1], alignments[n+1]
        if not (previous[0] == following[0] == "equal" and
                previous[2]-previous[1] >= 2 and following[2]-following[1] >= 2):
            continue
        e, piece, start, _ = locations[a]
        if (locations[a-2][:2] != (e, piece) or locations[b+1][:2] != (e, piece)
                or entries[e].get("recovery") or entries[e]["pieces"][piece].words):
            continue
        end = locations[b-1][3]
        left = "".join(local[a:b]); right = "".join(whole[c:d])
        conjunction = (b-a == 1 and d-c == 2 and whole[c] == "and" and
                       left in {"in"+whole[c+1], "an"+whole[c+1], "en"+whole[c+1]})
        if not (re.fullmatch("[a-z]{4,32}", left) and re.fullmatch("[a-z]{4,32}", right)
                and left != right and (left[0] == right[0] or conjunction)
                and max(SequenceMatcher(None, left, right).ratio(), SequenceMatcher(None, right, left).ratio()) >= .38):
            continue
        # Require a content word from the longer reading to recur in another
        # local reading. This avoids chasing arbitrary spellings of new names.
        if not any(len(w) >= 4 and frequency[w] > local[a:b].count(w) for w in whole[c:d]):
            continue
        after = long_text[long_matches[c].start():long_matches[d-1].end()]
        before = entries[e]["pieces"][piece].text[start:end]
        if not all(re.fullmatch(r"[A-Za-z]+(?: [A-Za-z]+)?", value) for value in (before, after)):
            continue
        supported = False
        if conjunction:
            first, second, noun = local[a-1], whole[c+1], local[b]
            phrases = [[first, "and", second], [first, noun], [second, noun]]
            # Exclude the disputed window. Both readings must independently
            # attest the pattern in earlier speech, with no earlier contrast.
            histories = [local[:a-2], whole[:c-2]]
            supported = (all(occurs(history, phrase) for history in histories for phrase in phrases)
                         and not any(occurs(history, [left, noun]) for history in histories))
        edits[e].append(Proposal(piece, start, end, before, after, tuple(local[a-2:a]), tuple(local[b:b+2]), supported))
    return edits


def _appears_once(tokens, phrase):
    return sum(tokens[i:i+len(phrase)] == phrase for i in range(len(tokens)-len(phrase)+1)) == 1


def apply_reading(entry, candidates, reading):
    words = _tokens(" ".join(row.text for row in reading))
    decisions = []
    # Reverse character order preserves source offsets within each piece.
    for edit in reversed(candidates):
        old = [*edit.left, *_tokens(edit.before), *edit.right]
        new = [*edit.left, *_tokens(edit.after), *edit.right]
        accepted = _appears_once(words, new) and not any(words[i:i+len(old)] == old for i in range(len(words)-len(old)+1))
        original = entry["pieces"][edit.piece]
        piece = original.model_copy(deep=True)
        adopted = accepted or edit.corroborated_list
        if adopted:
            piece.text = piece.text[:edit.start]+edit.after+piece.text[edit.end:]
        if not accepted:
            decision = "adopted_recurring_coordination" if adopted else "kept_window_reading"
            chosen, alternative = (edit.after, edit.before) if adopted else (edit.before, edit.after)
            quality.flag(piece, "ASR_CONTEXT_DISAGREEMENT")
            pair = ASRReading(selected=chosen, alternate=alternative)
            if pair not in piece.asr_readings and len(piece.asr_readings) < 8:
                piece.asr_readings.append(pair)
        else:
            decision = "confirmed_by_context_audio"
        entry["pieces"][edit.piece] = piece
        decisions.append({"window_reading": edit.before, "full_reading": edit.after, "decision": decision})
    return list(reversed(decisions))


def recheck(ctx, source: Path, plan, directory, binding, coarse, entries, recognize):
    if getattr(getattr(ctx.backends.asr, "client", None), "provider", None) != "native_mlx_audio":
        return []
    decisions = []
    for entry_index, (index, candidates) in enumerate(proposals(coarse, entries).items()):
        if entry_index >= MAX_RECHECK_WINDOWS:
            break
        window = entries[index]["window"]
        left = max(0, window.start_frame-CONTEXT_SECONDS*plan.sample_rate)
        right = min(plan.total_frames, window.end_frame+CONTEXT_SECONDS*plan.sample_rate)
        if (left, right) == (window.start_frame, window.end_frame):
            continue
        if pcm_stamp(source) != plan.stamp:
            raise StageError("ASR_FAILED", "原声音轨在近音复核前发生变化", "transcribe")
        expanded = replace(window, start_frame=left, end_frame=right)
        name = f"context_{window.index:04d}_{left}_{right}"
        with tempfile.TemporaryDirectory(prefix=".asr-context-", dir=directory) as temp:
            clip = Path(temp)/"source.wav"
            write_pcm_window(source, expanded, clip, ctx.is_canceled)
            read, hit = recognize(ctx, clip, directory/(name+".json"),
                                  {**binding, "context_frames": [left, right]}, name, (right-left)/plan.sample_rate)
        decisions.append({"window_index": window.index, "read_start_frame": left, "read_end_frame": right,
                          "cache_hit": hit, "comparisons": apply_reading(entries[index], candidates, read)})
    return decisions
