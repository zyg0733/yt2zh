import io
import json
from types import SimpleNamespace

import pytest

from yt2zh import text_worker


class Tokenizer:
    def __init__(self, tail):
        self.tail = tail

    def apply_chat_template(self, messages, *, tokenize, add_generation_prompt, enable_thinking):
        assert tokenize and add_generation_prompt and not enable_thinking
        return [7, 8, 9]

    def decode(self, values, *, skip_special_tokens):
        assert values == [7, 8, 9] and not skip_special_tokens
        return self.tail


def model_for(output="正文", tail="assistant\n", finish="stop"):
    model = text_worker.LocalTextModel.__new__(text_worker.LocalTextModel)
    model.model = object()
    model.prefix = text_worker.PromptPrefix()
    model.model_id = "index-translate-9b"
    model.context_length = 32
    model.head_width = 256
    model.attention_heads = 16
    model.tokenizer = Tokenizer(tail)
    model.make_sampler = lambda temp: temp
    model.stream = lambda *args, **kwargs: iter((
        SimpleNamespace(text=output, finish_reason=finish, prompt_tokens=3, generation_tokens=4),
    ))
    return model


def test_prefill_uses_prompt_length_without_reducing_the_context():
    assert text_worker.prefill_step_size(256, 16, 398) == 2048
    assert text_worker.prefill_step_size(256, 24, 65536) == 1024
    assert text_worker.prefill_step_size(256, 16, 262144) == 512
    assert text_worker.prefill_step_size(128, 16, 262144) == 2048

    model = model_for()
    original = model.stream
    def observe(*args, **kwargs):
        assert kwargs["prefill_step_size"] == 2048
        assert kwargs["prompt"] == [7, 8, 9]
        return original(*args, **kwargs)
    model.stream = observe
    model.complete(request_for())
    model.complete(request_for(cache_scope="same-client"))
    model.complete(request_for(cache_scope="same-client"))


def request_for(**extra):
    return {"id": "req-1", "model": "index-translate-9b", "messages": [
        {"role": "user", "content": "Please translate this."}], "max_tokens": 8, "temperature": 0, **extra}


def test_worker_preserves_finish_reason_usage_and_removes_template_reasoning():
    model = model_for("隐藏</think>答案", tail="assistant\n<think>\n", finish="length")
    response = model.complete(request_for())
    assert response["choices"] == [{"index": 0, "message": {"role": "assistant", "content": "答案"},
                                     "finish_reason": "length"}]
    assert response["usage"] == {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
    streamed = list(model.stream())
    model.stream = lambda *a, **kw: iter(streamed)
    streamed[0].peak_memory = 1.25
    assert model.complete(request_for())["usage"]["worker_peak_bytes"] == 1_250_000_000
    streamed[0].peak_memory = float("nan")
    assert "worker_peak_bytes" not in model.complete(request_for())["usage"]
    with pytest.raises(text_worker.TextWorkerError, match="可用正文"):
        model_for("隐藏", tail="<think>\n").complete(request_for())


@pytest.mark.parametrize("changed", [
    {"model": "other"}, {"max_tokens": True}, {"temperature": float("nan")},
    {"response_format": {"type": "json_schema"}}, {"messages": [{"role": "user", "content": []}]},
])
def test_worker_rejects_unbound_model_and_unsupported_request(changed):
    with pytest.raises(text_worker.TextWorkerError) as error:
        model_for().complete(request_for(**changed))
    assert error.value.code == "TEXT_REQUEST_INVALID"


def test_worker_context_budget_is_checked_before_generation():
    with pytest.raises(text_worker.TextWorkerError) as error:
        model_for().complete(request_for(max_tokens=30))
    assert error.value.code == "TEXT_CONTEXT_LIMIT"


def test_worker_error_frame_keeps_next_request_and_rejects_unterminated_input():
    good = json.dumps(request_for()).encode()
    src = io.BytesIO(b"not json\n" + good + b"\n" + good)
    dst = io.StringIO()
    assert text_worker.process_requests(model_for(), src, dst) == 2
    first, second, third = map(json.loads, dst.getvalue().splitlines())
    assert first["error"]["code"] == third["error"]["code"] == "TEXT_REQUEST_INVALID"
    assert second["ok"] and second["id"] == "req-1"


def test_worker_model_fault_is_terminal_and_does_not_leak_input():
    model = model_for()
    def crash(*args, **kwargs):
        raise RuntimeError("private request must stay in the worker")
    model.stream = crash
    dst = io.StringIO()
    assert text_worker.process_requests(
        model, io.BytesIO(json.dumps(request_for()).encode() + b"\n"), dst) == 1
    assert json.loads(dst.getvalue())["error"]["code"] == "TEXT_GENERATION_FAILED"
    assert "private" not in dst.getvalue()


def test_recurrent_prefix_is_private_bounded_and_uses_same_cold_and_warm_boundaries():
    from types import SimpleNamespace
    from yt2zh.text_worker import PromptPrefix, MAX_PREFIX_BYTES
    plan = PromptPrefix()
    def new_cache():
        return [SimpleNamespace(nbytes=512, history=[])]
    prompt = list(range(2100))
    assert plan.prepare("job1", prompt, 2048, new_cache) == (None, 0, False)
    cache, offset, capture = plan.prepare("job1", prompt, 2048, new_cache)
    assert offset == 0 and capture
    cache[0].history.extend(prompt[:2048])
    plan.capture(cache)
    cache[0].history.append(-1)
    warm, offset, capture = plan.prepare("job1", prompt[:-1]+[30000], 2048, new_cache)
    assert offset == 2048 and not capture and warm[0].history == prompt[:2048]
    warm[0].history.append(-2)
    assert plan.checkpoint[0].history == prompt[:2048]
    # Switched client, different native step, short prompt, and partial overlap
    # must all follow the original unsliced MLX prompt path on their first call.
    for scope, tokens, step in [("job2", prompt, 2048), ("job2", prompt, 512),
                                ("job2", prompt[:511], 512), ("job2", prompt, 2048),
                                ("job2", [123] + prompt[1:], 2048), (None, prompt, 2048)]:
        assert plan.prepare(scope, tokens, step, new_cache) == (None, 0, False)
    plan.capture([SimpleNamespace(nbytes=MAX_PREFIX_BYTES + 1)])
    assert plan.checkpoint is None
