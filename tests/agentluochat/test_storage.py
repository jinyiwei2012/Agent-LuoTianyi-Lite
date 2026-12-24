from __future__ import annotations

import hashlib
import json
import sqlite3
import zipfile
from pathlib import Path

import pytest

from agentluo_lite.infrastructure.platform.paths import ProfilePaths
from agentluo_lite.infrastructure.storage.archive import (
    ArchiveError,
    CHAT_SCHEMA_VERSION,
    LITE_BACKUP_FORMAT,
    LITE_BACKUP_VERSION,
    MEMORY_SCHEMA_VERSION,
    inspect_lite_backup,
    restore_lite_backup_into_profile,
)
from agentluo_lite.infrastructure.storage.chat_db import ChatDB, SCHEMA as CHAT_SCHEMA
from agentluo_lite.infrastructure.storage.memory_db import MemoryDB
from agentluo_lite.infrastructure.storage.upstream_import import _import_calls


class _BaseException(BaseException):
    pass


def _open(kind: str, path: Path):
    if kind == "chat":
        return ChatDB(path)
    return MemoryDB(path)


def _expected_version(kind: str) -> int:
    return CHAT_SCHEMA_VERSION if kind == "chat" else MEMORY_SCHEMA_VERSION


STORE_KINDS = ["chat", "memory"]


@pytest.fixture(params=STORE_KINDS)
def store(request, tmp_path):
    db = _open(request.param, tmp_path / f"{request.param}.sqlite")
    try:
        yield request.param, db
    finally:
        db.close()


def test_shared_sqlite_store_base_and_pragmas(store) -> None:
    from agentluo_lite.infrastructure.storage.sqlite_store import SQLiteStore

    kind, db = store
    assert isinstance(db, SQLiteStore)
    assert db.scalar("PRAGMA journal_mode") == "wal"
    assert db.scalar("PRAGMA synchronous") == 1
    assert db.scalar("PRAGMA foreign_keys") == 1
    assert db.scalar("PRAGMA busy_timeout") == 5000
    assert db.get_meta("schema_version") == str(_expected_version(kind))
    # 基础类统一提供的查询与 meta 读写
    db.set_meta("probe", "值")
    assert db.get_meta("probe") == "值"
    assert db.get_meta("missing", "默认") == "默认"
    assert db.query_one("SELECT value FROM meta WHERE key=?", ("probe",)) == {"value": "值"}
    assert db.query_one("SELECT value FROM meta WHERE key=?", ("missing",)) is None
    assert db.query("SELECT value FROM meta WHERE key=?", ("probe",)) == [{"value": "值"}]
    assert db.scalar("SELECT value FROM meta WHERE key=?", ("probe",)) == "值"
    assert db.scalar("SELECT NULL", (), "回退") == "回退"
    assert db.scalar("SELECT 1 WHERE 0", (), "回退") == "回退"
    assert db.scalar("SELECT 7") == 7


@pytest.mark.parametrize("exc_type", [RuntimeError, _BaseException])
def test_transaction_rolls_back_exception_and_base_exception(store, exc_type) -> None:
    _kind, db = store
    with pytest.raises(exc_type):
        with db.transaction():
            db.set_meta("rolled_back", "1")
            raise exc_type("boom")
    assert db.get_meta("rolled_back", "missing") == "missing"
    with db.transaction():
        db.set_meta("committed", "1")
    assert db.get_meta("committed") == "1"


def test_nested_swallowed_inner_exception_commits_with_outer(store) -> None:
    _kind, db = store
    with db.transaction():
        db.set_meta("outer", "1")
        with pytest.raises(RuntimeError):
            with db.transaction():
                db.set_meta("inner", "1")
                raise RuntimeError("inner failure")
        db.set_meta("after", "1")
    assert db.get_meta("outer") == "1"
    assert db.get_meta("inner") == "1"
    assert db.get_meta("after") == "1"
    # 嵌套结束后深度清零，后续事务可正常开启与回滚
    with pytest.raises(RuntimeError):
        with db.transaction():
            db.set_meta("next", "1")
            raise RuntimeError("next failure")
    assert db.get_meta("next", "missing") == "missing"


