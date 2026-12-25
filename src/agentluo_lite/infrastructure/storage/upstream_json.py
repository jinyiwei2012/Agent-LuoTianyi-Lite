"""按顶层记录解码双端 data.json，避免同时持有整个原文件和 Unicode 文本。"""

from __future__ import annotations

import codecs
import json
import re
from functools import partial
from typing import Any, Iterable

from .archive_support import ArchiveError, MAX_RECORDS, _finite_float, _reject_constant, _unique_object

_SPACE = re.compile(r"[ \t\r\n]*")


class _Reader:
    """只拆分外层对象和记录列表。字符串、嵌套结构及数值均交给标准 JSON 解码器。"""

    def __init__(self, blocks: Iterable[bytes]) -> None:
        self.chunks = codecs.iterdecode(blocks, "utf-8-sig")
        self.buffer = ""
        self.pos = 0
        self.eof = False
        # raw_decode 只在单条记录内共享字段名，给同一次导入的小字段名保留有界缓存。
        self.decoder = json.JSONDecoder(
            object_pairs_hook=partial(_unique_object, keys={}), parse_constant=_reject_constant, parse_float=_finite_float,
        )

    def _refill(self) -> None:
        # 保留跨块的单条记录，倍增读取量，避免长文本每增加一块就从头解码。
        tail = self.buffer[self.pos:]
        parts = [tail]
        needed = max(1, len(tail))
        while needed > 0:
            chunk = next(self.chunks, None)
            if chunk is None:
                self.eof = True
                break
            parts.append(chunk)
            needed -= len(chunk)
        self.buffer = "".join(parts)
        self.pos = 0

    def peek(self) -> str:
        while True:
            self.pos = _SPACE.match(self.buffer, self.pos).end()
            if self.pos < len(self.buffer):
                return self.buffer[self.pos]
            if self.eof:
                return ""
            self._refill()

    def take(self, char: str) -> bool:
        if self.peek() != char:
            return False
        self.pos += 1
        return True

    def expect(self, char: str) -> None:
        if not self.take(char):
            raise ArchiveError("归档 JSON 无效")

    def value(self) -> Any:
        self.peek()
        while True:
            try:
                value, end = self.decoder.raw_decode(self.buffer, self.pos)
            except json.JSONDecodeError as exc:
                # 未结束的字符串可跨任意多块。其他不完整标记（如 \u1234）只可能靠近块尾。
                if self.eof or (len(self.buffer) - exc.pos > 6 and not exc.msg.startswith("Unterminated string")):
                    raise ArchiveError("归档 JSON 无效") from exc
            except ArchiveError:
                raise
            except ValueError:
                # 小数点或指数尚未到齐时，解码器可能暂按整数检查位数。补齐后仍由它执行原限制。
                if self.eof or self.buffer[-1] not in "0123456789.eE+-":
                    raise
            else:
                # 跨块数字可能暂时只读到整数部分或指数前缀。
                if self.eof or (end < len(self.buffer) and self.buffer[end] not in ".eE"):
                    self.pos = end
                    return value
            self._refill()

    def records(self, key: str) -> list[Any]:
        rows = []
        if self.take("]"):
            return rows
        while True:
            if key != "warnings" and len(rows) >= MAX_RECORDS:
                raise ArchiveError(f"{key} 列表非法")
            rows.append(self.value())
            if self.take("]"):
                return rows
            self.expect(",")


def read_upstream_data(blocks: Iterable[bytes]) -> dict[str, Any]:
    reader = _Reader(blocks)
    data = {}
    try:
        reader.expect("{")
        if not reader.take("}"):
            while True:
                key = reader.value()
                if not isinstance(key, str) or key in data:
                    raise ArchiveError("归档 JSON 键非法或重复")
                reader.expect(":")
                data[key] = reader.records(key) if reader.take("[") else reader.value()
                if reader.take("}"):
                    break
                reader.expect(",")
        if reader.peek():
            raise ArchiveError("归档 JSON 末尾存在多余内容")
        return data
    except ArchiveError:
        raise
    except (ValueError, RecursionError) as exc:
        raise ArchiveError("归档 JSON 无效") from exc
