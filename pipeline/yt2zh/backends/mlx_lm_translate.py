"""mlx-lm 翻译后端（默认 Qwen3-14B-4bit，关闭 thinking）。

策略（ARCHITECTURE §5）：先全文摘要+术语库（一次调用），再分批翻译
（terms dict 中携带前后 2 句上下文，要求句数对齐）；rewrite_shorter
供时长对齐阶段回调限字重写。

依赖：pip install mlx-lm（仅 macOS Apple Silicon）。import 在函数内部。
"""

from __future__ import annotations

import json
import re

from yt2zh.schemas import Segment

_MODEL_HINT = (
    "mlx-lm 未安装。请在真机 venv 中执行：\n"
    "  uv pip install mlx-lm\n"
    "模型会在首次运行时自动下载（默认 mlx-community/Qwen3-14B-4bit，约 9GB）。"
)

_BATCH_RE = re.compile(r"^\s*\d+\s*[.、:：]\s*", re.MULTILINE)


class MlxLmTranslate:
    def __init__(
        self,
        model: str = "mlx-community/Qwen3-14B-4bit",
        max_tokens: int = 4096,
        temperature: float = 0.3,
    ):
        self.model = model
        self.max_tokens = max_tokens
        self.temperature = temperature
        self._model_obj = None
        self._tokenizer = None

    # ------------------------------------------------------------------
    def _load(self):
        if self._model_obj is not None:
            return
        try:
            from mlx_lm import load  # noqa: PLC0415
        except ImportError as e:  # pragma: no cover - 沙箱无 mlx
            raise RuntimeError(_MODEL_HINT) from e
        self._model_obj, self._tokenizer = load(self.model)

    def _chat(self, system: str, user: str) -> str:
        try:
            from mlx_lm import generate  # noqa: PLC0415
            from mlx_lm.sample_utils import make_sampler  # noqa: PLC0415
        except ImportError as e:  # pragma: no cover
            raise RuntimeError(_MODEL_HINT) from e
        self._load()
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        prompt = self._tokenizer.apply_chat_template(
            messages, tokenize=False, add_generation_prompt=True
        )
        # Qwen3：关闭 thinking
        prompt += "<think>\n\n</think>\n"
        sampler = make_sampler(temp=self.temperature)
        return generate(
            self._model_obj,
            self._tokenizer,
            prompt=prompt,
            max_tokens=self.max_tokens,
            sampler=sampler,
            verbose=False,
        )

    # ------------------------------------------------------------------
    def summarize_terms(self, segments: list[Segment]) -> dict:
        full_text = "\n".join(s.text for s in segments)
        system = (
            "你是专业翻译助手。阅读英文全文后输出 JSON："
            '{"summary": "一句中文摘要", "terms": [{"en": "...", "zh": "..."}]}'
            "。terms 列出专业术语/专有名词的固定译法，最多 20 条。只输出 JSON。"
        )
        raw = self._chat(system, full_text[:12000])
        try:
            start = raw.index("{")
            end = raw.rindex("}") + 1
            data = json.loads(raw[start:end])
        except (ValueError, json.JSONDecodeError):
            data = {"summary": "", "terms": []}
        data.setdefault("summary", "")
        data.setdefault("terms", [])
        return data

    def translate(
        self, segments: list[Segment], terms: dict, max_chars: int
    ) -> list[Segment]:
        terms_lines = "\n".join(
            f"- {t.get('en')}: {t.get('zh')}" for t in terms.get("terms", [])
        )
        context = terms.get("context", {})
        prev_txt = " / ".join(context.get("prev", []))
        next_txt = " / ".join(context.get("next", []))
        numbered = "\n".join(f"{i}. {s.text}" for i, s in enumerate(segments, 1))
        system = (
            "你是专业视频字幕翻译。把编号英文句子逐句翻译为简体中文，"
            f"每句译文尽量不超过 {max_chars} 个汉字，口语化、适合配音。\n"
            f"固定术语译法：\n{terms_lines}\n"
            f"上文：{prev_txt or '（无）'}\n下文：{next_txt or '（无）'}\n"
            "严格按编号逐行输出译文，句数必须与输入一致，不要输出解释。"
        )
        raw = self._chat(system, numbered)
        lines = [ln.strip() for ln in _BATCH_RE.split(raw) if ln.strip()]
        if len(lines) != len(segments):
            # 句数未对齐，抛出由 stage 层做逐句降级重试
            raise ValueError(
                f"LLM 输出句数 {len(lines)} 与输入 {len(segments)} 不一致"
            )
        out: list[Segment] = []
        for seg, zh in zip(segments, lines):
            new = seg.model_copy(deep=True)
            new.text_zh = zh.strip()
            out.append(new)
        return out

    def rewrite_shorter(self, text_zh: str, max_chars: int) -> str:
        system = (
            "把下面的中文句子压缩改写，保留关键信息，"
            f"严格不超过 {max_chars} 个汉字，只输出改写后的句子。"
        )
        out = self._chat(system, text_zh).strip()
        if not out:
            return text_zh[:max_chars]
        return out