def test_nested_uncaught_exception_rolls_back_outer(store) -> None:
    _kind, db = store
    with pytest.raises(ValueError):
        with db.transaction():
            db.set_meta("outer", "1")
            with db.transaction():
                db.set_meta("inner", "1")
                raise ValueError("deep failure")
    assert db.get_meta("outer", "missing") == "missing"
    assert db.get_meta("inner", "missing") == "missing"
    with db.transaction():
        db.set_meta("recovered", "1")
    assert db.get_meta("recovered") == "1"


def test_foreign_key_enforcement(store) -> None:
    kind, db = store
    if kind == "chat":
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO dynamic_comments(id,dynamic_id,author_type,author_id,content,created_at,updated_at) "
                "VALUES('c','missing-post','user','','x','t','t')"
            )
    else:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO memory_chunks(id,memory_id,position,chunk_text,created_at) VALUES('c','missing-item',0,'x','t')"
            )


@pytest.mark.parametrize("kind", STORE_KINDS)
def test_schema_version_rejected_when_newer(tmp_path, kind) -> None:
    path = tmp_path / f"{kind}.sqlite"
    db = _open(kind, path)
    db.close()
    con = sqlite3.connect(str(path))
    try:
        con.execute("UPDATE meta SET value=? WHERE key='schema_version'", (str(_expected_version(kind) + 1),))
        con.commit()
    finally:
        con.close()
    with pytest.raises(RuntimeError) as excinfo:
        _open(kind, path)
    label = "聊天" if kind == "chat" else "记忆"
    assert f"{label}数据库版本" in str(excinfo.value)


@pytest.mark.parametrize("kind", STORE_KINDS)
def test_older_schema_version_is_initialized(tmp_path, kind) -> None:
    path = tmp_path / f"{kind}.sqlite"
    db = _open(kind, path)
    db.close()
    con = sqlite3.connect(str(path))
    try:
        con.execute("UPDATE meta SET value='0' WHERE key='schema_version'")
        con.commit()
    finally:
        con.close()
    upgraded = _open(kind, path)
    try:
        assert upgraded.get_meta("schema_version") == str(_expected_version(kind))
    finally:
        upgraded.close()


def test_close_is_idempotent(store) -> None:
    _kind, db = store
    db.close()
    db.close()
    with pytest.raises(sqlite3.ProgrammingError):
        db.execute("SELECT 1")


def test_chat_call_records_page_order_fields_and_bounds(tmp_path) -> None:
    db = ChatDB(tmp_path / "chat.sqlite")
    try:
        rows = [
            {"id": "call-a", "started_at": "2026-01-02T00:00:00+00:00", "ended_at": "2026-01-02T00:01:00+00:00", "duration_ms": 1000, "summary": "A", "result": "connected", "read_only": 1, "created_at": "2026-01-02T00:02:00+00:00"},
            {"id": "call-b", "started_at": "2026-01-02T00:00:00+00:00", "ended_at": None, "duration_ms": 0, "summary": "", "read_only": 0, "created_at": "2026-01-02T00:03:00+00:00"},
            {"id": "call-c", "started_at": "2026-01-03T00:00:00+00:00", "ended_at": "2026-01-03T00:02:00+00:00", "duration_ms": 2000, "summary": "C", "result": "ended", "read_only": 1, "created_at": "2026-01-03T00:03:00+00:00"},
            {"id": "call-d", "started_at": None, "ended_at": None, "duration_ms": 0, "summary": "", "read_only": 1, "created_at": "2026-01-01T00:00:00+00:00"},
            {"id": "call-e", "started_at": "2026-01-01T00:00:00+00:00", "ended_at": "2026-01-01T00:00:30+00:00", "duration_ms": 30, "summary": "E", "result": "failed", "read_only": 1, "created_at": "2026-01-01T00:01:00+00:00"},
        ]
        for row in rows:
            db.insert("call_records", row)

        expected_keys = {"id", "started_at", "ended_at", "duration_ms", "summary", "result", "read_only", "created_at"}
        first = db.call_records_page(offset=0, limit=2)
        assert first["total"] == 5 and first["has_more"] is True
        assert [r["id"] for r in first["records"]] == ["call-c", "call-b"]
        assert all(set(r) == expected_keys for r in first["records"])
        assert first["records"][0]["summary"] == "C" and first["records"][0]["result"] == "ended"
        assert first["records"][0]["read_only"] == 1
        assert first["records"][1]["result"] == ""

        second = db.call_records_page(offset=2, limit=2)
        assert [r["id"] for r in second["records"]] == ["call-a", "call-e"]
        assert second["has_more"] is True
        assert second["records"][0]["ended_at"] == "2026-01-02T00:01:00+00:00"

        third = db.call_records_page(offset=4, limit=2)
        assert [r["id"] for r in third["records"]] == ["call-d"]
        assert third["has_more"] is False
        assert third["records"][0]["started_at"] is None and third["records"][0]["ended_at"] is None

        beyond = db.call_records_page(offset=99, limit=10)
        assert beyond == {"records": [], "has_more": False, "total": 5}

        bounded_offset = db.call_records_page(offset=-5, limit=0)
        assert [r["id"] for r in bounded_offset["records"]] == ["call-c"]
        assert bounded_offset["has_more"] is True
        bounded_limit = db.call_records_page(limit=10**6)
        assert len(bounded_limit["records"]) == 5 and bounded_limit["has_more"] is False
        default_page = db.call_records_page()
        assert default_page["total"] == 5 and len(default_page["records"]) == 5
    finally:
        db.close()


