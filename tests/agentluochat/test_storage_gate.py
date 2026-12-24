from __future__ import annotations

import copy
import json
import sqlite3
import threading
from pathlib import Path

import pytest

from agentluo_lite.infrastructure.platform.paths import ProfilePaths
from agentluo_lite.infrastructure.storage import archive as archive_module
from agentluo_lite.infrastructure.storage import archive_support
from agentluo_lite.infrastructure.storage.archive import (
    ArchiveError,
    inspect_lite_backup,
    inspect_upstream_v2,
    package_lite_backup,
    restore_lite_backup_into_profile,
    snapshot_lite_backup,
)
from agentluo_lite.infrastructure.storage.chat_db import ChatDB
from agentluo_lite.infrastructure.storage.memory_db import MemoryConflictError, MemoryDB
from agentluo_lite.infrastructure.storage.upstream_import import _import_calls, import_upstream_into_profile
from tests.agentluochat.test_archive import make_v2_payload, package_v2
from tests.agentluochat.test_storage import _make_v1_chat_db


def _loaded_v2(tmp_path: Path) -> dict:
    payload, files = make_v2_payload()
    return inspect_upstream_v2(package_v2(tmp_path / "full.zip", payload, files))


def _make_profile(tmp_path: Path, name: str = "profile", settings: dict | None = None) -> ProfilePaths:
    profile = ProfilePaths(version=name, directory=tmp_path / name)
    profile.directory.mkdir(parents=True, exist_ok=True)
    ChatDB(profile.chat_db).close()
    MemoryDB(profile.memory_db).close()
    profile.settings_file.write_text(
        json.dumps(settings if settings is not None else {}, ensure_ascii=False), encoding="utf-8",
    )
    return profile


def _db_snapshot(path: Path) -> tuple:
    con = sqlite3.connect(str(path))
    try:
        return (
            con.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name,tbl_name").fetchall(),
            con.execute("SELECT * FROM sentinel").fetchall() if con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='sentinel'"
            ).fetchone() else [],
            con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone(),
            con.execute("PRAGMA user_version").fetchone()[0],
            con.execute("PRAGMA journal_mode").fetchone()[0],
        )
    finally:
        con.close()


# ---------- G1-05: memory import failures must abort ----------


def test_import_memory_db_error_aborts_import_and_preserves_archive(tmp_path, monkeypatch) -> None:
    loaded = _loaded_v2(tmp_path)
    before = copy.deepcopy(loaded)
    profile = ProfilePaths(version="staging", directory=tmp_path / "staging")

    def _fail_write(self, item, chunks, tokenizer):
        raise sqlite3.OperationalError("injected memory db error")

    monkeypatch.setattr(MemoryDB, "write_item", _fail_write)
    with pytest.raises(sqlite3.OperationalError, match="injected memory db error"):
        import_upstream_into_profile(loaded, profile, base_settings={})
    assert loaded == before
    assert not profile.settings_file.exists()


def test_import_memory_conflict_is_fatal(tmp_path, monkeypatch) -> None:
    loaded = _loaded_v2(tmp_path)
    before = copy.deepcopy(loaded)
    profile = ProfilePaths(version="staging", directory=tmp_path / "staging")

    def _conflict(self, item, chunks, tokenizer):
        raise MemoryConflictError("注入冲突")

    monkeypatch.setattr(MemoryDB, "write_item", _conflict)
    with pytest.raises(MemoryConflictError, match="注入冲突"):
        import_upstream_into_profile(loaded, profile, base_settings={})
    assert loaded == before
    assert not profile.settings_file.exists()


def test_import_memory_idempotent_false_is_not_counted(tmp_path, monkeypatch) -> None:
    loaded = _loaded_v2(tmp_path)
    profile = ProfilePaths(version="staging", directory=tmp_path / "staging")
    calls: list[str] = []

    def _duplicate(self, item, chunks, tokenizer):
        calls.append(str(item["source_id"]))
        return "existing-id", False

    monkeypatch.setattr(MemoryDB, "write_item", _duplicate)
    result = import_upstream_into_profile(loaded, profile, base_settings={})
    assert result["memories_imported"] == 0
    assert len(calls) == 3
    assert profile.settings_file.is_file()


# ---------- G1-11: clear verification on restore/import ----------


