"""管线异常类型（契约 §4 错误约定）。"""

from __future__ import annotations

from typing import Optional


class JobCanceledError(Exception):
    """协作式取消：stage 循环检测到 ctx.is_canceled() 后抛出。"""


class TranslationResponseMismatch(ValueError):
    """A complete response contained mismatched cue IDs or missing cue text.

    This carries validation facts only, never the model's raw text. It is not a
    transport failure and does not authorize resending the original request.
    """

    execution_state = "invalid_response"
    response_received = True

    def __init__(self, service_name: str, expected_count: int, returned_count: int, *, empty_count: int = 0):
        self.expected_count = expected_count
        self.returned_count = returned_count
        self.numbered_count = returned_count
        self.empty_count = empty_count
        super().__init__(f"{service_name} 完整译文编号或句数不对应：输入 {expected_count} 条，返回 {returned_count} 条"
                         + (f"（其中 {empty_count} 条空译文）" if empty_count else ""))


class StageError(Exception):
    """阶段失败，code 对应契约 §4 的错误码（如 DOWNLOAD_FAILED / ASR_FAILED）。"""

    def __init__(self, code: str, message: str, stage: Optional[str] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.stage = stage