def test_chat_call_records_page_empty(tmp_path) -> None:
    db = ChatDB(tmp_path / "chat.sqlite")
    try:
        assert db.call_records_page() == {"records": [], "has_more": False, "total": 0}
    finally:
        db.close()


def _make_v1_chat_db(path: Path) -> None:
    v1_schema = CHAT_SCHEMA.replace("    result TEXT NOT NULL DEFAULT '',\n", "")
    con = sqlite3.connect(str(path))
    try:
        con.executescript(v1_schema)
        con.execute("INSERT INTO meta(key,value) VALUES('schema_version','1')")
        con.execute(
            "INSERT INTO call_records(id,started_at,ended_at,duration_ms,summary,read_only,created_at) "
            "VALUES('old-call','2025-01-01T00:00:00+00:00','2025-01-01T00:01:00+00:00',1000,'旧概要',1,'2025-01-01T00:02:00+00:00')"
        )
        con.commit()
    finally:
        con.close()


def _lite_zip(path: Path, chat_bytes: bytes, memory_bytes: bytes, *, chat_schema: int, memory_schema: int = MEMORY_SCHEMA_VERSION) -> Path:
    members = {"chat.sqlite": chat_bytes, "memory.sqlite": memory_bytes, "settings.json": b"{}"}
    manifest = {
        "format": LITE_BACKUP_FORMAT, "version": LITE_BACKUP_VERSION, "created_at": "2026-01-01T00:00:00+00:00",
        "profile_version": "pv", "chat_schema": chat_schema, "memory_schema": memory_schema,
        "files": {name: hashlib.sha256(blob).hexdigest() for name, blob in members.items()},
        "sizes": {name: len(blob) for name, blob in members.items()},
    }
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
        for name, blob in members.items():
            archive.writestr(name, blob)
    return path


def _memory_db_bytes(tmp_path: Path) -> bytes:
    path = tmp_path / "memory-source.sqlite"
    db = MemoryDB(path)
    db.close()
    return path.read_bytes()


def test_chat_v1_profile_migrates_to_v2_with_backup(tmp_path) -> None:
    path = tmp_path / "chat.sqlite"
    _make_v1_chat_db(path)
    db = ChatDB(path)
    try:
        assert db.get_meta("schema_version") == "2"
        db.insert(
            "call_records",
            {
                "id": "new-call", "started_at": "2026-01-01T00:00:00+00:00", "ended_at": None,
                "duration_ms": 0, "summary": "新概要", "result": "connected", "read_only": 1,
                "created_at": "2026-01-01T00:00:01+00:00",
            },
        )
        rows = {row["id"]: row for row in db.call_records_page()["records"]}
        assert rows["old-call"]["result"] == "" and rows["old-call"]["summary"] == "旧概要"
        assert rows["new-call"]["result"] == "connected"
        assert rows["old-call"]["started_at"] == "2025-01-01T00:00:00+00:00"
    finally:
        db.close()
    backup = path.with_name(path.name + ".v1.bak")
    assert backup.is_file()
    con = sqlite3.connect(str(backup))
    try:
        version = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
        columns = {row[1] for row in con.execute("PRAGMA table_info(call_records)").fetchall()}
        old = con.execute("SELECT summary FROM call_records WHERE id='old-call'").fetchone()
    finally:
        con.close()
    assert version == "1" and "result" not in columns and old[0] == "旧概要"
    assert not path.with_name(path.name + ".v1.bak.tmp").exists()


