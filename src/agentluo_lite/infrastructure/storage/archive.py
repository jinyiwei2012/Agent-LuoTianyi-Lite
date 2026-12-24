"""原项目 v2 完整归档一次性导入 + Lite 整档备份/恢复。

所有校验都在只读解包阶段完成；确认导入/恢复时重新校验，再写入一份全新的档案目录。
导入与恢复都不调用模型、不读取也不写入任何密钥。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import zipfile
from pathlib import Path
from typing import Any

from agentluo_lite.infrastructure.platform.paths import ProfilePaths, write_json_atomic
from agentluo_lite.infrastructure.storage.settings_schema import (
    SettingsValidationError, portable_settings, reference_audio_stems, validate_settings,
)
from agentluo_lite.infrastructure.timeutil import now_iso
from agentluo_lite.infrastructure.storage.archive_support import (
    LITE_BACKUP_FORMAT,
    LITE_BACKUP_VERSION,
    MAX_ARCHIVE_BYTES,
    MAX_ENTRIES,
    MAX_ENTRY_BYTES,
    MAX_EXPANDED_BYTES,
    MAX_RECORDS,
    UPSTREAM_FORMAT,
    UPSTREAM_VERSION,
    ArchiveError,
    _SHA_RE,
    _read_json,
    _read_members,
    _safe_name,
    _sha256,
)
from agentluo_lite.infrastructure.storage.chat_db import ChatDB, SCHEMA_VERSION as CHAT_SCHEMA_VERSION
from agentluo_lite.infrastructure.storage.memory_db import MEMORY_SCHEMA_VERSION, MemoryDB
from agentluo_lite.infrastructure.storage.upstream_archive import inspect_upstream_v2
from agentluo_lite.infrastructure.storage.upstream_import import import_upstream_into_profile

__all__ = [
    "ArchiveError",
    "CHAT_SCHEMA_VERSION",
    "LITE_BACKUP_FORMAT",
    "LITE_BACKUP_VERSION",
    "MAX_ARCHIVE_BYTES",
    "MAX_ENTRIES",
    "MAX_ENTRY_BYTES",
    "MAX_EXPANDED_BYTES",
    "MAX_RECORDS",
    "MEMORY_SCHEMA_VERSION",
    "UPSTREAM_FORMAT",
    "UPSTREAM_VERSION",
    "import_upstream_into_profile",
    "inspect_lite_backup",
    "inspect_upstream_v2",
    "package_lite_backup",
    "restore_lite_backup_into_profile",
    "snapshot_lite_backup",
]


# ============================================================================
# Lite 整档备份 / 恢复
# ============================================================================


def _sqlite_snapshot(source: Path, dest: Path) -> None:
    src = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def snapshot_lite_backup(profile: ProfilePaths) -> dict[str, Any]:
    """快照阶段（暂停写入时调用）：一致性 SQLite 快照 + 固定媒体原件到临时目录。"""
    tmp_dir = Path(tempfile.mkdtemp(prefix="agentluo-backup-"))
    try:
        _sqlite_snapshot(profile.chat_db, tmp_dir / "chat.sqlite")
        _sqlite_snapshot(profile.memory_db, tmp_dir / "memory.sqlite")
        settings = profile.settings_file.read_bytes() if profile.settings_file.is_file() else b"{}"
        data = _read_json(settings)
        _validate_lite_settings(data)
        write_json_atomic(tmp_dir / "settings.json", portable_settings(data))
        media_files: list[tuple[str, Path]] = []
        missing_media_ids: list[str] = []
        seen_media_paths: set[str] = set()
        for row in _media_rows(profile):
            media_id = str(row.get("id") or "")
            status = str(row.get("status") or "")
            rel = str(row.get("rel_path") or "")
            if status == "missing" or not rel:
                missing_media_ids.append(media_id)
                continue
            if status != "available" or not _LITE_MEDIA_RE.fullmatch(rel) or ".." in rel.split("/"):
                raise ArchiveError("媒体相对路径非法")
            if rel in seen_media_paths:
                raise ArchiveError("媒体表存在重复的相对路径")
            seen_media_paths.add(rel)
            path = profile.directory / rel
            if path.is_file():
                if path.is_symlink():
                    raise ArchiveError("媒体原件不能是符号链接")
                fixed = tmp_dir / rel
                fixed.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, fixed)
                media_files.append((rel, path))
            else:
                missing_media_ids.append(media_id)
        if missing_media_ids:
            # 快照内把缺失原件如实标为 missing，保证备份内部一致且可恢复
            snap = sqlite3.connect(str(tmp_dir / "chat.sqlite"))
            try:
                snap.executemany(
                    "UPDATE media SET status='missing', rel_path='', sha256='', size_bytes=0 WHERE id=?",
                    [(mid,) for mid in missing_media_ids if mid],
                )
                snap.commit()
            finally:
                snap.close()
        checksums: dict[str, str] = {}
        sizes: dict[str, int] = {}
        for name in ("chat.sqlite", "memory.sqlite", "settings.json"):
            data = (tmp_dir / name).read_bytes()
            checksums[name] = _sha256(data)
            sizes[name] = len(data)
        for rel, path in media_files:
            data = (tmp_dir / rel).read_bytes()
            checksums[rel] = _sha256(data)
            sizes[rel] = len(data)
        manifest = {
            "format": LITE_BACKUP_FORMAT, "version": LITE_BACKUP_VERSION, "created_at": now_iso(),
            "profile_version": profile.version, "chat_schema": CHAT_SCHEMA_VERSION, "memory_schema": MEMORY_SCHEMA_VERSION,
            "files": checksums,
            "sizes": sizes,
        }
        return {"tmp_dir": tmp_dir, "manifest": manifest, "media_files": media_files}
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


_PACKAGE_REPLACE_LOCK = threading.Lock()


def package_lite_backup(snapshot: dict[str, Any], target: Path) -> Path:
    """封装备份阶段（已解除暂停后调用）：只读临时快照，不触碰活动档案。"""
    target = Path(target)
    tmp_dir: Path = snapshot["tmp_dir"]
    manifest = snapshot["manifest"]
    temp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent), delete=False,
        ) as handle:
            temp_path = Path(handle.name)
        with zipfile.ZipFile(temp_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            for name in ("chat.sqlite", "memory.sqlite", "settings.json"):
                archive.write(tmp_dir / name, name)
            for rel, _path in snapshot["media_files"]:
                archive.write(tmp_dir / rel, rel)
        try:
            inspect_lite_backup(temp_path)
        except ArchiveError as exc:
            raise ArchiveError(f"Lite 备份封装校验失败：{exc}") from exc
        with _PACKAGE_REPLACE_LOCK:
            os.replace(temp_path, target)
        temp_path = None
        return target
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _media_rows(profile: ProfilePaths) -> list[dict[str, Any]]:
    con = sqlite3.connect(f"file:{profile.chat_db.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute("SELECT id, rel_path, status FROM media").fetchall()]
    finally:
        con.close()


_LITE_MEDIA_RE = re.compile(r"^media/(?:avatars/)?[A-Za-z0-9._-]{1,80}(?:/[A-Za-z0-9._-]{1,80})?$")


def _validate_lite_settings(settings: Any) -> dict[str, Any]:
    try:
        validate_settings(settings, reference_stems=reference_audio_stems())
    except SettingsValidationError as exc:
        raise ArchiveError(f"Lite 备份 settings.json 非法：{exc}") from exc
    return settings


_CHAT_REQUIRED_TABLES: dict[str, set[str]] = {
    "meta": {"key", "value"},
    "messages": {"seq", "id", "role", "kind", "content", "model_content", "media_id", "round_id", "segment_index", "tone", "expression", "status", "read_only", "history_only", "meta_json", "created_at"},
    "rounds": {"id", "status", "memory_state", "created_at", "finalized_at", "meta_json"},
    "context_state": {"id", "summary", "summary_covered_seq", "summary_version", "updated_at"},
    "user_profile": {"id", "description", "version", "profile_covered_seq", "updated_at"},
    "dynamic_posts": {"id", "author_type", "author_id", "visibility", "content", "image_refs", "source_type", "source_id", "allow_comment", "memory_status", "reply_status", "status", "read_only", "created_at", "updated_at"},
    "dynamic_comments": {"id", "dynamic_id", "author_type", "author_id", "parent_comment_id", "content", "source_id", "memory_status", "reply_status", "status", "read_only", "created_at", "updated_at"},
    "dynamic_read_state": {"id", "last_read_at"},
    "diary_state": {"target_date", "status", "night_attempted", "next_day_attempted", "post_id", "error", "updated_at"},
    "media": {"id", "kind", "mime_type", "rel_path", "sha256", "size_bytes", "width", "height", "duration_ms", "original_name", "status", "created_at"},
    "call_records": {"id", "started_at", "ended_at", "duration_ms", "summary", "read_only", "created_at"},
    "proactive_state": {"id", "updated_at"},
    "task_state": {"key", "value"},
    "kv": {"key", "value"},
}
_MEMORY_REQUIRED_TABLES: dict[str, set[str]] = {
    "meta": {"key", "value"},
    "memory_items": {"id", "kind", "source_type", "source_id", "object_id", "content", "content_hash", "speaker", "title", "occurred_at", "created_at", "history_only", "read_only", "meta_json"},
    "memory_chunks": {"id", "memory_id", "position", "chunk_text", "token_count", "created_at"},
}


_SUPPORTED_CHAT_SCHEMAS = {1, 2}


def _required_tables_for(kind: str, schema_version: int) -> dict[str, set[str]]:
    if kind == "memory":
        return _MEMORY_REQUIRED_TABLES
    if schema_version == 2:
        tables = {table: set(columns) for table, columns in _CHAT_REQUIRED_TABLES.items()}
        tables["call_records"] = tables["call_records"] | {"result"}
        return tables
    return _CHAT_REQUIRED_TABLES


def _validate_sqlite_member(blob: bytes, *, kind: str) -> tuple[int, list[dict[str, Any]]]:
    if len(blob) < 512 or not blob.startswith(b"SQLite format 3\x00"):
        raise ArchiveError(f"Lite 备份的 {kind}.sqlite 不是已初始化的 SQLite 数据库")
    supported = _SUPPORTED_CHAT_SCHEMAS if kind == "chat" else {MEMORY_SCHEMA_VERSION}
    media_rows: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="agentluo-lite-verify-") as td:
        path = Path(td) / f"{kind}.sqlite"
        path.write_bytes(blob)
        con = None
        try:
            con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro&immutable=1", uri=True)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA trusted_schema=OFF")
            con.execute("PRAGMA query_only=ON")
            integrity = [tuple(r) for r in con.execute("PRAGMA integrity_check").fetchall()]
            if integrity != [("ok",)]:
                raise ArchiveError(f"Lite 备份的 {kind}.sqlite 完整性校验失败")
            row = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if row is None:
                raise ArchiveError(f"Lite 备份的 {kind}.sqlite 缺少数据库版本")
            try:
                db_schema = int(str(row[0]))
            except ValueError as exc:
                raise ArchiveError(f"Lite 备份的 {kind}.sqlite 版本值非法") from exc
            if db_schema not in supported:
                raise ArchiveError(f"Lite 备份的 {kind}.sqlite 数据库版本不受支持")
            required = _required_tables_for(kind, db_schema)
            for table, columns in required.items():
                actual = {str(r[1]) for r in con.execute(f'PRAGMA table_info("{table}")').fetchall()}
                if not actual or not columns <= actual:
                    raise ArchiveError(f"Lite 备份的 {kind}.sqlite 缺少必要表或列：{table}")
            if kind == "chat" and db_schema == 1:
                actual = {str(r[1]) for r in con.execute('PRAGMA table_info("call_records")').fetchall()}
                if "result" in actual:
                    raise ArchiveError("Lite 备份的 chat.sqlite 版本与表结构不一致")
            if con.execute("PRAGMA foreign_key_check").fetchall():
                raise ArchiveError(f"Lite 备份的 {kind}.sqlite 外键引用不完整")
            if kind == "chat":
                media_rows = [dict(r) for r in con.execute("SELECT id, rel_path, status FROM media").fetchall()]
        except ArchiveError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ArchiveError(f"Lite 备份的 {kind}.sqlite 无法通过只读校验") from exc
        finally:
            if con is not None:
                con.close()
    return db_schema, media_rows


def _validate_lite_members(members: dict[str, bytes], manifest: dict[str, Any]) -> dict[str, Any]:
    checksums = manifest.get("files")
    sizes = manifest.get("sizes")
    if not isinstance(checksums, dict) or not isinstance(sizes, dict):
        raise ArchiveError("Lite 备份缺少文件校验清单")
    expected = set(members) - {"manifest.json"}
    if set(checksums) != expected or set(sizes) != expected:
        raise ArchiveError("Lite 备份文件与清单不一致")
    for name in expected:
        if name not in {"chat.sqlite", "memory.sqlite", "settings.json"} and not name.startswith("media/"):
            raise ArchiveError("Lite 备份包含不允许的文件类型")
        _safe_name(name)
        if name.startswith("media/") and (not _LITE_MEDIA_RE.fullmatch(name) or ".." in name.split("/")):
            raise ArchiveError("Lite 备份媒体路径非法")
        checksum = checksums[name]
        if not isinstance(checksum, str) or not _SHA_RE.fullmatch(checksum) or _sha256(members[name]) != checksum:
            raise ArchiveError(f"Lite 备份文件校验失败：{name}")
        if type(sizes[name]) is not int or sizes[name] != len(members[name]):
            raise ArchiveError(f"Lite 备份文件大小不符：{name}")
    if not all(name in members for name in ("chat.sqlite", "memory.sqlite", "settings.json")):
        raise ArchiveError("Lite 备份缺少必要文件")
    manifest_chat_schema = manifest.get("chat_schema")
    manifest_memory_schema = manifest.get("memory_schema")
    if (
        type(manifest_chat_schema) is not int
        or manifest_chat_schema not in _SUPPORTED_CHAT_SCHEMAS
        or manifest_memory_schema != MEMORY_SCHEMA_VERSION
    ):
        raise ArchiveError("Lite 备份的数据库版本与当前程序不一致")
    try:
        settings = json.loads(members["settings.json"].decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise ArchiveError("Lite 备份 settings.json 非法") from exc
    _validate_lite_settings(settings)
    memory_schema, _memory_media = _validate_sqlite_member(members["memory.sqlite"], kind="memory")
    chat_schema, media_rows = _validate_sqlite_member(members["chat.sqlite"], kind="chat")
    if manifest_chat_schema != chat_schema or manifest_memory_schema != memory_schema:
        raise ArchiveError("Lite 备份清单与数据库版本不一致")
    referenced: set[str] = set()
    for row in media_rows:
        status = str(row.get("status") or "")
        rel = str(row.get("rel_path") or "")
        if status == "available":
            if not _LITE_MEDIA_RE.fullmatch(rel) or ".." in rel.split("/") or rel not in members:
                raise ArchiveError("Lite 备份媒体记录与其原件不一致")
            if rel in referenced:
                raise ArchiveError("Lite 备份媒体记录与相对路径不是一一对应")
            referenced.add(rel)
        elif status == "missing":
            if rel != "":
                raise ArchiveError("Lite 备份缺失媒体记录格式非法")
        else:
            raise ArchiveError("Lite 备份媒体状态非法")
    archived_media = {name for name in members if name.startswith("media/")}
    if archived_media != referenced:
        raise ArchiveError("Lite 备份包含未引用媒体或缺少已声明媒体")
    return settings


def inspect_lite_backup(path: Path) -> dict[str, Any]:
    members, _kind = _read_members(path)
    if "manifest.json" not in members:
        raise ArchiveError("不是有效的 Lite 备份：缺少 manifest.json")
    manifest = _read_json(members["manifest.json"])
    if not isinstance(manifest, dict) or manifest.get("format") != LITE_BACKUP_FORMAT:
        raise ArchiveError("不是 AgentluoChat-Lite 整档备份")
    if type(manifest.get("version")) is not int or manifest.get("version") != LITE_BACKUP_VERSION:
        raise ArchiveError("不支持的 Lite 备份版本")
    settings = _validate_lite_members(members, manifest)
    return {
        "kind": "lite", "manifest": manifest, "members": members, "warnings": [], "settings": settings,
        "counts": {"files": len(members) - 1, "media": sum(1 for name in members if name.startswith("media/"))},
    }


def restore_lite_backup_into_profile(archive: dict[str, Any], profile: ProfilePaths) -> None:
    """把已校验的 Lite 备份解到一个新的档案目录（调用方随后原子切换 current）。"""
    members: dict[str, bytes] = archive["members"]
    manifest = archive.get("manifest")
    if not isinstance(manifest, dict):
        raise ArchiveError("Lite 备份缺少清单信息")
    settings = _validate_lite_members(members, manifest)
    profile.directory.mkdir(parents=True, exist_ok=True)
    root = profile.directory.resolve()
    for name in ("chat.sqlite", "memory.sqlite"):
        target = (profile.directory / name).resolve()
        if target.parent != root:
            raise ArchiveError("Lite 备份路径非法")
        target.write_bytes(members[name])
    settings_target = profile.settings_file.resolve()
    if settings_target.parent != root:
        raise ArchiveError("Lite 备份路径非法")
    write_json_atomic(profile.settings_file, portable_settings(settings))
    for name, blob in members.items():
        if name.startswith("media/"):
            _safe_name(name)
            target = (profile.directory / name).resolve()
            if root not in target.parents:
                raise ArchiveError("Lite 备份包含越界媒体路径")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(blob)
    # 两库已通过只读完整性/版本校验；这里再以程序自身打开并关闭原项目导入入口
    try:
        chat = ChatDB(profile.chat_db)
    except Exception as exc:  # noqa: BLE001
        raise ArchiveError("Lite 备份数据库无法打开或版本不兼容") from exc
    try:
        mem = MemoryDB(profile.memory_db)
    except Exception as exc:  # noqa: BLE001
        chat.close()
        raise ArchiveError("Lite 备份数据库无法打开或版本不兼容") from exc
    try:
        chat.close_import()
        chat.set_meta("restored_from_backup", "1")
        chat.set_meta("credential_scope", "profile")
        chat.set_meta("imported_from_upstream", "0")
    finally:
        try:
            chat.close()
        finally:
            mem.close()