def test_legacy_restore_clears_verification_only_in_restored_settings(tmp_path, monkeypatch) -> None:
    source = _make_profile(
        tmp_path, "source",
        {
            "schema_version": 1,
            "preferences": {"address": "阿漂"},
            "verification": {"chat": {"ok": True, "message": "verified", "at": "2026-01-01T00:00:00+00:00"}},
        },
    )
    backup = tmp_path / "verified.zip"
    # 旧包保存了来源设备的验证结果，新版导出也会移除这些字段。
    with monkeypatch.context() as patch:
        patch.setattr("agentluo_lite.infrastructure.storage.archive.portable_settings", lambda settings: settings)
        package_lite_backup(snapshot_lite_backup(source), backup)
    original_bytes = backup.read_bytes()
    loaded = inspect_lite_backup(backup)
    original_settings_bytes = loaded["members"]["settings.json"]
    assert loaded["settings"]["verification"]["chat"]["ok"] is True

    dest = ProfilePaths(version="restored", directory=tmp_path / "restored")
    restore_lite_backup_into_profile(loaded, dest)
    restored = json.loads(dest.settings_file.read_text(encoding="utf-8"))
    assert restored["verification"] == {}
    assert restored["preferences"] == {"address": "阿漂"}
    assert backup.read_bytes() == original_bytes
    assert loaded["members"]["settings.json"] == original_settings_bytes


def test_import_upstream_clears_base_settings_verification(tmp_path) -> None:
    loaded = _loaded_v2(tmp_path)
    profile = ProfilePaths(version="staging", directory=tmp_path / "staging")
    base_settings = {
        "schema_version": 1,
        "verification": {"chat": {"ok": True, "message": "verified", "at": "2026-01-01T00:00:00+00:00"}},
    }
    base_before = copy.deepcopy(base_settings)
    result = import_upstream_into_profile(loaded, profile, base_settings=base_settings)
    assert result["settings"]["verification"] == {}
    assert json.loads(profile.settings_file.read_text(encoding="utf-8"))["verification"] == {}
    assert base_settings == base_before


# ---------- G1-13: local v2 structure preflight ----------


def test_local_v2_missing_result_rejected_before_mutation(tmp_path) -> None:
    path = tmp_path / "chat-marked-v2.sqlite"
    _make_v1_chat_db(path)
    con = sqlite3.connect(str(path))
    try:
        con.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
        con.execute("CREATE TABLE sentinel (value TEXT NOT NULL)")
        con.execute("INSERT INTO sentinel(value) VALUES('keep')")
        con.execute("PRAGMA user_version=5")
        con.commit()
    finally:
        con.close()
    before = _db_snapshot(path)
    with pytest.raises(RuntimeError):
        ChatDB(path)
    assert _db_snapshot(path) == before


# ---------- G1-14: archive reference / fallback semantics ----------


def test_round_materials_reject_other_character_same_owner(tmp_path) -> None:
    payload, files = make_v2_payload()
    payload = copy.deepcopy(payload)
    payload["conversations"][0]["character_id"] = "other-character"
    with pytest.raises(ArchiveError):
        inspect_upstream_v2(package_v2(tmp_path / "cross-character.zip", payload, files))


def test_dynamic_comments_accept_child_before_parent(tmp_path) -> None:
    payload, files = make_v2_payload()
    payload = copy.deepcopy(payload)
    parent = payload["dynamic_comments"][0]
    child = {**parent, "id": "comment-2", "parent_comment_id": "comment-1", "content": "子评论"}
    payload["dynamic_comments"] = [child, parent]
    loaded = inspect_upstream_v2(package_v2(tmp_path / "forward-comments.zip", payload, files))
    assert loaded["counts"]["dynamic_comments"] == 2


