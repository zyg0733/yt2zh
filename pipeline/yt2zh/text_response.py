"""Decode the visible answer from the embedded Index models' Qwen chat templates.

Adapted from MLX-Serve v26.11.4, src/host/chat/reasoning/{think_tags,split}.zig.
Copyright (c) 2026 David Dalcu. See runtime/licenses/MLX-Serve-LICENSE.txt.
"""

# MIT License
#
# Copyright (c) 2026 David Dalcu
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

import json
import re


_THINK_TAG = re.compile(r"<(/?)think(?::[A-Za-z0-9_-]+)?>")


def _structured_answer(text: str) -> bool:
    if not text.startswith(("{", "[")):
        return False
    try:
        json.loads(text)
    except (ValueError, RecursionError):
        return False
    return True


def visible_completion(generated: str, *, opened_by_template: bool = False) -> str:
    """Remove model control blocks before the result reaches subtitles or TTS."""
    answer = generated.strip()
    if not opened_by_template and _structured_answer(answer):
        return answer

    first_tag = _THINK_TAG.match(answer)
    starts_with_open = first_tag is not None and not first_tag[1]
    depth = int(opened_by_template and not starts_with_open)
    seen_boundary = False
    visible = []
    start = 0
    for tag in _THINK_TAG.finditer(answer):
        if depth == 0:
            visible.append(answer[start:tag.start()])
        if tag[1]:
            if depth:
                depth -= 1
            elif not seen_boundary:
                # Some templates place the opening tag in the prompt.
                visible.clear()
        else:
            depth += 1
        start = tag.end()
        seen_boundary = True
        if tag[1] and depth == 0:
            # A glossary may quote markup literally after the reasoning preamble.
            tail = answer[start:]
            if _structured_answer(tail.lstrip()):
                visible.append(tail)
                return "".join(visible).strip()
    if depth == 0:
        visible.append(answer[start:])
    return "".join(visible).strip()
