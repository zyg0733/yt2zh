import pytest

from yt2zh.text_response import visible_completion


@pytest.mark.parametrize(("text", "template_open", "expected"), [
    ("请关窗。", False, "请关窗。"),
    ("<think>plan</think>请关窗。", False, "请关窗。"),
    ("plan</think>请关窗。", True, "请关窗。"),
    ("<think>plan</think>答案", True, "答案"),
    ("unfinished reasoning", True, ""),
    ("答案<think>unfinished", False, "答案"),
    ("<think:a_b-1>plan</think:a_b-1>前<think>plan</think>后", False, "前后"),
    ("<thinker>是标签", False, "<thinker>是标签"),
    ('{"term":"<think>"}', False, '{"term":"<think>"}'),
    ('<think>plan</think>\n{"term":"</think>"}', False, '{"term":"</think>"}'),
])
def test_only_visible_model_output_reaches_subtitles(text, template_open, expected):
    assert visible_completion(text, opened_by_template=template_open) == expected
