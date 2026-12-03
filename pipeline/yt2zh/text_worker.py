"""One offline MLX-LM model per process, with line-delimited JSON on stdio."""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import json
import math
import os
from pathlib import Path
import sys
import threading
import time

PROTOCOL = "yt2zh_text_v1"
MAX_LINE_BYTES = 2 * 1024 * 1024
MAX_OUTPUT_TOKENS = 65_536


def prefill_step_size(head_width: int, heads: int, prompt_tokens: int) -> int:
    """Size the MLX prompt pass for the dense Index models using BF16 attention.

    Ported from MLX-Serve v26.11.4 boundedPrefillChunk (composed attention).
    Copyright (c) 2026 David Dalcu; the full MIT notice is in text_response.py.
    """
    default = 2048  # mlx_lm.generate_step default for short prompts
    if head_width <= 128 or not prompt_tokens:
        return default
    bytes_per_row = heads * prompt_tokens * 2
    max_rows = (4 * 1024**3) // bytes_per_row
    return min(default, max(512, (max_rows // 512) * 512))


class TextWorkerError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def validate_request(request, model_id):
    if (not isinstance(request, dict)
            or set(request) - {"id", "model", "messages", "temperature", "max_tokens"}
            or request.get("model") != model_id):
        raise TextWorkerError("TEXT_REQUEST_INVALID", "请求与当前文本模型或支持的参数不符")
    request_id = request.get("id")
    if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
        raise TextWorkerError("TEXT_REQUEST_INVALID", "缺少有效请求标识")
    messages = request.get("messages")
    if not isinstance(messages, list) or not messages:
        raise TextWorkerError("TEXT_REQUEST_INVALID", "聊天请求缺少消息")
    for msg in messages:
        if (not isinstance(msg, dict) or set(msg) != {"role", "content"}
                or msg["role"] not in ("system", "user", "assistant")
                or not isinstance(msg["content"], str) or not msg["content"].strip()):
            raise TextWorkerError("TEXT_REQUEST_INVALID", "消息须包含角色和非空纯文本")
    budget = request.get("max_tokens")
    temperature = request.get("temperature")
    if type(budget) is not int or not 1 <= budget <= MAX_OUTPUT_TOKENS:
        raise TextWorkerError("TEXT_REQUEST_INVALID", "文本输出 token 预算无效")
    if (type(temperature) not in (float, int) or not 0 <= temperature <= 2
            or not math.isfinite(temperature)):
        raise TextWorkerError("TEXT_REQUEST_INVALID", "文本采样温度无效")


class LocalTextModel:
    def __init__(self, model_path, model_id, role, expected_digest):
        from yt2zh.text_model import verify_model

        if not model_path.is_absolute() or not model_path.is_dir():
            raise TextWorkerError("TEXT_MODEL_INVALID", "请选择现有本机模型目录")
        verified = verify_model(model_path, expected_digest, role=role)
        if verified["model_id"] != model_id:
            raise TextWorkerError("TEXT_MODEL_INVALID", "绑定模型与已检查的权重不一致")
        from mlx_lm.utils import load_model, load_tokenizer
        from mlx_lm.generate import stream_generate
        from mlx_lm.sample_utils import make_sampler

        config = json.loads((model_path / "config.json").read_bytes())
        # MLX-LM 0.32.2's qwen3_5.ModelArgs supports flat text checkpoints.
        # Its automatic module lookup only handles the family name qwen3_5.
        model_config = None
        if config.get("model_type") == "qwen3_5_text":
            if config.get("architectures") != ["Qwen3_5ForCausalLM"]:
                raise TextWorkerError("TEXT_MODEL_INVALID", "无法识别此 Qwen3.5 文本权重结构")
            model_config = {"model_type": "qwen3_5"}
        self.model, loaded_config = load_model(model_path, model_config=model_config, trust_remote_code=False)
        self.tokenizer = load_tokenizer(model_path, {"local_files_only": True, "trust_remote_code": False},
                                        eos_token_ids=loaded_config.get("eos_token_id"))
        text_config = loaded_config.get("text_config") or loaded_config
        self.context_length = text_config.get("max_position_embeddings")
        if type(self.context_length) is not int or self.context_length <= 0:
            raise TextWorkerError("TEXT_MODEL_INVALID", "模型缺少有效上下文长度")
        self.head_width = text_config.get("head_dim")
        self.attention_heads = text_config.get("num_attention_heads")
        if any(type(size) is not int or size <= 0 for size in (self.head_width, self.attention_heads)):
            raise TextWorkerError("TEXT_MODEL_INVALID", "模型缺少有效的注意力维度")
        self.model_id = model_id
        self.stream = stream_generate
        self.make_sampler = make_sampler

    def complete(self, request):
        from yt2zh.text_response import visible_completion

        validate_request(request, self.model_id)
        prompt = self.tokenizer.apply_chat_template(
            request["messages"], tokenize=True, add_generation_prompt=True, enable_thinking=False,
        )
        if not len(prompt) or len(prompt) + request["max_tokens"] > self.context_length:
            raise TextWorkerError("TEXT_CONTEXT_LIMIT", "输入和输出预算超过当前模型的上下文长度")
        suffix = self.tokenizer.decode(prompt[-32:], skip_special_tokens=False)
        opened_by_template = suffix.rstrip().endswith("<think>")
        pieces = []
        last = None
        for last in self.stream(self.model, self.tokenizer, prompt=prompt,
                                prefill_step_size=prefill_step_size(self.head_width, self.attention_heads, len(prompt)),
                                max_tokens=request["max_tokens"],
                                sampler=self.make_sampler(temp=request["temperature"])):
            pieces.append(last.text)
        if last is None or last.finish_reason not in ("stop", "length"):
            raise TextWorkerError("TEXT_GENERATION_FAILED", "模型没有返回明确的停止状态")
        text = visible_completion("".join(pieces), opened_by_template=opened_by_template)
        if not text.strip():
            raise TextWorkerError("TEXT_GENERATION_FAILED", "模型未生成可用正文")
        return {
            "object": "chat.completion", "model": self.model_id,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                         "finish_reason": last.finish_reason}],
            "usage": {"prompt_tokens": last.prompt_tokens, "completion_tokens": last.generation_tokens,
                      "total_tokens": last.prompt_tokens + last.generation_tokens},
        }


def write_frame(output, value):
    output.write(json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n")
    output.flush()


def process_requests(model, input_stream, output):
    while True:
        raw = input_stream.readline(MAX_LINE_BYTES + 1)
        if not raw:
            return 0
        if len(raw) > MAX_LINE_BYTES or not raw.endswith(b"\n"):
            write_frame(output, {"id": None, "ok": False, "error": {
                "code": "TEXT_REQUEST_INVALID", "message": "请求行不完整或超过大小限制"}})
            return 2
        request_id = None
        try:
            request = json.loads(raw)
            if isinstance(request, dict) and isinstance(request.get("id"), str) and len(request["id"]) <= 128:
                request_id = request["id"]
            response = model.complete(request)
        except (UnicodeError, json.JSONDecodeError, RecursionError):
            code, detail = "TEXT_REQUEST_INVALID", "请求 JSON 无效"
        except TextWorkerError as exc:
            code, detail = exc.code, str(exc)
        except Exception:
            # Backend exceptions may include prompts, model paths or other private input.
            write_frame(output, {"id": request_id, "ok": False, "error": {
                "code": "TEXT_GENERATION_FAILED", "message": "本机文本推理失败，进程已停止"}})
            return 1
        else:
            write_frame(output, {"id": request_id, "ok": True, "response": response})
            continue
        write_frame(output, {"id": request_id, "ok": False, "error": {"code": code, "message": detail}})


def _watch_owner(pid):
    while os.getppid() == pid:
        time.sleep(0.5)
    os._exit(0)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Offline yt2zh text worker")
    parser.add_argument("--role", required=True, choices=["translate", "rewrite"])
    parser.add_argument("--model-path", type=Path, required=True)
    parser.add_argument("--model-id", required=True)
    parser.add_argument("--model-sha256", required=True)
    parser.add_argument("--parent-pid", type=int)
    args = parser.parse_args(argv)
    if args.parent_pid:
        if args.parent_pid != os.getppid():
            return 2
        threading.Thread(target=_watch_owner, args=(args.parent_pid,), daemon=True).start()
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1",
                      TOKENIZERS_PARALLELISM="false", HF_HUB_DISABLE_PROGRESS_BARS="1")
    # Keep native dependency messages off the machine-readable stream, too.
    with os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1) as output:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        with redirect_stdout(sys.stderr):
            from yt2zh.audio_worker import install_offline_network_guard
            install_offline_network_guard()
            try:
                model = LocalTextModel(args.model_path, args.model_id, args.role, args.model_sha256)
            except (OSError, ValueError):
                write_frame(output, {"ready": False, "error": {
                    "code": "TEXT_MODEL_INVALID", "message": "无法校验或加载本机文本模型"}})
                return 2
            except Exception:
                write_frame(output, {"ready": False, "error": {
                    "code": "TEXT_WORKER_START_FAILED", "message": "无法启动本机 MLX 文本推理"}})
                return 1
            write_frame(output, {"ready": True, "protocol": PROTOCOL, "model": args.model_id})
            return process_requests(model, sys.stdin.buffer, output)


if __name__ == "__main__":
    raise SystemExit(main())