def test_import_calls_fallbacks_to_conversation_metadata_and_keeps_zero(tmp_path) -> None:
    db = ChatDB(tmp_path / "chat.sqlite")
    try:
        stamp = "2026-01-02T03:04:05+00:00"
        data = {
            "conversations": [
                {"type": "call", "content": "", "meta_data": json.dumps({"call_id": "call-fallback", "summary": "元数据概要", "outcome": "connected", "active_duration_ms": 1500})},
                {"type": "call", "content": "", "meta_data": json.dumps({"call_id": "call-zero", "summary": "零时长概要", "outcome": "connected", "active_duration_ms": 1500})},
                {"type": "call", "content": "", "meta_data": json.dumps({"call_id": "call-session-outcome", "summary": "会话结果概要", "outcome": "connected", "active_duration_ms": 1500})},
            ],
            "call_sessions": [
                {"call_id": "call-fallback", "state": "ended", "outcome": None, "end_reason": "user_hangup", "active_duration_ms": None, "connected_at": stamp, "ended_at": stamp, "created_at": stamp, "updated_at": stamp},
                {"call_id": "call-zero", "state": "failed", "outcome": None, "end_reason": "timeout", "active_duration_ms": 0, "requested_at": stamp, "ended_at": stamp, "created_at": stamp, "updated_at": stamp},
                {"call_id": "call-session-outcome", "state": "declined", "outcome": "declined", "end_reason": None, "active_duration_ms": None, "requested_at": stamp, "ended_at": stamp, "created_at": stamp, "updated_at": stamp},
            ],
        }
        _import_calls(data, db)
        rows = {row["id"]: row for row in db.query("SELECT * FROM call_records")}
        assert rows["call-fallback"]["result"] == "connected"
        assert rows["call-fallback"]["duration_ms"] == 1500
        assert rows["call-zero"]["result"] == "connected"
        assert rows["call-zero"]["duration_ms"] == 0
        assert rows["call-session-outcome"]["result"] == "declined"
        assert rows["call-session-outcome"]["duration_ms"] == 1500
    finally:
        db.close()


# ---------- G2-04: bounded call fields before DB writes ----------


def _call_payload_with(**changes) -> tuple[dict, dict[str, bytes]]:
    payload, files = make_v2_payload()
    payload = copy.deepcopy(payload)
    call_row = next(row for row in payload["conversations"] if row["type"] == "call")
    meta = json.loads(call_row["meta_data"])
    if "session" in changes:
        payload["call_sessions"][0].update(changes["session"])
    if "meta" in changes:
        meta.update(changes["meta"])
    if "call_id_sync" in changes:
        payload["call_sessions"][0]["call_id"] = changes["call_id_sync"]
        meta["call_id"] = changes["call_id_sync"]
    if "content" in changes:
        call_row["content"] = changes["content"]
    call_row["meta_data"] = json.dumps(meta)
    return payload, files


@pytest.mark.parametrize(
    ("changes"),
    [
        {"session": {"call_id": "c" * 257}, "call_id_sync": "c" * 257},
        {"session": {"outcome": "o" * 401}},
        {"session": {"end_reason": "e" * 401}},
        {"session": {"active_duration_ms": -1}},
        {"session": {"active_duration_ms": 1.5}},
        {"session": {"active_duration_ms": True}},
        {"meta": {"call_id": "c" * 257}},
        {"meta": {"summary": "s" * 401}},
        {"meta": {"outcome": "o" * 401}},
        {"meta": {"end_reason": "e" * 401}},
        {"meta": {"active_duration_ms": -1}},
        {"meta": {"active_duration_ms": 1.5}},
        {"meta": {"summary": None}, "content": "s" * 401},
    ],
)
def test_upstream_inspect_rejects_oversized_or_invalid_call_fields(tmp_path, changes) -> None:
    payload, files = _call_payload_with(**changes)
    with pytest.raises(ArchiveError):
        inspect_upstream_v2(package_v2(tmp_path / "bad-call.zip", payload, files))


def test_upstream_inspect_accepts_call_field_boundaries(tmp_path) -> None:
    payload, files = _call_payload_with(
        call_id_sync="c" * 256,
        session={"outcome": "o" * 400, "end_reason": "e" * 400, "active_duration_ms": 0},
        meta={"summary": "s" * 400, "outcome": "o" * 400, "end_reason": "e" * 400, "active_duration_ms": 0},
    )
    loaded = inspect_upstream_v2(package_v2(tmp_path / "boundary-call.zip", payload, files))
    assert loaded["counts"]["call_sessions"] == 1


def test_upstream_inspect_accepts_nullable_call_fields_and_zero_duration(tmp_path) -> None:
    payload, files = _call_payload_with(
        session={"outcome": None, "end_reason": None, "active_duration_ms": None},
        meta={"summary": None, "outcome": None, "end_reason": None, "active_duration_ms": None},
    )
    loaded = inspect_upstream_v2(package_v2(tmp_path / "nullable-call.zip", payload, files))
    assert loaded["counts"]["call_sessions"] == 1


