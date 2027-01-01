"""按顶层记录解码双端 data.json，避免同时持有整个原文件和 Unicode 文本。"""

from __future__ import annotations

import codecs
import json
import re
from functools import partial
from typing import Any, Iterable

from .archive_support import ArchiveError, MAX_RECORDS, _finite_float, _reject_constant, _unique_object

_SPACE = re.compile(r"[ \t\r\n]*")
_STRUCT = re.compile(r'[\[\]{}"]')
_STR_SPECIAL = re.compile(r'["\\]')
_DELIMITER = re.compile(r"[\s,\]}]")
_STARTERS = frozenset('"{[-0123456789tfnNI')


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

    def _pull(self) -> bool:
        """丢弃已读完的块并取下一块，不复制或拼接已解析文本。"""
        if self.eof:
            return False
        while True:
            chunk = next(self.chunks, None)
            if chunk is None:
                self.eof = True
                self.buffer = ""
                self.pos = 0
                return False
            if chunk:
                self.buffer = chunk
                self.pos = 0
                return True

    def _next_segment(self, pieces: list[str], segment: str, start: int) -> tuple[str, int, int]:
        """把当前块剩余部分记入待拼接片段，再读取下一块。"""
        if start < len(segment):
            pieces.append(segment[start:])
        self.buffer = ""
        self.pos = 0
        while True:
            if self.eof:
                raise ArchiveError("归档 JSON 无效")
            chunk = next(self.chunks, None)
            if chunk is None:
                self.eof = True
                raise ArchiveError("归档 JSON 无效")
            if chunk:
                return chunk, 0, 0

    def peek(self) -> str:
        while True:
            self.pos = _SPACE.match(self.buffer, self.pos).end()
            if self.pos < len(self.buffer):
                return self.buffer[self.pos]
            if self.eof:
                return ""
            self._pull()

    def take(self, char: str) -> bool:
        if self.peek() != char:
            return False
        self.pos += 1
        return True

    def expect(self, char: str) -> None:
        if not self.take(char):
            raise ArchiveError("归档 JSON 无效")

    def _finish_span(self, pieces: list[str], segment: str, start: int, end: int) -> str:
        if start < end:
            pieces.append(segment[start:end])
        self.buffer = segment
        self.pos = end
        return "".join(pieces)

    def _span_text(self) -> str:
        """跨块定位当前完整值的原文，只拼接这一条值，避免把后续文本并入同一缓冲。"""
        segment = self.buffer
        start = self.pos
        index = start
        pieces: list[str] = []
        first = segment[index]
        if first == '"':
            index += 1
            escaped = False
            while True:
                if index >= len(segment):
                    segment, index, start = self._next_segment(pieces, segment, start)
                    continue
                if escaped:
                    index += 1
                    escaped = False
                    continue
                match = _STR_SPECIAL.search(segment, index)
                if match is None:
                    index = len(segment)
                    continue
                found = match.start()
                if segment[found] == "\\":
                    index = found + 1
                    escaped = True
                else:
                    end = found + 1
                    break
            return self._finish_span(pieces, segment, start, end)
        if first in "{[":
            depth = 0
            in_string = False
            escaped = False
            while True:
                if index >= len(segment):
                    segment, index, start = self._next_segment(pieces, segment, start)
                    continue
                if in_string:
                    if escaped:
                        index += 1
                        escaped = False
                        continue
                    match = _STR_SPECIAL.search(segment, index)
                    if match is None:
                        index = len(segment)
                        continue
                    found = match.start()
                    if segment[found] == "\\":
                        index = found + 1
                        escaped = True
                    else:
                        in_string = False
                        index = found + 1
                    continue
                match = _STRUCT.search(segment, index)
                if match is None:
                    index = len(segment)
                    continue
                found = match.start()
                char = segment[found]
                index = found + 1
                if char == '"':
                    in_string = True
                elif char in "{[":
                    depth += 1
                else:
                    depth -= 1
                    if depth == 0:
                        end = index
                        break
            return self._finish_span(pieces, segment, start, end)
        if first in "-0123456789tfnNI":
            while True:
                if index >= len(segment):
                    segment, index, start = self._next_segment(pieces, segment, start)
                    continue
                match = _DELIMITER.search(segment, index)
                if match is None:
                    index = len(segment)
                    continue
                end = match.start()
                break
            return self._finish_span(pieces, segment, start, end)
        raise ArchiveError("归档 JSON 无效")

    def _decode_span(self) -> Any:
        text = self._span_text()
        try:
            return self.decoder.decode(text)
        except ArchiveError:
            raise
        except (ValueError, RecursionError) as exc:
            raise ArchiveError("归档 JSON 无效") from exc

    def value(self) -> Any:
        self.peek()
        if self.pos >= len(self.buffer):
            raise ArchiveError("归档 JSON 无效")
        first = self.buffer[self.pos]
        if first not in _STARTERS:
            raise ArchiveError("归档 JSON 无效")
        try:
            value, end = self.decoder.raw_decode(self.buffer, self.pos)
        except ArchiveError:
            raise
        except json.JSONDecodeError as exc:
            # 未结束的字符串可跨任意多块。其他不完整标记（如 \u1234）只可能靠近块尾。
            if self.eof or (len(self.buffer) - exc.pos > 6 and not exc.msg.startswith("Unterminated string")):
                raise ArchiveError("归档 JSON 无效") from exc
        except ValueError:
            # 小数点或指数尚未到齐时，解码器可能暂按整数检查位数。补齐后仍由它执行原限制。
            if self.eof or self.buffer[-1] not in "0123456789.eE+-":
                raise ArchiveError("归档 JSON 无效")
        except RecursionError as exc:
            raise ArchiveError("归档 JSON 无效") from exc
        else:
            if first in "-0123456789":
                # 跨块数字可能暂时只读到整数部分或指数前缀。
                if self.eof or (end < len(self.buffer) and self.buffer[end] not in ".eE"):
                    self.pos = end
                    return value
            else:
                self.pos = end
                return value
        return self._decode_span()

    def records(self, key: str) -> list[Any]:
        rows = []
        if self.take("]"):
            return rows
        while True:
            if len(rows) >= MAX_RECORDS:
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
