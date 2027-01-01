"""把已校验的原项目 v2 归档写入新的 Lite 档案目录。"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any, BinaryIO

from agentluo_lite.infrastructure.platform.paths import ProfilePaths, write_json_atomic
from agentluo_lite.infrastructure.storage.archive_support import (
    ArchiveError,
    _guess_ext,
    _hash_member,
    _load_meta,
    _normalize_ts,
    _parse_materials,
    _scan_members,
    import_preferences,
)
from agentluo_lite.infrastructure.storage.chat_db import ChatDB
from agentluo_lite.infrastructure.storage.chunks import split_content, tokenize
from agentluo_lite.infrastructure.storage.memory_db import MemoryDB
from agentluo_lite.infrastructure.storage.upstream_archive import (
    _PERSONAL,
    _validate_call_metadata,
    _validate_call_session_fields,
    upstream_context,
)
from agentluo_lite.infrastructure.textutil import PROFILE_LIMIT, SUMMARY_INPUT_LIMIT
from agentluo_lite.infrastructure.timeutil import now_iso


def _build_import_settings(data: dict[str, Any], base_settings: dict[str, Any]) -> dict[str, Any]:
    profile_meta = data.get("profile") or {}
    raw_prefs = profile_meta.get("preferences") or {}
    if isinstance(raw_prefs, str):
        raw_prefs = json.loads(raw_prefs)
    prefs = raw_prefs if isinstance(raw_prefs, dict) else {}
    settings = json.loads(json.dumps(base_settings, ensure_ascii=False))
    settings["verification"] = {}
    # 原项目有效偏好：称呼/表达习惯映射为本地字段；关系缺失留空
    settings["preferences"] = import_preferences(prefs)
    settings["memory"] = {"recall_enabled": False}
    settings["tts"] = {**settings.get("tts", {}), "consent": False}
    return settings


def _stage_media(archive: dict[str, Any], directory: Path) -> dict[str, Path]:
    """边复制边复核，所有摘要一致后才把暂存文件移入候选档案。"""
    files: dict[str, Path] = {}
    expected = archive["digests"]

    def copy(name: str, handle: BinaryIO, size: int) -> str:
        if name not in expected:
            raise ArchiveError("归档内容在校验后发生变化，请重新预览")
        if name in {"data.json", "manifest.json"}:
            return _hash_member(handle, size)
        path = directory / str(len(files))
        try:
            with path.open("xb") as target:
                checksum = _hash_member(handle, size, target)
        except OSError as exc:
            raise ArchiveError("无法暂存媒体，请检查读取权限与剩余磁盘空间") from exc
        files[name] = path
        return checksum

    digests, _ = _scan_members(archive["path"], upstream=True, read=copy)
    if digests != expected:
        raise ArchiveError("归档内容在校验后发生变化，请重新预览")
    return files


def _import_media(data: dict[str, Any], members: dict[str, Path], profile: ProfilePaths, chat: ChatDB) -> dict[str, str]:
    # ---------- 媒体原件（保持原字节；缺失媒体保留占位） ----------
    media_id_map: dict[str, str] = {}
    for row in data.get("media") or []:
        mid = str(row["id"])
        media_id_map[mid] = mid
        if row.get("path") is None:
            chat.insert(
                "media",
                {
                    "id": mid, "kind": row["kind"], "mime_type": row["mime_type"], "rel_path": "",
                    "sha256": "", "size_bytes": 0, "width": None, "height": None, "duration_ms": row.get("duration_ms"),
                    "original_name": None, "status": "missing", "created_at": now_iso(),
                },
            )
            continue
        source = members[row["path"]]
        ext = _guess_ext(row["mime_type"], "bin")
        rel_path = f"media/{mid}/content.{ext}"
        folder = profile.directory / "media" / mid
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"content.{ext}"
        if target.exists():
            raise ArchiveError("媒体文件路径重复")
        source.replace(target)
        chat.insert(
            "media",
            {
                "id": mid, "kind": row["kind"], "mime_type": row["mime_type"], "rel_path": rel_path,
                "sha256": row["sha256"], "size_bytes": target.stat().st_size, "width": None, "height": None,
                "duration_ms": row.get("duration_ms"), "original_name": None, "status": "available",
                "created_at": now_iso(),
            },
        )
    return media_id_map


def _import_messages(data: dict[str, Any], chat: ChatDB, media_id_map: dict[str, str]) -> None:
    # ---------- 旧消息（只读；通话会话转入 call_records） ----------
    for row in data.get("conversations") or []:
        conv_type = str(row.get("type") or "text")
        if conv_type == "call":
            continue
        meta = _load_meta(row.get("meta_data"))
        mid = meta.get("media_id") if isinstance(meta.get("media_id"), str) else None
        if mid and mid not in media_id_map:
            mid = None
        kind = {"text": "text", "image": "image", "audio": "voice", "voice": "voice", "sing": "sing", "music": "sing"}.get(conv_type, "text")
        content = str(row.get("content") or "")
        if kind == "image" and not content.strip():
            content = "[图片]"
        if kind == "voice" and not content.strip():
            content = "[语音消息]"
        chat.insert(
            "messages",
            {
                "id": str(row["uuid"]), "role": "user" if row["source"] == "user" else "assistant", "kind": kind,
                "content": content, "model_content": content, "media_id": mid, "round_id": None,
                "segment_index": None, "tone": meta.get("tone"), "expression": meta.get("expression"),
                "status": "displayed", "read_only": 1, "history_only": 0,
                "meta_json": json.dumps({**meta, "imported": True}, ensure_ascii=False),
                "created_at": _normalize_ts(row["timestamp"]),
            },
        )


def _import_context(data: dict[str, Any], chat: ChatDB) -> None:
    # 正本随 chat.sqlite 备份。自动维护只更新下方两张工作表。
    description, summary = upstream_context(data)
    if summary:
        chat.set_kv("upstream.summary", summary)
        chat.execute(
            "UPDATE context_state SET summary=?, summary_version=1, summary_covered_seq=0, updated_at=? WHERE id=1",
            (summary[:SUMMARY_INPUT_LIMIT], now_iso()),
        )
    if description:
        chat.set_kv("upstream.profile", description)
        chat.execute(
            "UPDATE user_profile SET description=?, version=1, updated_at=? WHERE id=1",
            (description[:PROFILE_LIMIT], now_iso()),
        )


def _import_dynamics(data: dict[str, Any], chat: ChatDB) -> None:
    # ---------- 旧动态与评论：只读、已读、不重新触发回复或记忆写入 ----------
    kept_posts: set[str] = set()
    for row in data.get("dynamic_posts") or []:
        if row.get("status") == "deleted":
            continue
        kept_posts.add(str(row["id"]))
        image_refs = row.get("image_refs")
        parsed_refs = _parse_materials(image_refs, "动态图片") if image_refs is not None else []
        chat.insert(
            "dynamic_posts",
            {
                "id": str(row["id"]), "author_type": str(row.get("author_type") or "user"), "author_id": str(row.get("author_id") or ""),
                "visibility": "private", "content": str(row.get("content") or ""), "source_type": str(row.get("source_type") or "user_post"),
                "image_refs": json.dumps([str(x) for x in parsed_refs], ensure_ascii=False),
                "source_id": row.get("source_id"), "allow_comment": 1 if row.get("allow_comment", True) else 0,
                "memory_status": "not_applicable", "reply_status": "ignored", "status": "published", "read_only": 1,
                "created_at": _normalize_ts(row.get("created_at")), "updated_at": _normalize_ts(row.get("updated_at") or row.get("created_at")),
            },
        )
    for row in data.get("dynamic_comments") or []:
        if row.get("status") == "deleted" or str(row.get("dynamic_id")) not in kept_posts:
            continue
        chat.insert(
            "dynamic_comments",
            {
                "id": str(row["id"]), "dynamic_id": str(row["dynamic_id"]), "author_type": str(row.get("author_type") or "user"),
                "author_id": str(row.get("author_id") or ""), "parent_comment_id": row.get("parent_comment_id"),
                "content": str(row.get("content") or ""), "source_id": None, "memory_status": "not_applicable",
                "reply_status": "ignored", "status": "published", "read_only": 1,
                "created_at": _normalize_ts(row.get("created_at")), "updated_at": _normalize_ts(row.get("updated_at") or row.get("created_at")),
            },
        )
    chat.execute("UPDATE dynamic_read_state SET last_read_at=? WHERE id=1", (now_iso(),))


def _collect_call_summaries(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    # 旧通话记录：概要保存在 type=call 的旧会话 meta_data 中
    call_summaries: dict[str, dict[str, Any]] = {}
    for row in data.get("conversations") or []:
        if row.get("type") != "call":
            continue
        meta = _load_meta(row.get("meta_data"))
        _validate_call_metadata(meta, row.get("content"))
        cid = meta.get("call_id")
        if isinstance(cid, str) and cid:
            call_summaries[cid] = {
                "summary": str(meta.get("summary") or row.get("content") or ""),
                "outcome": meta.get("outcome"),
                "end_reason": meta.get("end_reason"),
                "active_duration_ms": meta.get("active_duration_ms"),
            }
    return call_summaries


def _first_text(source: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _duration_ms(row: dict[str, Any], info: dict[str, Any]) -> int:
    value = row.get("active_duration_ms")
    if value is not None:
        return int(value)
    value = info.get("active_duration_ms")
    if value is not None:
        return int(value)
    return 0


def _validate_import_calls_data(data: dict[str, Any]) -> None:
    _collect_call_summaries(data)
    for row in data.get("call_sessions") or []:
        if not isinstance(row, dict):
            raise ArchiveError("call_sessions 记录非法")
        _validate_call_session_fields(row)


def _import_calls(data: dict[str, Any], chat: ChatDB) -> None:
    # ---------- 已结束通话（只读概要，不创建任何实时通话入口） ----------
    call_summaries = _collect_call_summaries(data)
    inserted_calls: set[str] = set()
    for row in data.get("call_sessions") or []:
        if not isinstance(row, dict):
            raise ArchiveError("call_sessions 记录非法")
        cid = _validate_call_session_fields(row)
        info = call_summaries.get(cid, {})
        summary = str(info.get("summary") or "")
        if not summary and call_summaries.get(cid) is None:
            summary = str(row.get("outcome") or "")
        result = (
            _first_text(row, ("outcome",))
            or _first_text(info, ("outcome",))
            or _first_text(row, ("state", "end_reason"))
        )
        started = row.get("connected_at") or row.get("requested_at") or row.get("created_at")
        ended = row.get("ended_at") or row.get("disconnected_at") or row.get("updated_at")
        chat.insert(
            "call_records",
            {
                "id": cid, "started_at": _normalize_ts(started), "ended_at": _normalize_ts(ended),
                "duration_ms": _duration_ms(row, info), "summary": summary,
                "result": result, "read_only": 1, "created_at": now_iso(),
            },
        )
        inserted_calls.add(cid)
    for cid, info in call_summaries.items():
        if cid in inserted_calls:
            continue
        result = _first_text(info, ("outcome",))
        chat.insert(
            "call_records",
            {
                "id": cid, "started_at": "", "ended_at": "",
                "duration_ms": _duration_ms({}, info), "summary": str(info.get("summary") or ""),
                "result": result, "read_only": 1, "created_at": now_iso(),
            },
        )


def _speaker_of(row: dict[str, Any]) -> str | None:
    kind = str(row.get("content_kind") or "")
    if kind in {"user_turn", "user_message"} or kind.startswith("user"):
        return "user"
    if kind in {"character_turn", "agent_turn"} or kind.startswith("character") or kind.startswith("agent"):
        return "character"
    return None


def _store_imported_memory(
    memory_db: MemoryDB, kind: str, source_type: str, source_id: str, content: str,
    speaker: str | None, occurred: Any, meta: dict[str, Any],
) -> bool:
    if not content.strip():
        return False
    _, created = memory_db.write_item(
        {
            "kind": kind, "source_type": source_type, "source_id": source_id, "content": content,
            "speaker": speaker, "title": None, "occurred_at": _normalize_ts(occurred),
            "history_only": False, "read_only": True, "meta": meta,
        },
        split_content(content),
        tokenize,
    )
    return bool(created)


def _import_dynamic_thread_object(
    memory_db: MemoryDB, obj_id: str, obj: dict[str, Any], rows: list[dict[str, Any]],
    post_author: dict[str, str], comment_author: dict[str, str],
) -> int:
    root = str(obj.get("source_record_id") or "")
    imported = 0
    for row in rows:
        materials = row["material_map"] if isinstance(row.get("material_map"), list) else _parse_materials(row.get("material_map"), "记忆材料引用")
        material = materials[0]
        namespace = str(material["source_namespace"])
        source_id = str(material["source_record_id"])
        speaker = post_author.get(source_id) if namespace == "dynamic_post" else comment_author.get(source_id)
        kind = "dynamic_post" if namespace == "dynamic_post" else "dynamic_comment"
        meta = {"imported": True, "upstream_object_id": obj_id, "dynamic_id": root}
        occurred = obj.get("occurred_at") or row.get("occurred_at") or row.get("created_at")
        if _store_imported_memory(memory_db, kind, namespace, source_id, str(row.get("content") or ""), speaker, occurred, meta):
            imported += 1
    return imported


def _import_regular_object(memory_db: MemoryDB, obj_id: str, obj: dict[str, Any], rows: list[dict[str, Any]]) -> int:
    source_type = str(obj.get("source_namespace") or "imported")
    source_id = str(obj.get("source_record_id") or obj_id)
    if source_type in {"song", "song_knowledge"}:
        return 0
    kind_obj = str(obj.get("kind") or "")
    parts: list[str] = []
    for row in rows:
        text = str(row.get("content") or "").strip()
        if not text:
            continue
        speaker = _speaker_of(row)
        if speaker == "user":
            text = f"用户：{text}"
        elif speaker == "character":
            text = f"天依：{text}"
        parts.append(text)
    content = "\n".join(parts)
    if not content:
        return 0
    if kind_obj in {"chat_round", "chat", "conversation"}:
        kind = "chat"
    elif kind_obj in {"call", "call_session", "call_summary"} or source_type in {"call", "call_summary"}:
        kind = "call"
    else:
        kind = kind_obj or "imported"
    speaker = _speaker_of(rows[0])
    meta = {"imported": True, "upstream_object_id": obj_id, "upstream_kind": kind_obj}
    if source_type == "chat_round":
        meta["round_id"] = source_id
    occurred = obj.get("occurred_at") or rows[0].get("occurred_at") or obj.get("created_at")
    if _store_imported_memory(memory_db, kind, source_type, source_id, content, speaker, occurred, meta):
        return 1
    return 0


def _import_memories(data: dict[str, Any], memory_db: MemoryDB) -> int:
    # ---------- 记忆正本（不调用模型；不写向量） ----------
    objects = {str(r["id"]): r for r in (data.get("memory_objects") or [])}
    by_object: dict[str, list[dict[str, Any]]] = {}
    for row in data.get("memories") or []:
        by_object.setdefault(str(row.get("object_id")), []).append(row)
    post_author = {str(r["id"]): str(r.get("author_type") or "user") for r in (data.get("dynamic_posts") or [])}
    comment_author = {str(r["id"]): str(r.get("author_type") or "user") for r in (data.get("dynamic_comments") or [])}
    imported_memories = 0
    for obj_id, obj in objects.items():
        rows = sorted(by_object.get(obj_id, []), key=lambda r: (int(r.get("position") or 0), str(r.get("created_at") or "")))
        if not rows:
            continue
        kind_obj = str(obj.get("kind") or "")
        if obj.get("visibility") not in _PERSONAL or kind_obj in {"song", "song_knowledge"}:
            continue
        if kind_obj == "dynamic_thread":
            imported_memories += _import_dynamic_thread_object(memory_db, obj_id, obj, rows, post_author, comment_author)
        else:
            imported_memories += _import_regular_object(memory_db, obj_id, obj, rows)
    return imported_memories


def import_upstream_into_profile(archive: dict[str, Any], profile: ProfilePaths, *, base_settings: dict[str, Any]) -> dict[str, Any]:
    """把已校验的原项目 v2 归档写入一个新的空档案目录；不调用任何模型。"""
    data = archive["data"]
    _validate_import_calls_data(data)
    chat: ChatDB | None = None
    memory_db: MemoryDB | None = None
    try:
        chat = ChatDB(profile.chat_db)
        memory_db = MemoryDB(profile.memory_db)
        settings = _build_import_settings(data, base_settings)
        with chat.transaction():
            with tempfile.TemporaryDirectory(dir=profile.directory) as staging:
                media_id_map = _import_media(data, _stage_media(archive, Path(staging)), profile, chat)
            _import_messages(data, chat, media_id_map)
            _import_context(data, chat)
            _import_dynamics(data, chat)
            _import_calls(data, chat)
            chat.close_import()
            chat.set_meta("imported_from_upstream", "1")
            chat.set_meta("imported_at", now_iso())
        imported_memories = _import_memories(data, memory_db)
        write_json_atomic(profile.settings_file, settings)
        return {"profile_version": profile.version, "settings": settings, "memories_imported": imported_memories, "counts": archive["counts"]}
    finally:
        try:
            if chat is not None:
                chat.close()
        finally:
            if memory_db is not None:
                memory_db.close()
