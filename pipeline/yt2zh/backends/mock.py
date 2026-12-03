"""Mock 后端：确定性输出（同输入同输出）、即时完成。

用途：pytest / CI / Swift UI 联调 / 无模型环境验证。
启用方式：JobOptions.mock=true 或环境变量 YT2ZH_MOCK=1。
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Optional

from yt2zh.schemas import Segment, Word
from yt2zh import wavutil

_SENTENCES = [
    "Welcome to this talk about intelligent agents.",
    "Today we explore how neural networks learn from data.",
    "The key idea is gradient descent over a loss landscape.",
    "Transformers changed everything with attention mechanisms.",
    "Scaling laws tell us performance improves predictably.",
    "But evaluation remains a hard open problem.",
    "Let us look at a concrete example from production.",
    "In conclusion, local inference is now practical.",
]

_ZH_POOL = "这是对应的中文翻译内容用于验证字幕与配音对齐流程"


def _zh_for(text: str, seg_id: int, max_chars: int) -> str:
    """从英文文本确定性生成伪中文译文，长度有界且不超过 max_chars。"""
    body_len = max(4, min(12, len(text) // 4))
    off = (seg_id * 3) % len(_ZH_POOL)
    pool = _ZH_POOL * 3
    body = pool[off : off + body_len]
    zh = f"译文{seg_id}：{body}"
    if len(zh) > max_chars:
        zh = zh[:max_chars]
    return zh


class MockASRBackend:
    """根据音频时长确定性生成英文 segments（含词级时间戳）。"""

    def transcribe_reference(self, audio: Path) -> list[Segment]:
        """Explicit simulated reference contract; no language/prompt or real ASR."""
        return self.transcribe(audio)

    def transcribe(self, audio: Path) -> list[Segment]:
        duration = wavutil.wav_duration(audio)
        n = max(2, min(len(_SENTENCES), int(round(duration / 3.0))))
        sentences = _SENTENCES[:n]
        total_chars = sum(len(s) for s in sentences)
        speech_total = duration * 0.75
        gap_total = duration - speech_total
        gap = gap_total / (n + 1)

        segments: list[Segment] = []
        t = gap
        for i, sentence in enumerate(sentences, start=1):
            seg_dur = speech_total * (len(sentence) / total_chars)
            words: list[Word] = []
            tokens = sentence.split()
            word_dur = seg_dur / len(tokens)
            wt = t
            for tok in tokens:
                words.append(Word(start=round(wt, 3), end=round(wt + word_dur, 3), text=tok))
                wt += word_dur
            segments.append(
                Segment(
                    id=i,
                    start=round(t, 3),
                    end=round(t + seg_dur, 3),
                    text=sentence,
                    words=words,
                )
            )
            t += seg_dur + gap
        return segments


class MockTranslateBackend:
    """伪中文翻译：术语库 + 句数对齐 + rewrite_shorter 截断。"""

    def summarize_terms(self, segments: list[Segment]) -> dict:
        return {
            "summary": f"Mock summary of {len(segments)} segments.",
            "terms": [
                {"en": "neural network", "zh": "神经网络"},
                {"en": "gradient descent", "zh": "梯度下降"},
            ],
        }

    def summarize_context_chunk(self, source: str) -> dict:
        return {"summary": f"测试片段包含 {len(source)} 个字符。", "terms": []}

    def merge_context_summaries(self, summaries: list[str]) -> dict:
        return {"summary": f"测试合并了 {len(summaries)} 段摘要。", "terms": []}

    def translate(
        self, segments: list[Segment], terms: dict, max_chars: int
    ) -> list[Segment]:
        out: list[Segment] = []
        for seg in segments:
            new = seg.model_copy(deep=True)
            new.text_zh = _zh_for(seg.text, seg.id, max_chars)
            out.append(new)
        return out

    supports_duration_rewrite = True

    def suggest_duration(self, *, source_text, text_zh, available_seconds, target_units, fixed_terms, context):
        # Preserve complete sentences in test mode, including isolated names.
        return text_zh.removeprefix("也就是说，") or text_zh

    def rewrite_for_duration(self, source_text: str, text_zh: str, target_syllables: int, terms: dict) -> str:
        return self.rewrite_shorter(text_zh, max(1, target_syllables))

    def rewrite_shorter(self, text_zh: str, max_chars: int) -> str:
        if len(text_zh) <= max_chars:
            return text_zh
        return text_zh[: max(1, max_chars)]


class MockTTSBackend:
    """用 stdlib wave 生成正弦音 wav；时长由文本长度确定性决定。"""

    def __init__(self, seconds_per_char: float = 0.16, base_seconds: float = 0.3):
        self.seconds_per_char = seconds_per_char
        self.base_seconds = base_seconds

    def synthesize(
        self,
        text: str,
        out_path: Path,
        ref_audio: Optional[Path],
        ref_text: Optional[str],
    ) -> float:
        duration = self.base_seconds + self.seconds_per_char * len(text)
        duration = max(0.5, round(duration, 3))
        # 频率由文本确定性决定，便于听感区分不同句子
        freq = 180.0 + float(sum(ord(c) for c in text) % 240)
        samples = wavutil.sine(duration, freq=freq, amp=0.35)
        wavutil.write_wav(out_path, samples)
        return wavutil.clip_seconds(samples, wavutil.DEFAULT_SR)


class MockSeparatorBackend:
    """人声轨直接复制源文件；背景轨生成同长低幅正弦。"""

    def separate(self, audio: Path, out_dir: Path) -> tuple[Path, Path]:
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        vocals = out_dir / "02_vocals.wav"
        accompaniment = out_dir / "02_accompaniment.wav"
        shutil.copyfile(audio, vocals)
        duration = wavutil.wav_duration(audio)
        wavutil.write_wav(accompaniment, wavutil.sine(duration, freq=110.0, amp=0.05))
        return vocals, accompaniment


def mock_backends() -> "Backends":
    from yt2zh.backends.base import Backends

    return Backends(
        asr=MockASRBackend(),
        translator=MockTranslateBackend(),
        tts=MockTTSBackend(),
        separator=MockSeparatorBackend(),
        rewriter=MockTranslateBackend(),
    )