def test_chat_v1_migration_rolls_back_on_injected_failure(tmp_path, monkeypatch) -> None:
    path = tmp_path / "chat.sqlite"
    _make_v1_chat_db(path)

    def _fail(self, version: int) -> None:
        raise RuntimeError("injected migration failure")

    monkeypatch.setattr(ChatDB, "_write_schema_version", _fail)
    with pytest.raises(RuntimeError, match="injected migration failure"):
        ChatDB(path)
    con = sqlite3.connect(str(path))
    try:
        version = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
        columns = {row[1] for row in con.execute("PRAGMA table_info(call_records)").fetchall()}
        old = con.execute("SELECT summary FROM call_records WHERE id='old-call'").fetchone()
    finally:
        con.close()
    assert version == "1" and "result" not in columns and old[0] == "旧概要"
    backup = path.with_name(path.name + ".v1.bak")
    assert backup.is_file()
    con = sqlite3.connect(str(backup))
    try:
        assert con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "1"
    finally:
        con.close()
    # 失败后仍保持真实 v1 结构，修复故障后可再次迁移
    monkeypatch.undo()
    db = ChatDB(path)
    try:
        assert db.get_meta("schema_version") == "2"
        assert db.query_one("SELECT result FROM call_records WHERE id='old-call'") == {"result": ""}
    finally:
        db.close()


def test_chat_migration_failure_closes_connection(tmp_path, monkeypatch) -> None:
    path = tmp_path / "chat.sqlite"
    _make_v1_chat_db(path)

    def _fail(self, version: int) -> None:
        raise RuntimeError("injected migration failure")

    monkeypatch.setattr(ChatDB, "_write_schema_version", _fail)
    with pytest.raises(RuntimeError, match="injected migration failure"):
        ChatDB(path)
    # Windows 下若连接未关闭，重命名数据库文件会失败
    moved = path.with_name("moved.sqlite")
    path.replace(moved)
    assert moved.is_file()


def test_chat_v1_migration_aborts_if_backup_fails(tmp_path, monkeypatch) -> None:
    path = tmp_path / "chat.sqlite"
    _make_v1_chat_db(path)

    def _fail_backup(self, current: int) -> Path:
        raise OSError("backup failed")

    monkeypatch.setattr(ChatDB, "_backup_before_migration", _fail_backup)
    with pytest.raises(OSError, match="backup failed"):
        ChatDB(path)
    con = sqlite3.connect(str(path))
    try:
        assert con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "1"
        assert "result" not in {row[1] for row in con.execute("PRAGMA table_info(call_records)").fetchall()}
    finally:
        con.close()


def test_v1_schema_with_result_column_rejected_by_preview_and_open(tmp_path) -> None:
    path = tmp_path / "chat.sqlite"
    _make_v1_chat_db(path)
    con = sqlite3.connect(str(path))
    try:
        # 标记为 v1，却提前拥有 v2 的 result 列：版本与结构不一致
        con.execute("ALTER TABLE call_records ADD COLUMN result TEXT NOT NULL DEFAULT ''")
        con.commit()
    finally:
        con.close()
    with pytest.raises(RuntimeError):
        ChatDB(path)
    assert not path.with_name(path.name + ".v1.bak").exists()
    memory_bytes = _memory_db_bytes(tmp_path)
    with pytest.raises(ArchiveError):
        inspect_lite_backup(_lite_zip(tmp_path / "v1-with-result.zip", path.read_bytes(), memory_bytes, chat_schema=1))


@pytest.mark.parametrize("kind", STORE_KINDS)
def test_newer_schema_rejected_before_any_schema_mutation(tmp_path, kind) -> None:
    path = tmp_path / f"{kind}-future.sqlite"
    con = sqlite3.connect(str(path))
    try:
        con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        con.execute("INSERT INTO meta(key,value) VALUES('schema_version',?)", (str(_expected_version(kind) + 5),))
        con.execute("CREATE TABLE sentinel (value TEXT NOT NULL)")
        con.execute("INSERT INTO sentinel(value) VALUES('keep')")
        con.execute("PRAGMA user_version=7")
        con.commit()
    finally:
        con.close()

    def _snapshot():
        con = sqlite3.connect(str(path))
        try:
            return (
                con.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name,tbl_name").fetchall(),
                con.execute("SELECT * FROM sentinel").fetchall(),
                con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone(),
                con.execute("PRAGMA user_version").fetchone()[0],
                con.execute("PRAGMA journal_mode").fetchone()[0],
            )
        finally:
            con.close()

    before = _snapshot()
    with pytest.raises(RuntimeError):
        _open(kind, path)
    assert _snapshot() == before


