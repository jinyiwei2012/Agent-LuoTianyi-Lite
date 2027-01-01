"""归档读取与通用字段校验的共享底层。"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator, TypeVar

from agentluo_lite.infrastructure.storage.settings_schema import MAX_PREFERENCE_LENGTH
from agentluo_lite.infrastructure.timeutil import BEIJING, get_zone, now_iso, parse_iso

MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024
MAX_EXPANDED_BYTES = 2 * 1024 * 1024 * 1024
MAX_ENTRY_BYTES = 64 * 1024 * 1024
MAX_DATA_JSON_BYTES = 256 * 1024 * 1024
MAX_LITE_DB_BYTES = 1024 * 1024 * 1024
MAX_ENTRIES = 4096
MAX_RECORDS = 100_000
UPSTREAM_FORMAT = "agentluo-data"
UPSTREAM_VERSION = 2
LITE_BACKUP_FORMAT = "agentluo-lite-backup"
LITE_BACKUP_VERSION = 1
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_MEDIA_PATH_RE = re.compile(r"^media/([A-Za-z0-9_-]{1,128})/content\.bin$")


class ArchiveError(ValueError):
    pass


def _unique_object(pairs: list[tuple[str, Any]], *, keys: dict[str, str] | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ArchiveError("JSON 包含重复键")
        if keys is not None and len(key) <= 64:
            key = keys.setdefault(key, key) if len(keys) < 512 else keys.get(key, key)
        result[key] = value
    return result


def _reject_constant(value: str) -> Any:
    raise ArchiveError(f"JSON 包含非法数值：{value}")


def _finite_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise ArchiveError("JSON 包含非有限数值")
    return result


def _read_json(data: bytes) -> Any:
    try:
        text = data.decode("utf-8-sig")
        return json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant, parse_float=_finite_float)
    except ArchiveError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ArchiveError("归档 JSON 无效") from exc


def _safe_name(name: str) -> str:
    if not name or name.startswith("/") or "\\" in name or ".." in name.split("/") or name.startswith("./"):
        raise ArchiveError("归档包含非法路径")
    if any(part in {"", ".", ".."} for part in name.split("/")):
        raise ArchiveError("归档包含非法路径")
    if len(name) > 512 or ":" in name or "\x00" in name:
        raise ArchiveError("归档包含非法路径")
    return name


def _check_size(name: str, size: int, upstream: bool) -> None:
    if upstream and name == "data.json":
        if size > MAX_DATA_JSON_BYTES:
            raise ArchiveError("双端备份的 data.json 超过 256 MiB，请在双端核对导出范围。")
    elif not upstream and name in {"chat.sqlite", "memory.sqlite"}:
        if size > MAX_LITE_DB_BYTES:
            raise ArchiveError(f"Lite 备份的 {name} 超过 1 GiB")
    elif size > MAX_ENTRY_BYTES:
        raise ArchiveError("归档内单个文件超过 64 MiB")


def _member_blocks(handle: BinaryIO, size: int) -> Iterator[bytes]:
    """只读声明的字节数。目录包在读取期间也可能被改写。"""
    while size:
        block = handle.read(min(size, 256 * 1024))
        if not block:
            raise ArchiveError("归档内文件长度不符")
        size -= len(block)
        yield block
    if handle.read(1):
        raise ArchiveError("归档文件在读取期间发生变化")


def _hash_member(handle: BinaryIO, size: int, target: BinaryIO | None = None) -> str:
    digest = hashlib.sha256()
    for block in _member_blocks(handle, size):
        digest.update(block)
        if target is not None:
            target.write(block)
    return digest.hexdigest()


_T = TypeVar("_T")


def _scan_members(path: Path, *, upstream: bool, read: Callable[[str, BinaryIO, int], _T]) -> tuple[dict[str, _T], str]:
    """对 ZIP 与目录包执行统一检查，通过后逐个交由调用方限量读取。"""
    path = Path(path)
    if not path.exists():
        raise ArchiveError("归档文件或目录不存在")
    members: dict[str, _T] = {}
    if path.is_dir():
        total = 0
        count = 0
        root_resolved = path.resolve()
        stack: list[tuple[Path, str]] = [(path, "")]
        while stack:
            directory, prefix = stack.pop()
            try:
                entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
            except OSError as exc:
                raise ArchiveError("归档目录无法读取") from exc
            for entry in entries:
                rel = _safe_name(f"{prefix}/{entry.name}" if prefix else entry.name)
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise ArchiveError("归档条目无法读取") from exc
                # Windows junction/挂载点/符号链接都带 reparse point 属性；不跟随也不读取
                reparse = bool(getattr(info, "st_file_attributes", 0) & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT
                if entry.is_symlink() or reparse or stat.S_ISLNK(info.st_mode):
                    raise ArchiveError("归档目录不能包含符号链接、junction 或重解析点")
                full = Path(entry.path)
                try:
                    resolved = full.resolve(strict=True)
                    if resolved != root_resolved and root_resolved not in resolved.parents:
                        raise ArchiveError("归档条目越界")
                except OSError as exc:
                    raise ArchiveError("归档条目无法解析") from exc
                if stat.S_ISDIR(info.st_mode):
                    stack.append((full, rel))
                    continue
                if not stat.S_ISREG(info.st_mode):
                    raise ArchiveError("归档目录包含不支持的文件类型")
                size = int(info.st_size)
                _check_size(rel, size, upstream)
                total += size
                count += 1
                if count > MAX_ENTRIES or total > MAX_EXPANDED_BYTES:
                    raise ArchiveError("归档条目过多或展开后过大")
                try:
                    with open(full, "rb") as handle:
                        members[rel] = read(rel, handle, size)
                except OSError as exc:
                    raise ArchiveError("归档文件无法读取") from exc
        return members, "dir"
    if path.stat().st_size > MAX_ARCHIVE_BYTES:
        raise ArchiveError("归档文件过大")
    try:
        with zipfile.ZipFile(path, "r") as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ENTRIES:
                raise ArchiveError("归档条目过多")
            total = 0
            for info in infos:
                if info.is_dir():
                    _safe_name(info.filename.rstrip("/"))
                    continue
                name = _safe_name(info.filename)
                if name in members:
                    raise ArchiveError("归档包含重复条目")
                if info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
                    raise ArchiveError("归档使用了不支持的压缩方式")
                _check_size(name, info.file_size, upstream)
                total += info.file_size
                if total > MAX_EXPANDED_BYTES:
                    raise ArchiveError("归档展开后过大")
                with archive.open(info) as handle:
                    members[name] = read(name, handle, info.file_size)
    except ArchiveError:
        raise
    except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
        raise ArchiveError("不是有效的 ZIP 归档") from exc
    return members, "zip"


def _fields(row: dict[str, Any], required: set[str] | tuple[str, ...], label: str) -> None:
    missing = set(required) - set(row)
    if missing:
        raise ArchiveError(f"{label} 缺少字段：{sorted(missing)[0]}")


def _text(value: Any, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise ArchiveError(f"{label} 非法")
    return value


def _time(value: Any, label: str) -> None:
    if not isinstance(value, str) or parse_iso(value) is None:
        raise ArchiveError(f"{label} 时间非法")


def _list(payload: dict[str, Any], key: str) -> list[dict[str, Any]]:
    rows = payload.get(key)
    if not isinstance(rows, list) or len(rows) > MAX_RECORDS:
        raise ArchiveError(f"{key} 列表非法")
    for row in rows:
        if not isinstance(row, dict):
            raise ArchiveError(f"{key} 记录非法")
    return rows


def _parse_materials(value: Any, label: str) -> list[Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise ArchiveError(f"{label} 不是有效 JSON") from exc
    if not isinstance(value, list):
        raise ArchiveError(f"{label} 必须是列表")
    return value


def _normalize_ts(value: Any) -> str:
    """原项目时间戳可能是无时区的本地时间（北京时间）；统一存成 UTC。"""
    if not value:
        return now_iso()
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return now_iso()
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=get_zone(BEIJING))
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


def _guess_ext(mime: str, default: str = "bin") -> str:
    return {
        "image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif",
        "audio/wav": "wav", "audio/x-wav": "wav", "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/aac": "aac", "audio/ogg": "ogg",
    }.get(str(mime).lower(), default)


def _load_meta(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def import_preferences(prefs: dict[str, Any]) -> dict[str, str]:
    return {
        "relationship": _pref(prefs, "relationship"),
        "address": _pref(prefs, "address", "nickname"),
        "expression": _pref(prefs, "expression", "speaking_style"),
        "personality": _pref(prefs, "personality", "#sym:personality_text"),
        "background": _pref(prefs, "background", "custom_context"),
    }


def _pref(prefs: dict[str, Any], *names: str) -> str:
    for name in names:
        value = prefs.get(name)
        if isinstance(value, str) and value.strip():
            if len(value.strip()) > MAX_PREFERENCE_LENGTH:
                raise ArchiveError(f"原档偏好 {name} 超过 {MAX_PREFERENCE_LENGTH} 字，请缩短后再导入。")
            return value.strip()
    return ""
