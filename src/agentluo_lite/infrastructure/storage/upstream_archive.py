"""原项目 v2 完整归档的只读解析与引用校验。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, BinaryIO, Iterator

from agentluo_lite.infrastructure.storage.archive_support import (
    ArchiveError,
    MAX_RECORDS,
    UPSTREAM_FORMAT,
    UPSTREAM_VERSION,
    _MEDIA_PATH_RE,
    _SHA_RE,
    _fields,
    _hash_member,
    _list,
    _member_blocks,
    _parse_materials,
    _safe_name,
    _scan_members,
    _text,
    _time,
    import_preferences,
)
from agentluo_lite.infrastructure.storage.upstream_json import read_upstream_data
from agentluo_lite.infrastructure.textutil import PROFILE_LIMIT, SUMMARY_INPUT_LIMIT

_DYNAMIC_POST_FIELDS = {
    "id", "author_type", "author_id", "owner_user_id", "visibility", "content", "image_refs",
    "source_type", "source_id", "allow_comment", "memory_policy", "memory_status", "reply_status",
    "status", "created_at", "updated_at",
}
_DYNAMIC_COMMENT_FIELDS = {
    "id", "dynamic_id", "author_type", "author_id", "owner_user_id", "parent_comment_id", "content",
    "memory_policy", "memory_status", "reply_status", "status", "created_at", "updated_at",
}
_OBJECT_FIELDS = {
    "id", "kind", "source_namespace", "source_record_id", "owner_character_id", "subject_user_id",
    "visibility", "occurred_at", "created_at",
}
_ACCEPTANCE_FIELDS = {
    "id", "owner_character_id", "source_namespace", "source_record_id", "input_kind", "object_id",
    "input_hash", "created_at",
}
_CONTENT_FIELDS = {
    "id", "object_id", "acceptance_id", "content_kind", "position", "owner_character_id",
    "subject_user_id", "visibility", "content", "material_map", "reply_to_content_id",
    "occurred_at", "created_at",
}
_CALL_FIELDS = {
    "call_id", "user_id", "character_id", "state", "outcome", "end_reason", "requested_at",
    "connected_at", "disconnected_at", "ended_at", "active_duration_ms", "summary_status",
    "maintenance_status", "conversation_id", "maintenance_turn_seq", "settlement_input_digest",
    "created_at", "updated_at",
}
_ROUND_FIELDS = {
    "round_id", "character_id", "user_id", "kind", "status", "memory_write_state", "occurred_at",
    "materials_json",
}
_PERSONAL = {"user_private", "user_character_private"}
MAX_CALL_ID_LENGTH = 256
MAX_CALL_TEXT_LENGTH = 400
_TOP_FIELDS = {
    "format", "version", "scope", "source_user_id", "exported_at", "conversations", "memories",
    "contexts", "profile", "media", "warnings",
}
_OPTIONAL_TOP_FIELDS = {"source_format"}
_BUSINESS_LISTS = (
    "chat_rounds", "chat_maintenance", "call_sessions", "call_maintenance",
    "dynamic_posts", "dynamic_comments", "memory_maintenance", "memory_objects",
    "memory_acceptances",
)
_CONVERSATION_FIELDS = ("uuid", "user_id", "character_id", "timestamp", "source", "type", "content", "meta_data")
_CONTEXT_FIELDS = ("character_id", "context_summary", "context_memory_count", "maintenance_entry_id", "updated_at")


def _read_upstream(path: Path) -> tuple[dict[str, Any], dict[str, str]]:
    """不假定清单位于首项。只保留结构化记录和每个成员实际读到的摘要。"""
    documents = {}

    def inspect(name: str, handle: BinaryIO, size: int) -> str:
        if name not in {"data.json", "manifest.json"}:
            return _hash_member(handle, size)
        digest = hashlib.sha256()

        def blocks() -> Iterator[bytes]:
            for block in _member_blocks(handle, size):
                digest.update(block)
                yield block

        documents[name] = read_upstream_data(blocks())
        return digest.hexdigest()

    digests, _ = _scan_members(path, upstream=True, read=inspect)
    return documents, digests


def _validate_envelope(documents: dict[str, Any], digests: dict[str, str]) -> dict[str, Any]:
    if "manifest.json" not in documents or "data.json" not in documents:
        raise ArchiveError("归档缺少 manifest.json 或 data.json")
    manifest = documents["manifest.json"]
    if not isinstance(manifest, dict) or manifest.get("format") != UPSTREAM_FORMAT:
        raise ArchiveError("不是原项目 v2 归档（format 不匹配）")
    if type(manifest.get("version")) is not int or manifest.get("version") != UPSTREAM_VERSION:
        raise ArchiveError("只支持原项目第 2 版归档")
    if manifest.get("scope") != "all":
        raise ArchiveError("只接受范围 all 的原项目完整归档")
    checksums = manifest.get("files")
    if not isinstance(checksums, dict) or "data.json" not in checksums:
        raise ArchiveError("manifest 缺少文件校验清单")
    expected_names = set(digests) - {"manifest.json"}
    if set(checksums) != expected_names:
        raise ArchiveError("manifest 与归档文件不一致")
    for name, checksum in checksums.items():
        _safe_name(name)
        if not isinstance(checksum, str) or not _SHA_RE.match(checksum):
            raise ArchiveError("manifest 校验值格式非法")
        if digests[name] != checksum:
            raise ArchiveError(f"文件校验失败：{name}")
    warnings = manifest.get("warnings")
    if not isinstance(warnings, list) or len(warnings) > MAX_RECORDS or not all(isinstance(item, str) for item in warnings):
        raise ArchiveError("manifest warnings 非法")
    data = documents["data.json"]
    if not isinstance(data, dict):
        raise ArchiveError("data.json 格式非法")
    if data.get("format") != UPSTREAM_FORMAT or type(data.get("version")) is not int or data.get("version") != UPSTREAM_VERSION:
        raise ArchiveError("data.json 格式或版本不符")
    if data.get("scope") != "all":
        raise ArchiveError("data.json 范围不是 all")
    data_warnings = data.get("warnings")
    if (
        not isinstance(data_warnings, list)
        or len(data_warnings) > MAX_RECORDS
        or not all(isinstance(item, str) for item in data_warnings)
    ):
        raise ArchiveError("data.json warnings 非法")
    if data_warnings != warnings:
        raise ArchiveError("manifest 与 data.json 的 warnings 不一致")
    _fields(data, _TOP_FIELDS | set(_BUSINESS_LISTS), "data.json")
    if not (set(data) - (_TOP_FIELDS | set(_BUSINESS_LISTS) | _OPTIONAL_TOP_FIELDS)) == set():
        raise ArchiveError("归档包含未知的顶层字段")
    owner = _text(data.get("source_user_id"), "source_user_id")
    _time(data.get("exported_at"), "exported_at")
    profile_raw = data.get("profile")
    if not isinstance(profile_raw, dict):
        raise ArchiveError("profile 非法")
    _fields(profile_raw, ("description", "preferences"), "profile")
    description = profile_raw.get("description")
    if description is not None and not isinstance(description, str):
        raise ArchiveError("profile.description 非法")
    preferences = profile_raw.get("preferences")
    if isinstance(preferences, str):
        try:
            preferences = json.loads(preferences)
        except ValueError as exc:
            raise ArchiveError("profile.preferences 非法") from exc
    if not isinstance(preferences, dict):
        raise ArchiveError("profile.preferences 非法")
    import_preferences(preferences)  # 预览时即提示超长字段，避免提交时才失败
    rows = {key: _list(data, key) for key in ("conversations", "contexts", "media", "memories", "memory_objects", "memory_acceptances", *_BUSINESS_LISTS)}
    return {"manifest": manifest, "data": data, "warnings": warnings, "owner": owner, "rows": rows}


def _inspect_media(rows: list[dict[str, Any]], digests: dict[str, str], warnings: list[str]) -> dict[str, Any]:
    media_ids: set[str] = set()
    media_paths: set[str] = set()
    missing = 0
    for row in rows:
        _fields(row, ("id", "kind", "mime_type", "duration_ms", "path", "sha256"), "media")
        mid = _text(row.get("id"), "media.id")
        if mid in media_ids:
            raise ArchiveError("media 标识重复")
        media_ids.add(mid)
        if row.get("kind") not in {"image", "audio"}:
            raise ArchiveError("media kind 非法")
        _text(row.get("mime_type"), "media.mime_type")
        duration = row.get("duration_ms")
        if duration is not None and not (type(duration) is int and duration >= 0):
            raise ArchiveError("media.duration_ms 非法")
        if row.get("path") is None:
            if row.get("sha256") is not None or not warnings:
                raise ArchiveError("缺失媒体未在 warnings 中说明")
            missing += 1
            continue
        media_path = _text(row.get("path"), "media.path")
        match = _MEDIA_PATH_RE.fullmatch(media_path)
        if match is None or match.group(1) != mid:
            raise ArchiveError("media 路径非法")
        if media_path in media_paths:
            raise ArchiveError("media 路径重复")
        media_paths.add(media_path)
        sha = row.get("sha256")
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            raise ArchiveError("media 校验值非法")
        if media_path not in digests:
            raise ArchiveError("归档缺少声明的媒体文件")
        if digests[media_path] != sha:
            raise ArchiveError("媒体文件校验失败")
    if set(digests) != {"manifest.json", "data.json", *media_paths}:
        raise ArchiveError("归档包含未引用或缺失的文件")
    return {"media_ids": media_ids, "media_paths": media_paths, "missing": missing}


def _inspect_conversations(rows: list[dict[str, Any]], owner: str, media_ids: set[str]) -> dict[str, str]:
    conversations: dict[str, str] = {}
    for row in rows:
        _fields(row, _CONVERSATION_FIELDS, "conversation")
        uid = _text(row.get("uuid"), "conversation.uuid")
        if uid in conversations:
            raise ArchiveError("会话记录标识重复")
        character_id = _text(row.get("character_id"), "conversation.character_id")
        conversations[uid] = character_id
        _text(row.get("user_id"), "conversation.user_id")
        if row.get("user_id") != owner:
            raise ArchiveError("会话记录归属非法")
        if row.get("source") not in {"user", "agent"}:
            raise ArchiveError("会话记录身份非法")
        _text(row.get("type"), "conversation.type")
        _text(row.get("content", ""), "conversation.content", allow_empty=True)
        _time(row.get("timestamp"), "conversation.timestamp")
        meta = row.get("meta_data")
        if meta is not None:
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except ValueError as exc:
                    raise ArchiveError("会话 meta_data 非法") from exc
            if not isinstance(meta, dict):
                raise ArchiveError("会话 meta_data 非法")
            media_id = meta.get("media_id")
            if media_id is not None and media_id not in media_ids:
                raise ArchiveError("会话引用了不存在的媒体")
            if row.get("type") == "call":
                _validate_call_metadata(meta, row.get("content"))
        elif row.get("meta_data") is not None:
            raise ArchiveError("会话 meta_data 非法")
        elif row.get("type") == "call":
            _validate_call_metadata({}, row.get("content"))
    return conversations


def _inspect_contexts(rows: list[dict[str, Any]]) -> None:
    seen_char: set[str] = set()
    for row in rows:
        _fields(row, _CONTEXT_FIELDS, "context")
        cid = _text(row.get("character_id"), "context.character_id")
        if cid in seen_char:
            raise ArchiveError("context.character_id 重复")
        seen_char.add(cid)
        _text(row.get("context_summary", ""), "context.context_summary", allow_empty=True)
        if type(row.get("context_memory_count")) is not int or row["context_memory_count"] < 0:
            raise ArchiveError("context.context_memory_count 非法")
        if row.get("maintenance_entry_id") is not None:
            _text(row.get("maintenance_entry_id"), "context.maintenance_entry_id")
        _time(row.get("updated_at"), "context.updated_at")


def _inspect_rounds(
    rows: list[dict[str, Any]], owner: str, conversations: dict[str, str],
) -> int:
    round_ids: set[str] = set()
    missing: dict[str, str] = {}
    for row in rows:
        _fields(row, _ROUND_FIELDS, "chat_rounds")
        rid = _text(row.get("round_id"), "chat_rounds.round_id")
        if rid in round_ids:
            raise ArchiveError("chat_rounds 标识重复")
        round_ids.add(rid)
        character_id = _text(row.get("character_id"), "chat_rounds.character_id")
        if row.get("user_id") != owner:
            raise ArchiveError("chat_rounds 归属非法")
        for key in ("kind", "status", "memory_write_state"):
            _text(row.get(key), f"chat_rounds.{key}")
        _time(row.get("occurred_at"), "chat_rounds.occurred_at")
        materials = _parse_materials(row.get("materials_json"), "chat_rounds.materials_json")
        seen: set[str] = set()
        for item in materials:
            if not isinstance(item, dict):
                raise ArchiveError("chat_rounds.materials_json 非法")
            mid = _text(item.get("message_id"), "轮次消息编号")
            if mid in seen:
                raise ArchiveError("同一轮次中的消息编号重复")
            seen.add(mid)
            if mid in conversations:
                if conversations[mid] != character_id:
                    raise ArchiveError("chat_rounds.materials_json 引用了其他角色的消息")
                continue

            # 双端单独清除聊天历史后仍保留轮次快照。只校验来源，不用快照补写聊天或记忆。
            speaker = item.get("speaker")
            if speaker not in ("user", "character") or item.get("speaker_id") != (
                owner if speaker == "user" else character_id
            ):
                raise ArchiveError("轮次缺少原消息且无法核对发言人")
            _text(item.get("text"), "轮次消息正文", allow_empty=True)
            _time(item.get("occurred_at"), "轮次消息时间")
            if missing.setdefault(mid, character_id) != character_id:
                raise ArchiveError("不同角色的轮次引用了同一条缺失消息")
    return len(missing)


def _validate_call_metadata(meta: dict[str, Any], content: Any) -> None:
    call_id = meta.get("call_id")
    if call_id is not None and (not isinstance(call_id, str) or len(call_id) > MAX_CALL_ID_LENGTH):
        raise ArchiveError("会话 meta_data.call_id 非法")
    for key in ("summary", "outcome", "end_reason"):
        value = meta.get(key)
        if value is not None and (not isinstance(value, str) or len(value) > MAX_CALL_TEXT_LENGTH):
            raise ArchiveError(f"会话 meta_data.{key} 非法")
    duration = meta.get("active_duration_ms")
    if duration is not None and not (type(duration) is int and duration >= 0):
        raise ArchiveError("会话 meta_data.active_duration_ms 非法")
    if not meta.get("summary"):
        fallback = content if content is not None else ""
        if not isinstance(fallback, str) or len(fallback) > MAX_CALL_TEXT_LENGTH:
            raise ArchiveError("会话 meta_data.summary 非法")


def _validate_call_session_fields(row: dict[str, Any]) -> str:
    cid = _text(row.get("call_id"), "call_sessions.call_id")
    if len(cid) > MAX_CALL_ID_LENGTH:
        raise ArchiveError("call_sessions.call_id 非法")
    state = row.get("state")
    if state is not None and (not isinstance(state, str) or len(state) > MAX_CALL_TEXT_LENGTH):
        raise ArchiveError("call_sessions.state 非法")
    for key in ("outcome", "end_reason"):
        value = row.get(key)
        if value is not None:
            text = _text(value, f"call_sessions.{key}")
            if len(text) > MAX_CALL_TEXT_LENGTH:
                raise ArchiveError(f"call_sessions.{key} 非法")
    duration = row.get("active_duration_ms")
    if duration is not None and not (type(duration) is int and duration >= 0):
        raise ArchiveError("call_sessions.active_duration_ms 非法")
    return cid


def _inspect_calls(rows: list[dict[str, Any]], owner: str) -> set[str]:
    call_ids: set[str] = set()
    for row in rows:
        _fields(row, _CALL_FIELDS, "call_sessions")
        cid = _validate_call_session_fields(row)
        if cid in call_ids:
            raise ArchiveError("call_sessions 标识重复")
        call_ids.add(cid)
        if row.get("user_id") != owner:
            raise ArchiveError("call_sessions 归属非法")
        _text(row.get("character_id"), "call_sessions.character_id")
        if row.get("state") not in {"ended", "failed", "declined"}:
            raise ArchiveError("call_sessions.state 非法")
        for key in ("requested_at", "connected_at", "disconnected_at", "ended_at", "created_at", "updated_at"):
            if row.get(key) is not None:
                _time(row.get(key), f"call_sessions.{key}")
        if row.get("ended_at") is None and row.get("disconnected_at") is None:
            raise ArchiveError("call_sessions 缺少结束时间")
    return call_ids


def _inspect_maintenance(rows: dict[str, list[dict[str, Any]]], owner: str, call_ids: set[str]) -> None:
    for key, owner_field, identity in (
        ("chat_maintenance", "user_id", "maintenance_id"),
        ("call_maintenance", "user_id", "maintenance_id"),
        ("memory_maintenance", "subject_user_id", "identity"),
    ):
        seen: set[str] = set()
        for row in rows[key]:
            if row.get(owner_field) != owner:
                raise ArchiveError(f"{key} 归属非法")
            ident = _text(row.get(identity), f"{key}.{identity}")
            if ident in seen:
                raise ArchiveError(f"{key} 标识重复")
            seen.add(ident)
        if key == "call_maintenance":
            for row in rows[key]:
                if row.get("call_id") not in call_ids:
                    raise ArchiveError("call_maintenance 引用了不存在的通话")


def _inspect_dynamics(
    post_rows: list[dict[str, Any]],
    comment_rows: list[dict[str, Any]],
    owner: str,
    media_ids: set[str],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    post_ids: set[str] = set()
    posts: dict[str, dict[str, Any]] = {}
    for row in post_rows:
        if "image_refs" not in row:
            row["image_refs"] = None
        _fields(row, _DYNAMIC_POST_FIELDS, "dynamic_posts")
        pid = _text(row.get("id"), "dynamic_posts.id")
        if pid in post_ids:
            raise ArchiveError("dynamic_posts 标识重复")
        post_ids.add(pid)
        posts[pid] = row
        if row.get("owner_user_id") != owner:
            raise ArchiveError("dynamic_posts 归属非法")
        if row.get("visibility") != "private":
            raise ArchiveError("归档动态必须为私密动态")
        if row.get("author_type") not in {"user", "agent", "system"}:
            raise ArchiveError("dynamic_posts.author_type 非法")
        for key in ("author_id", "content", "source_type", "memory_policy", "memory_status", "reply_status", "status"):
            _text(row.get(key, ""), f"dynamic_posts.{key}", allow_empty=(key in {"author_id", "content"}))
        if row.get("source_id") is not None:
            _text(row.get("source_id"), "dynamic_posts.source_id")
        _time(row.get("created_at"), "dynamic_posts.created_at")
        _time(row.get("updated_at"), "dynamic_posts.updated_at")
        refs = row.get("image_refs")
        if refs is not None:
            ref_ids = _parse_materials(refs, "dynamic_posts.image_refs")
            if not all(isinstance(mid, str) and mid in media_ids for mid in ref_ids):
                raise ArchiveError("dynamic_posts 引用了不存在的图片")
    comment_ids: dict[str, dict[str, Any]] = {}
    for row in comment_rows:
        _fields(row, _DYNAMIC_COMMENT_FIELDS, "dynamic_comments")
        cid = _text(row.get("id"), "dynamic_comments.id")
        if cid in comment_ids:
            raise ArchiveError("dynamic_comments 标识重复")
        comment_ids[cid] = row
        if row.get("owner_user_id") != owner:
            raise ArchiveError("dynamic_comments 归属非法")
        if row.get("dynamic_id") not in post_ids:
            raise ArchiveError("dynamic_comments 引用了不存在的动态")
        if row.get("author_type") not in {"user", "agent", "system"}:
            raise ArchiveError("dynamic_comments.author_type 非法")
        for key in ("author_id", "content", "memory_policy", "memory_status", "reply_status", "status"):
            _text(row.get(key, ""), f"dynamic_comments.{key}", allow_empty=(key in {"author_id", "content"}))
        _time(row.get("created_at"), "dynamic_comments.created_at")
        _time(row.get("updated_at"), "dynamic_comments.updated_at")
    for row in comment_rows:
        parent = row.get("parent_comment_id")
        if parent is not None and (parent not in comment_ids or comment_ids[parent].get("dynamic_id") != row.get("dynamic_id")):
            raise ArchiveError("评论父链引用了无效父评论")
    for row in comment_rows:
        seen: set[str] = set()
        cursor: dict[str, Any] | None = row
        while cursor is not None:
            cid = str(cursor["id"])
            if cid in seen:
                raise ArchiveError("评论父链存在环")
            seen.add(cid)
            parent = cursor.get("parent_comment_id")
            cursor = comment_ids.get(parent) if parent else None
            if parent is not None and cursor is None:
                raise ArchiveError("评论父链引用了无效父评论")
    return posts, comment_ids


def _inspect_memory_objects(
    rows: list[dict[str, Any]],
    owner: str,
    posts: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    objects: dict[str, dict[str, Any]] = {}
    for row in rows:
        _fields(row, _OBJECT_FIELDS, "记忆对象")
        ident = _text(row.get("id"), "记忆对象.id")
        if ident in objects:
            raise ArchiveError("记忆对象标识重复")
        objects[ident] = row
        _time(row.get("created_at"), "记忆对象.created_at")
    for obj in objects.values():
        _text(obj.get("kind"), "memory_objects.kind")
        ns = _text(obj.get("source_namespace"), "memory_objects.source_namespace")
        _text(obj.get("source_record_id"), "memory_objects.source_record_id")
        _text(obj.get("owner_character_id"), "memory_objects.owner_character_id")
        _text(obj.get("subject_user_id"), "memory_objects.subject_user_id")
        if obj.get("subject_user_id") != owner:
            raise ArchiveError("记忆对象归属非法")
        if obj.get("visibility") not in _PERSONAL:
            raise ArchiveError("归档不能写入公开或角色私有记忆")
        if obj.get("kind") == "song" or ns in {"song", "song_knowledge"}:
            raise ArchiveError("归档不能写入公共歌曲资料")
        if obj.get("occurred_at") is not None:
            _time(obj.get("occurred_at"), "memory_objects.occurred_at")
        # 原项目归档可能保留指向已不存在轮次的记忆对象（例如旧版迁移或清理后只保留记忆），
        # 上游格式允许这类来源引用；导入只需记忆正文与来源字段，不依赖聊天轮次表。
        if obj.get("kind") == "dynamic_thread":
            if ns != "dynamic_post" or obj.get("source_record_id") not in posts:
                raise ArchiveError("记忆动态对象缺少对应的私密动态")
    refs: set[tuple[Any, Any, Any]] = set()
    for obj in objects.values():
        ref = (obj.get("owner_character_id"), obj.get("source_namespace"), obj.get("source_record_id"))
        if ref in refs:
            raise ArchiveError("记忆对象来源重复")
        refs.add(ref)
    return objects


def _inspect_memory_acceptances(rows: list[dict[str, Any]], objects: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    acceptances: dict[str, dict[str, Any]] = {}
    for row in rows:
        _fields(row, _ACCEPTANCE_FIELDS, "记忆接纳记录")
        ident = _text(row.get("id"), "记忆接纳记录.id")
        if ident in acceptances:
            raise ArchiveError("记忆接纳记录标识重复")
        acceptances[ident] = row
        _time(row.get("created_at"), "记忆接纳记录.created_at")
    for acc in acceptances.values():
        _text(acc.get("owner_character_id"), "memory_acceptances.owner_character_id")
        ns = _text(acc.get("source_namespace"), "memory_acceptances.source_namespace")
        _text(acc.get("source_record_id"), "memory_acceptances.source_record_id")
        _text(acc.get("input_hash"), "memory_acceptances.input_hash")
        _text(acc.get("input_kind"), "memory_acceptances.input_kind")
        obj = objects.get(acc.get("object_id"))
        if obj is None or acc.get("owner_character_id") != obj.get("owner_character_id"):
            raise ArchiveError("记忆接纳记录引用或归属非法")
        if ns in {"song", "song_knowledge"} or acc.get("input_kind") == "song":
            raise ArchiveError("归档不能写入公共歌曲资料")
    # 接纳记录来源可以与对象来源不同：例如帖子线程中的评论，对象来源为帖子 id，接纳来源为评论 id。
    refs: set[tuple[Any, Any, Any]] = set()
    for acc in acceptances.values():
        ref = (acc.get("owner_character_id"), acc.get("source_namespace"), acc.get("source_record_id"))
        if ref in refs:
            raise ArchiveError("记忆接纳记录来源重复")
        refs.add(ref)
    return acceptances


def _validate_materials(row: dict[str, Any]) -> list[Any]:
    materials = _parse_materials(row.get("material_map"), "记忆材料引用")
    text = row["content"]
    previous = -1
    for item in materials:
        if not isinstance(item, dict):
            raise ArchiveError("记忆材料条目非法")
        for key in ("source_namespace", "source_record_id"):
            _text(item.get(key), "记忆材料来源")
        start, end, position = item.get("start"), item.get("end"), item.get("position")
        if (
            not all(type(v) is int for v in (start, end, position))
            or position <= previous or not (0 <= start < end <= len(text))
        ):
            raise ArchiveError("记忆材料范围非法")
        previous = position
    return materials


def _inspect_memories(
    rows: list[dict[str, Any]],
    objects: dict[str, dict[str, Any]],
    acceptances: dict[str, dict[str, Any]],
    posts: dict[str, dict[str, Any]],
    comment_ids: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    contents: dict[str, dict[str, Any]] = {}
    for row in rows:
        _fields(row, _CONTENT_FIELDS, "记忆内容")
        ident = _text(row.get("id"), "记忆内容.id")
        if ident in contents:
            raise ArchiveError("记忆内容标识重复")
        contents[ident] = row
        _time(row.get("created_at"), "记忆内容.created_at")
    positions: set[tuple[Any, Any]] = set()
    for row in contents.values():
        for key in ("object_id", "acceptance_id", "content_kind", "owner_character_id", "subject_user_id", "visibility"):
            _text(row.get(key), f"memories.{key}")
        _text(row.get("content"), "memories.content")
        obj, acc = objects.get(row.get("object_id")), acceptances.get(row.get("acceptance_id"))
        if obj is None or acc is None or acc.get("object_id") != obj.get("id"):
            raise ArchiveError("记忆内容引用了不存在的对象或接纳记录")
        for key in ("owner_character_id", "subject_user_id"):
            if row.get(key) != obj.get(key):
                raise ArchiveError("记忆内容归属与对象不一致")
        if row.get("visibility") not in _PERSONAL:
            raise ArchiveError("记忆内容可见性非法")
        comment_override = obj.get("kind") == "dynamic_thread" and row.get("content_kind") == "comment"
        if row.get("visibility") != obj.get("visibility") and not comment_override:
            raise ArchiveError("记忆内容可见性与对象不一致")
        if not (type(row.get("position")) is int and row["position"] >= 0):
            raise ArchiveError("记忆内容位置非法")
        pos = (row.get("acceptance_id"), row.get("position"))
        if pos in positions:
            raise ArchiveError("记忆内容位置重复")
        positions.add(pos)
        parent = row.get("reply_to_content_id")
        if (row.get("content_kind") == "comment") != (parent is not None):
            raise ArchiveError("记忆回复引用与类型不一致")
        if parent is not None and (parent == row.get("id") or parent not in contents or contents[parent].get("object_id") != obj.get("id")):
            raise ArchiveError("记忆回复引用无效")
        if row.get("occurred_at") is not None:
            _time(row.get("occurred_at"), "memories.occurred_at")
        materials = _validate_materials(row)
        if obj.get("kind") == "dynamic_thread":
            root = obj.get("source_record_id")
            if obj.get("source_namespace") != "dynamic_post" or root not in posts:
                raise ArchiveError("记忆动态对象缺少对应的私密动态")
            if row.get("content_kind") not in {"post", "comment"} or len(materials) != 1:
                raise ArchiveError("动态记忆材料非法")
            material = materials[0]
            namespace = {"post": "dynamic_post", "comment": "dynamic_comment"}[row["content_kind"]]
            if material.get("source_namespace") != namespace or material.get("source_record_id") != acc.get("source_record_id"):
                raise ArchiveError("动态记忆材料来源不一致")
            if row["content_kind"] == "post":
                if acc.get("source_record_id") != root:
                    raise ArchiveError("动态记忆帖子来源不一致")
            else:
                record = comment_ids.get(str(acc.get("source_record_id")))
                if record is None or record.get("dynamic_id") != root:
                    raise ArchiveError("动态记忆评论来源不一致")
                if parent is not None:
                    parent_row = contents.get(parent)
                    parent_materials = parent_row["material_map"] if isinstance(parent_row.get("material_map"), list) else _parse_materials(parent_row.get("material_map"), "记忆材料引用")
                    expected = record.get("parent_comment_id") or root
                    if not parent_materials or parent_materials[0].get("source_record_id") != expected:
                        raise ArchiveError("动态记忆评论父链不一致")
    return contents


def upstream_context(data: dict[str, Any]) -> tuple[str, str]:
    """预览和导入只使用天依的摘要，缺失或为空白时也不借用其他角色的上下文。"""
    contexts = data.get("contexts") or []
    summary = next((row["context_summary"] for row in contexts if row["character_id"] == "luotianyi"), "")
    return str((data.get("profile") or {}).get("description") or ""), summary if summary.strip() else ""


def inspect_upstream_v2(path: Path) -> dict[str, Any]:
    """只读解析并校验原项目完整 v2 个人归档（仅 scope=all）。"""
    documents, digests = _read_upstream(path)
    envelope = _validate_envelope(documents, digests)
    data = envelope["data"]
    rows = envelope["rows"]
    warnings = list(envelope["warnings"])
    media = _inspect_media(rows["media"], digests, warnings)
    conversations = _inspect_conversations(rows["conversations"], envelope["owner"], media["media_ids"])
    _inspect_contexts(rows["contexts"])
    description, summary = upstream_context(data)
    if not summary:
        warnings.insert(0, "归档中没有天依的上下文摘要，导入后摘要将留空。")
    for label, text, limit in (("画像", description, PROFILE_LIMIT), ("摘要", summary, SUMMARY_INPUT_LIMIT)):
        if len(text) > limit:
            warnings.insert(0, f"{label}共 {len(text)} 字，完整原文保存在档案内。"
                            f"用于对话和自动更新的副本初始只取前 {limit} 字。")
    missing = _inspect_rounds(rows["chat_rounds"], envelope["owner"], conversations)
    if missing:
        warnings.insert(0, f"备份中有 {missing} 条消息仅保留在轮次记录中，不会恢复为聊天消息。"
                        "备份中单独保存的记忆仍会导入。")
    call_ids = _inspect_calls(rows["call_sessions"], envelope["owner"])
    _inspect_maintenance(rows, envelope["owner"], call_ids)
    posts, comment_ids = _inspect_dynamics(rows["dynamic_posts"], rows["dynamic_comments"], envelope["owner"], media["media_ids"])
    objects = _inspect_memory_objects(rows["memory_objects"], envelope["owner"], posts)
    acceptances = _inspect_memory_acceptances(rows["memory_acceptances"], objects)
    _inspect_memories(rows["memories"], objects, acceptances, posts, comment_ids)
    counts = {
        "conversations": len(rows["conversations"]),
        "media": len(rows["media"]),
        "dynamic_posts": len(rows["dynamic_posts"]),
        "dynamic_comments": len(rows["dynamic_comments"]),
        "memories": len(rows["memories"]),
        "memory_objects": len(rows["memory_objects"]),
        "call_sessions": len(rows["call_sessions"]),
        "chat_rounds": len(rows["chat_rounds"]),
        "contexts": len(rows["contexts"]),
    }
    return {
        "kind": "upstream",
        "manifest": envelope["manifest"],
        "data": data,
        "path": Path(path),
        "digests": digests,
        "warnings": warnings,
        "counts": counts,
        "media_missing": media["missing"],
    }