def test_import_rejects_oversized_call_fields_without_materializing(tmp_path) -> None:
    loaded = _loaded_v2(tmp_path)
    loaded["data"]["call_sessions"][0]["outcome"] = "o" * 401
    profile = ProfilePaths(version="staging", directory=tmp_path / "staging")
    with pytest.raises(ArchiveError):
        import_upstream_into_profile(loaded, profile, base_settings={})
    assert not profile.settings_file.exists()
    db = ChatDB(profile.chat_db)
    try:
        assert db.query("SELECT * FROM call_records") == []
    finally:
        db.close()


def test_import_calls_rejects_oversized_conversation_metadata_summary(tmp_path) -> None:
    db = ChatDB(tmp_path / "chat.sqlite")
    try:
        data = {
            "conversations": [
                {
                    "type": "call", "content": "", "meta_data": json.dumps(
                        {"call_id": "call-meta", "summary": "s" * 401, "outcome": "connected"}
                    ),
                },
            ],
            "call_sessions": [],
        }
        with pytest.raises(ArchiveError):
            _import_calls(data, db)
        assert db.query("SELECT * FROM call_records") == []
    finally:
        db.close()


# ---------- G1-16/06: packaging bounds, cleanup, unique temps ----------


@pytest.mark.parametrize("cap_name,cap_value", [("MAX_ENTRIES", 2), ("MAX_ENTRY_BYTES", 128)])
def test_package_rejects_unreadable_artifact_and_preserves_previous_target(tmp_path, monkeypatch, cap_name, cap_value) -> None:
    source = _make_profile(tmp_path, "package-source")
    out = tmp_path / "out"
    target = out / "backup.zip"
    package_lite_backup(snapshot_lite_backup(source), target)
    good_bytes = target.read_bytes()
    bad_snapshot = snapshot_lite_backup(source)
    with monkeypatch.context() as m:
        m.setattr(archive_support, cap_name, cap_value)
        with pytest.raises(ArchiveError):
            package_lite_backup(bad_snapshot, target)
    assert target.read_bytes() == good_bytes
    assert not bad_snapshot["tmp_dir"].exists()
    assert sorted(p.name for p in out.iterdir()) == ["backup.zip"]
    assert inspect_lite_backup(target)["manifest"]["format"] == "agentluo-lite-backup"


def test_package_cleans_temp_and_snapshot_on_base_exception(tmp_path, monkeypatch) -> None:
    source = _make_profile(tmp_path, "base-exc-source")
    out = tmp_path / "out"
    target = out / "backup.zip"
    snap = snapshot_lite_backup(source)

    def _interrupt(source_path, target_path) -> None:
        raise KeyboardInterrupt("stop during replace")

    monkeypatch.setattr(archive_module.os, "replace", _interrupt)
    with pytest.raises(KeyboardInterrupt):
        package_lite_backup(snap, target)
    assert not snap["tmp_dir"].exists()
    assert not target.exists()
    assert list(out.iterdir()) == []


def test_concurrent_package_uses_unique_same_directory_temps(tmp_path, monkeypatch) -> None:
    source = _make_profile(tmp_path, "concurrent-source")
    out = tmp_path / "out"
    target = out / "backup.zip"
    snapshots = [snapshot_lite_backup(source), snapshot_lite_backup(source)]
    seen: list[Path] = []
    barrier = threading.Barrier(2)
    real_inspect = archive_module.inspect_lite_backup

    def _synced(path: Path) -> dict:
        seen.append(Path(path))
        barrier.wait(timeout=8)
        return real_inspect(path)

    monkeypatch.setattr(archive_module, "inspect_lite_backup", _synced)
    errors: list[BaseException] = []

    def _run(snapshot: dict) -> None:
        try:
            package_lite_backup(snapshot, target)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_run, args=(snapshot,)) for snapshot in snapshots]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
        assert not thread.is_alive()
        assert thread.ident is not None
    assert errors == []
    assert len(seen) == 2 and len(set(seen)) == 2
    assert all(path.parent == out for path in seen)
    assert sorted(p.name for p in out.iterdir()) == ["backup.zip"]
    assert real_inspect(target)["manifest"]["format"] == "agentluo-lite-backup"
    assert all(not snapshot["tmp_dir"].exists() for snapshot in snapshots)
