"""一次朗读的单调时钟计时。仅写随机关联号、固定阶段名与数值。"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from contextlib import contextmanager
from typing import Iterator

log = logging.getLogger(__name__)


class TtsTiming:
    def __init__(self, *, segment: int = 0) -> None:
        self.trace_id = uuid.uuid4().hex[:16]
        self.origin = time.perf_counter()
        self.segment = segment  # 0 表示独立合成（例如验证模型）
        self._body_begin: float | None = None
        self._body_sent: float | None = None
        self._headers: float | None = None

    async def trace_http(self, name: str, _info: dict) -> None:
        # 只消费传输事件名。代理 CONNECT 后的实际请求会重新开始计时。
        if name.endswith(".send_request_body.started"):
            self._body_begin = time.perf_counter()
            self._body_sent = self._headers = None
        elif name.endswith(".send_request_body.complete"):
            self._body_sent = time.perf_counter()
        elif name.endswith(".receive_response_headers.complete"):
            self._headers = time.perf_counter()

    def mark(self, stage: str, begin: float, status: str = "ok") -> float:
        now = time.perf_counter()
        detail = ""
        if stage == "request" and self._body_begin is not None and self._body_sent is not None:
            detail = f" send_body_ms={(self._body_sent - self._body_begin) * 1000:.2f}"
            if self._headers is not None:
                detail += f" wait_headers_ms={(self._headers - self._body_sent) * 1000:.2f}"
        log.info(
            "tts.timing id=%s segment=%d stage=%s status=%s duration_ms=%.2f elapsed_ms=%.2f%s",
            self.trace_id, self.segment, stage, status, (now - begin) * 1000, (now - self.origin) * 1000, detail,
        )
        return now

    @contextmanager
    def measure(self, stage: str) -> Iterator[None]:
        begin = time.perf_counter()
        try:
            yield
        except asyncio.CancelledError:
            self.mark(stage, begin, "cancelled")
            raise
        except Exception:
            self.mark(stage, begin, "failed")
            raise
        else:
            self.mark(stage, begin)