def test_chat_missing_version_with_old_structure_refuses_silent_reset(tmp_path) -> None:
    path = tmp_path / "chat.sqlite"
    _make_v1_chat_db(path)
    con = sqlite3.connect(str(path))
    try:
        con.execute("DELETE FROM meta WHERE key='schema_version'")
        con.commit()
    finally:
        con.close()
    with pytest.raises(RuntimeError):
        ChatDB(path)
    con = sqlite3.connect(str(path))
    try:
        assert con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() is None
        assert "result" not in {row[1] for row in con.execute("PRAGMA table_info(call_records)").fetchall()}
        assert con.execute("SELECT summary FROM call_records WHERE id='old-call'").fetchone()[0] == "旧概要"
    finally:
        con.close()


def test_old_lite_backup_v1_restores_and_migrates(tmp_path) -> None:
    chat_v1 = tmp_path / "chat-v1.sqlite"
    _make_v1_chat_db(chat_v1)
    zip_path = _lite_zip(
        tmp_path / "old-backup.zip", chat_v1.read_bytes(), _memory_db_bytes(tmp_path),
        chat_schema=1, memory_schema=1,
    )
    loaded = inspect_lite_backup(zip_path)
    assert loaded["manifest"]["chat_schema"] == 1 and loaded["manifest"]["memory_schema"] == 1
    profile = ProfilePaths(version="restored", directory=tmp_path / "restored")
    restore_lite_backup_into_profile(loaded, profile)
    db = ChatDB(profile.chat_db)
    try:
        assert db.get_meta("schema_version") == "2"
        assert db.query_one("SELECT summary, result FROM call_records WHERE id='old-call'") == {
            "summary": "旧概要", "result": "",
        }
    finally:
        db.close()
    assert (profile.directory / "chat.sqlite.v1.bak").is_file()
    # 旧备份仍可再次只读预览
    assert inspect_lite_backup(zip_path)["manifest"]["chat_schema"] == 1


def test_lite_backup_rejects_manifest_and_db_schema_mismatch(tmp_path) -> None:
    v1_path = tmp_path / "chat-v1.sqlite"
    _make_v1_chat_db(v1_path)
    v2_path = tmp_path / "chat-v2.sqlite"
    db = ChatDB(v2_path)
    db.close()
    memory_bytes = _memory_db_bytes(tmp_path)
    with pytest.raises(ArchiveError):
        inspect_lite_backup(_lite_zip(tmp_path / "v1-manifest-v2-db.zip", v2_path.read_bytes(), memory_bytes, chat_schema=1))
    with pytest.raises(ArchiveError):
        inspect_lite_backup(_lite_zip(tmp_path / "v2-manifest-v1-db.zip", v1_path.read_bytes(), memory_bytes, chat_schema=2))
    with pytest.raises(ArchiveError):
        inspect_lite_backup(_lite_zip(tmp_path / "v3-manifest.zip", v2_path.read_bytes(), memory_bytes, chat_schema=3))
    # 标记为 v2 但缺少 result 列的数据库不能通过
    old_marked_v2 = tmp_path / "chat-marked-v2.sqlite"
    old_marked_v2.write_bytes(v1_path.read_bytes())
    con = sqlite3.connect(str(old_marked_v2))
    try:
        con.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
        con.commit()
    finally:
        con.close()
    with pytest.raises(ArchiveError):
        inspect_lite_backup(_lite_zip(tmp_path / "v2-missing-result.zip", old_marked_v2.read_bytes(), memory_bytes, chat_schema=2))


