from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from agentluo_lite.infrastructure.timeutil import now_iso
from agentluo_lite.infrastructure.storage.sqlite_store import SQLiteStore
SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    role TEXT NOT NULL CHECK(role IN ('user','assistant','system')),
    kind TEXT NOT NULL DEFAULT 'text',
    content TEXT NOT NULL DEFAULT '',
    model_content TEXT NOT NULL DEFAULT '',
    media_id TEXT,
    round_id TEXT,
    segment_index INTEGER,
    tone TEXT,
    expression TEXT,
    status TEXT NOT NULL DEFAULT 'accepted',
    read_only INTEGER NOT NULL DEFAULT 0,
    history_only INTEGER NOT NULL DEFAULT 0,
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_round ON messages(round_id);
CREATE INDEX IF NOT EXISTS idx_messages_created ON messages(created_at);

CREATE TABLE IF NOT EXISTS rounds (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'open',
    memory_state TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    finalized_at TEXT,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS context_state (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    summary TEXT NOT NULL DEFAULT '',
    summary_covered_seq INTEGER NOT NULL DEFAULT 0,
    summary_version INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_profile (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    description TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 0,
    profile_covered_seq INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dynamic_posts (
    id TEXT PRIMARY KEY,
    author_type TEXT NOT NULL CHECK(author_type IN ('user','agent','system')),
    author_id TEXT NOT NULL DEFAULT '',
    visibility TEXT NOT NULL DEFAULT 'public' CHECK(visibility IN ('public','private')),
    content TEXT NOT NULL DEFAULT '',
    image_refs TEXT NOT NULL DEFAULT '[]',
    source_type TEXT NOT NULL DEFAULT 'user_post',
    source_id TEXT,
    allow_comment INTEGER NOT NULL DEFAULT 1,
    memory_status TEXT NOT NULL DEFAULT 'pending',
    reply_status TEXT NOT NULL DEFAULT 'pending',
    reply_error TEXT,
    status TEXT NOT NULL DEFAULT 'published' CHECK(status IN ('published','deleted')),
    read_only INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_dynamic_posts_source
    ON dynamic_posts(author_type, source_type, source_id)
    WHERE source_type != 'user_post' AND source_id IS NOT NULL AND status = 'published';
CREATE INDEX IF NOT EXISTS idx_dynamic_posts_created ON dynamic_posts(created_at DESC);

CREATE TABLE IF NOT EXISTS dynamic_comments (
    id TEXT PRIMARY KEY,
    dynamic_id TEXT NOT NULL REFERENCES dynamic_posts(id) ON DELETE CASCADE,
    author_type TEXT NOT NULL CHECK(author_type IN ('user','agent','system')),
    author_id TEXT NOT NULL DEFAULT '',
    parent_comment_id TEXT,
    content TEXT NOT NULL DEFAULT '',
    source_id TEXT,
    memory_status TEXT NOT NULL DEFAULT 'pending',
    reply_status TEXT NOT NULL DEFAULT 'pending',
    reply_error TEXT,
    status TEXT NOT NULL DEFAULT 'published' CHECK(status IN ('published','deleted')),
    read_only INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_dynamic_comments_source
    ON dynamic_comments(author_type, source_id)
    WHERE source_id IS NOT NULL AND status = 'published';
CREATE INDEX IF NOT EXISTS idx_dynamic_comments_post ON dynamic_comments(dynamic_id, created_at);

CREATE TABLE IF NOT EXISTS dynamic_read_state (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    last_read_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS diary_state (
    target_date TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'none',
    night_attempted INTEGER NOT NULL DEFAULT 0,
    next_day_attempted INTEGER NOT NULL DEFAULT 0,
    post_id TEXT,
    error TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS media (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    width INTEGER,
    height INTEGER,
    duration_ms INTEGER,
    original_name TEXT,
    status TEXT NOT NULL DEFAULT 'available',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS call_records (
    id TEXT PRIMARY KEY,
    started_at TEXT,
    ended_at TEXT,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    summary TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '',
    read_only INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS proactive_state (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    last_user_activity_at TEXT,
    last_proactive_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class ChatDB(SQLiteStore):
    SCHEMA = SCHEMA
    SCHEMA_VERSION = SCHEMA_VERSION
    LABEL = "聊天"
    CALL_RECORDS_V1_COLUMNS = frozenset(
        {"id", "started_at", "ended_at", "duration_ms", "summary", "read_only", "created_at"}
    )
    CALL_RECORDS_V2_COLUMNS = CALL_RECORDS_V1_COLUMNS | {"result"}

    def _preflight_schema(self, current: int) -> None:
        if current == 1:
            columns = self._table_columns("call_records")
            if not self.CALL_RECORDS_V1_COLUMNS <= columns or "result" in columns:
                raise RuntimeError("聊天数据库结构不符合 v1 迁移前提")
        elif current == 2:
            columns = self._table_columns("call_records")
            if not self.CALL_RECORDS_V2_COLUMNS <= columns:
                raise RuntimeError("聊天数据库 v2 结构缺少必要列")
        elif current == 0 and "call_records" in self._existing_tables():
            columns = self._table_columns("call_records")
            if "result" not in columns:
                raise RuntimeError("聊天数据库缺少版本信息且为旧结构，拒绝静默重置")
            if not self.CALL_RECORDS_V2_COLUMNS <= columns:
                raise RuntimeError("聊天数据库缺少版本信息且结构不完整，拒绝静默重置")

    def _before_schema_mutation(self, current: int) -> None:
        if current == 1:
            self._backup_before_migration(1)

    def _migrate_schema(self, current: int) -> None:
        if current == 0:
            self._write_schema_version(self.SCHEMA_VERSION)
            return
        if current == 1:
            self._migrate_v1_to_v2()
            return
        raise RuntimeError(f"聊天数据库版本 {current} 不支持迁移到 {self.SCHEMA_VERSION}")

    def _backup_before_migration(self, current: int) -> Path:
        target = self.path.with_name(f"{self.path.name}.v{current}.bak")
        temp = target.with_name(target.name + ".tmp")
        try:
            if temp.exists():
                temp.unlink()
            dest = sqlite3.connect(str(temp))
            try:
                self._conn.backup(dest)
            finally:
                dest.close()
            os.replace(temp, target)
            return target
        except BaseException:
            try:
                if temp.exists():
                    temp.unlink()
            except OSError:
                pass
            raise

    def _migrate_v1_to_v2(self) -> None:
        with self.transaction():
            self._conn.execute("ALTER TABLE call_records ADD COLUMN result TEXT NOT NULL DEFAULT ''")
            self._write_schema_version(2)

    def _initialize(self) -> None:
        ts = now_iso()
        self._conn.execute("INSERT OR IGNORE INTO context_state(id, updated_at) VALUES(1, ?)", (ts,))
        self._conn.execute("INSERT OR IGNORE INTO user_profile(id, updated_at) VALUES(1, ?)", (ts,))
        self._conn.execute("INSERT OR IGNORE INTO dynamic_read_state(id) VALUES(1)")
        self._conn.execute("INSERT OR IGNORE INTO proactive_state(id, updated_at) VALUES(1, ?)", (ts,))
        self._conn.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('import_available','1')")

    def insert(self, table: str, values: dict[str, Any]) -> None:
        keys = list(values)
        self.execute(
            f"INSERT INTO {table} ({', '.join(keys)}) VALUES ({', '.join('?' for _ in keys)})",
            [values[k] for k in keys],
        )

    def update(self, table: str, values: dict[str, Any], where: str, params: Sequence[Any] = ()) -> int:
        assignments = ", ".join(f"{key}=?" for key in values)
        return self.execute(f"UPDATE {table} SET {assignments} WHERE {where}", [*values.values(), *params]).rowcount

    # ---------- meta / flags ----------
    def import_available(self) -> bool:
        return self.get_meta("import_available", "1") == "1"

    def close_import(self) -> None:
        self.set_meta("import_available", "0")

    # ---------- messages ----------
    def add_message(self, **values: Any) -> dict[str, Any]:
        record = {
            "id": values.pop("id"),
            "role": values.pop("role"),
            "kind": values.pop("kind", "text"),
            "content": values.pop("content", ""),
            "model_content": values.pop("model_content", ""),
            "media_id": values.pop("media_id", None),
            "round_id": values.pop("round_id", None),
            "segment_index": values.pop("segment_index", None),
            "tone": values.pop("tone", None),
            "expression": values.pop("expression", None),
            "status": values.pop("status", "accepted"),
            "read_only": int(values.pop("read_only", 0)),
            "history_only": int(values.pop("history_only", 0)),
            "meta_json": values.pop("meta_json", "{}"),
            "created_at": values.pop("created_at", now_iso()),
        }
        if values:
            raise TypeError(f"未知消息字段：{', '.join(values)}")
        self.insert("messages", record)
        return self.get_message(record["id"]) or record

    def get_message(self, message_id: str) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM messages WHERE id=?", (message_id,))

    def update_message(self, message_id: str, **fields: Any) -> int:
        return self.update("messages", fields, "id=?", (message_id,))

    def list_messages(self, *, limit: int = 80, before_seq: int | None = None) -> list[dict[str, Any]]:
        params: list[Any] = []
        clause = ""
        if before_seq is not None:
            clause = "WHERE seq < ?"
            params.append(int(before_seq))
        params.append(max(1, min(int(limit), 500)))
        rows = self.query(f"SELECT * FROM messages {clause} ORDER BY seq DESC LIMIT ?", params)
        return rows[::-1]

    def messages_for_round(self, round_id: str) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM messages WHERE round_id=? ORDER BY seq", (round_id,))

    # ---------- rounds ----------
    def create_round(self, round_id: str, meta: dict[str, Any] | None = None) -> None:
        self.execute(
            "INSERT INTO rounds(id,status,memory_state,created_at,meta_json) VALUES(?, 'open','pending',?,?)",
            (round_id, now_iso(), json.dumps(meta or {}, ensure_ascii=False)),
        )

    def finalize_round(self, round_id: str, status: str) -> None:
        self.execute(
            "UPDATE rounds SET status=?, finalized_at=? WHERE id=?",
            (status, now_iso(), round_id),
        )

    # ---------- context / profile ----------
    def get_imported_context(self) -> dict[str, str]:
        """仅在读取双端原文时调用。旧档无对应记录，不能用滚动摘要冒充原文。"""
        return {"profile": self.get_kv("upstream.profile"), "summary": self.get_kv("upstream.summary")}

    def get_context(self) -> dict[str, Any]:
        return self.query_one("SELECT * FROM context_state WHERE id=1") or {
            "summary": "", "summary_covered_seq": 0, "summary_version": 0
        }

    def get_profile(self) -> dict[str, Any]:
        return self.query_one("SELECT * FROM user_profile WHERE id=1") or {
            "description": "", "version": 0, "profile_covered_seq": 0
        }

    def has_personal_data(self) -> bool:
        checks = (
            "SELECT COUNT(*) FROM messages",
            "SELECT COUNT(*) FROM dynamic_posts",
            "SELECT COUNT(*) FROM dynamic_comments",
            "SELECT COUNT(*) FROM call_records",
            "SELECT COUNT(*) FROM media",
        )
        return any(int(self.scalar(sql, default=0)) > 0 for sql in checks)

    def call_records_page(self, *, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        """只读通话记录分页：按开始时间与 id 倒序稳定排列。"""
        offset = max(0, int(offset))
        limit = max(1, min(int(limit), 500))
        total = int(self.scalar("SELECT COUNT(*) FROM call_records", default=0))
        records = self.query(
            "SELECT id, started_at, ended_at, duration_ms, summary, result, read_only, created_at "
            "FROM call_records ORDER BY started_at DESC, id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )
        return {"records": records, "has_more": offset + len(records) < total, "total": total}

    # ---------- kv ----------
    def get_kv(self, key: str, default: str = "") -> str:
        row = self.query_one("SELECT value FROM kv WHERE key=?", (key,))
        return str(row["value"]) if row else default

    def set_kv(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