def test_restore_constructor_failure_closes_chat_db_and_keeps_archive(tmp_path, monkeypatch) -> None:
    import agentluo_lite.infrastructure.storage.archive as archive_module

    chat_v1 = tmp_path / "chat-v1.sqlite"
    _make_v1_chat_db(chat_v1)
    zip_path = _lite_zip(tmp_path / "restore-fail.zip", chat_v1.read_bytes(), _memory_db_bytes(tmp_path), chat_schema=1)
    loaded = inspect_lite_backup(zip_path)
    original_zip = zip_path.read_bytes()
    closed: list[str] = []
    original_close = ChatDB.close

    def _close_spy(self) -> None:
        closed.append(self.path.name)
        original_close(self)

    def _fail_memory(path):
        raise RuntimeError("memory init failed")

    monkeypatch.setattr(ChatDB, "close", _close_spy)
    monkeypatch.setattr(archive_module, "MemoryDB", _fail_memory)
    profile = ProfilePaths(version="restore-fail", directory=tmp_path / "restore-fail")
    with pytest.raises(ArchiveError):
        restore_lite_backup_into_profile(loaded, profile)
    assert closed == ["chat.sqlite"]
    assert zip_path.read_bytes() == original_zip
    # 已关闭的连接不再锁住新档案文件；不再携带任何验证状态
    profile.chat_db.replace(profile.directory / "chat-moved.sqlite")
    restored = json.loads(profile.settings_file.read_text(encoding="utf-8"))
    assert restored["verification"] == {}
    assert not restored["tts"]["consent"] and not restored["memory"]["recall_enabled"]


def test_import_constructor_failure_closes_chat_db(tmp_path, monkeypatch) -> None:
    import agentluo_lite.infrastructure.storage.upstream_import as import_module

    closed: list[str] = []
    original_close = ChatDB.close

    def _close_spy(self) -> None:
        closed.append(self.path.name)
        original_close(self)

    def _fail_memory(path):
        raise RuntimeError("memory init failed")

    monkeypatch.setattr(ChatDB, "close", _close_spy)
    monkeypatch.setattr(import_module, "MemoryDB", _fail_memory)
    profile = ProfilePaths(version="import-fail", directory=tmp_path / "import-fail")
    with pytest.raises(RuntimeError, match="memory init failed"):
        import_module.import_upstream_into_profile(
            {"data": {}, "members": {}, "counts": {}}, profile, base_settings={},
        )
    assert closed == ["chat.sqlite"]
    assert not profile.settings_file.exists()
    profile.chat_db.replace(profile.directory / "chat-moved.sqlite")


def test_import_calls_preserves_result_sources_without_guessing(tmp_path) -> None:
    db = ChatDB(tmp_path / "chat.sqlite")
    try:
        stamp = "2026-01-02T03:04:05+00:00"
        data = {
            "conversations": [
                {"type": "call", "content": "", "meta_data": json.dumps({"call_id": "call-meta", "summary": "元数据概要", "outcome": "meta_outcome", "active_duration_ms": 500})},
                {"type": "call", "content": "", "meta_data": json.dumps({"call_id": "call-none", "summary": "无结果概要"})},
                {"type": "call", "content": "", "meta_data": json.dumps({"call_id": "call-outcome", "summary": "已有概要", "outcome": "metadata_outcome"})},
            ],
            "call_sessions": [
                {"call_id": "call-outcome", "state": "ended", "outcome": "connected", "end_reason": "user_hangup", "active_duration_ms": 1000, "connected_at": stamp, "ended_at": stamp, "created_at": stamp, "updated_at": stamp},
                {"call_id": "call-state", "state": "failed", "outcome": None, "end_reason": "timeout", "active_duration_ms": 0, "requested_at": stamp, "ended_at": stamp, "created_at": stamp, "updated_at": stamp},
                {"call_id": "call-end", "state": "", "outcome": None, "end_reason": "network_lost", "active_duration_ms": 0, "requested_at": stamp, "ended_at": stamp, "created_at": stamp, "updated_at": stamp},
            ],
        }
        _import_calls(data, db)
        rows = {row["id"]: row for row in db.query("SELECT * FROM call_records")}
        assert rows["call-outcome"]["summary"] == "已有概要" and rows["call-outcome"]["result"] == "connected"
        assert rows["call-state"]["result"] == "failed"
        assert rows["call-end"]["result"] == "network_lost"
        assert rows["call-meta"]["result"] == "meta_outcome" and rows["call-meta"]["summary"] == "元数据概要"
        assert rows["call-none"]["result"] == "" and rows["call-none"]["summary"] == "无结果概要"
    finally:
        db.close()
