from __future__ import annotations

import logging
import json
import uuid
from typing import Any

from agentluo_lite.infrastructure.events import EventBus
from agentluo_lite.character.memory.service import MemoryService
from agentluo_lite.infrastructure.storage.chat_db import ChatDB
from agentluo_lite.infrastructure.timeutil import now_utc

log = logging.getLogger(__name__)
AGENT_ID = "luotianyi"
USER_ID = "local"


class MomentError(ValueError):
    pass


def _moment_time() -> str:
    # 阅读和后续天依回复可能发生在同一秒，秒级时间会吞掉新未读。
    return now_utc().isoformat(timespec="microseconds")


def _post_view(row: dict[str, Any], *, comment_count: int = 0) -> dict[str, Any]:
    try:
        refs = json.loads(row.get("image_refs") or "[]")
    except (TypeError, ValueError):
        refs = []
    if not isinstance(refs, list):
        refs = []
    return {
        "id": row["id"],
        "author_type": row["author_type"],
        "author_id": row["author_id"],
        "visibility": row["visibility"],
        "content": row["content"],
        "image_refs": [str(r) for r in refs],
        "source_type": row["source_type"],
        "source_id": row.get("source_id"),
        "allow_comment": bool(row["allow_comment"]) and row["source_type"] != "diary",
        "memory_status": row["memory_status"],
        "reply_status": row["reply_status"],
        "reply_error": row.get("reply_error"),
        "status": row["status"],
        "read_only": bool(row.get("read_only")),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "comment_count": comment_count,
    }


def _comment_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "dynamic_id": row["dynamic_id"],
        "author_type": row["author_type"],
        "author_id": row["author_id"],
        "parent_comment_id": row.get("parent_comment_id"),
        "content": row["content"],
        "reply_status": row["reply_status"],
        "memory_status": row["memory_status"],
        "status": row["status"],
        "read_only": bool(row.get("read_only")),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


class MomentsService:
    def __init__(self, db: ChatDB, memory: MemoryService, events: EventBus | None = None) -> None:
        self.db = db
        self.memory = memory
        self.events = events

    async def _notify(self, reason: str, **payload: Any) -> None:
        if self.events:
            await self.events.emit("moments.updated", reason=reason, **payload)

    # ---------- 用户动作 ----------
    async def publish_user_post(self, content: str) -> dict[str, Any]:
        text = (content or "").strip()
        if not text:
            raise MomentError("动态内容不能为空")
        if len(text) > 5000:
            raise MomentError("动态内容过长")
        post_id = str(uuid.uuid4())
        ts = _moment_time()
        with self.db.transaction():
            self.db.insert(
                "dynamic_posts",
                {
                    "id": post_id, "author_type": "user", "author_id": USER_ID, "visibility": "private",
                    "content": text, "source_type": "user_post", "source_id": None, "allow_comment": 1,
                    "memory_status": "pending", "reply_status": "pending", "status": "published",
                    "read_only": 0, "created_at": ts, "updated_at": ts,
                },
            )
        await self._notify("user_post", post_id=post_id)
        return _post_view(self.db.query_one("SELECT * FROM dynamic_posts WHERE id=?", (post_id,)) or {})

    async def publish_user_comment(self, post_id: str, content: str, parent_comment_id: str | None = None) -> dict[str, Any]:
        text = (content or "").strip()
        if not text:
            raise MomentError("评论内容不能为空")
        if len(text) > 2000:
            raise MomentError("评论内容过长")
        post = self.db.query_one("SELECT * FROM dynamic_posts WHERE id=? AND status='published'", (post_id,))
        if post is None:
            raise MomentError("动态不存在或已删除")
        if not post["allow_comment"] or post["source_type"] == "diary":
            raise MomentError("这条动态不允许评论")
        if parent_comment_id:
            parent = self.db.query_one(
                "SELECT * FROM dynamic_comments WHERE id=? AND dynamic_id=? AND status='published'",
                (parent_comment_id, post_id),
            )
            if parent is None:
                raise MomentError("要回复的评论不存在")
        comment_id = str(uuid.uuid4())
        ts = _moment_time()
        with self.db.transaction():
            self.db.insert(
                "dynamic_comments",
                {
                    "id": comment_id, "dynamic_id": post_id, "author_type": "user", "author_id": USER_ID,
                    "parent_comment_id": parent_comment_id, "content": text, "source_id": None,
                    "memory_status": "pending" if post["source_type"] != "system" else "not_applicable",
                    "reply_status": "pending" if post["source_type"] != "system" else "not_applicable",
                    "status": "published", "read_only": 0, "created_at": ts, "updated_at": ts,
                },
            )
            self.db.execute("UPDATE dynamic_posts SET updated_at=? WHERE id=?", (ts, post_id))
        await self._notify("user_comment", post_id=post_id, comment_id=comment_id)
        return _comment_view(self.db.query_one("SELECT * FROM dynamic_comments WHERE id=?", (comment_id,)) or {})

    # ---------- 角色动作 ----------
    async def publish_agent_reply(self, *, post_id: str, content: str, parent_comment_id: str | None = None) -> tuple[dict[str, Any], bool]:
        text = (content or "").strip()
        if not text:
            raise MomentError("评论正文不能为空")
        post = self.db.query_one("SELECT * FROM dynamic_posts WHERE id=? AND status='published'", (post_id,))
        if post is None:
            raise MomentError("动态不存在或已删除")
        parent = parent_comment_id or post_id
        source_id = f"reply:{post_id}:{parent}"
        identity = str(uuid.uuid5(uuid.NAMESPACE_URL, f"luotianyi:reply:{post_id}:{parent}"))
        existing = self.db.query_one("SELECT * FROM dynamic_comments WHERE id=?", (identity,))
        if existing:
            return _comment_view(existing), False
        ts = _moment_time()
        with self.db.transaction():
            self.db.insert(
                "dynamic_comments",
                {
                    "id": identity, "dynamic_id": post_id, "author_type": "agent", "author_id": AGENT_ID,
                    "parent_comment_id": parent_comment_id, "content": text, "source_id": source_id,
                    "memory_status": "not_applicable", "reply_status": "not_applicable", "status": "published",
                    "read_only": 0, "created_at": ts, "updated_at": ts,
                },
            )
            self.db.execute("UPDATE dynamic_posts SET updated_at=? WHERE id=?", (ts, post_id))
            # 回复正文和目标终态一起提交，通知过程中即使被取消也不会留下未知状态。
            self.mark_reply("comment" if parent_comment_id else "post", parent, "replied")
        await self._notify("agent_reply", post_id=post_id, comment_id=identity)
        return _comment_view(self.db.query_one("SELECT * FROM dynamic_comments WHERE id=?", (identity,)) or {}), True

    async def publish_diary(self, *, target_date: str, content: str) -> tuple[dict[str, Any], bool]:
        text = (content or "").strip()
        if not text:
            raise MomentError("日记正文不能为空")
        source_id = f"diary:{target_date}"
        existing = self.db.query_one(
            "SELECT * FROM dynamic_posts WHERE source_type='diary' AND source_id=? AND status='published'", (source_id,)
        )
        if existing:
            return _post_view(existing), False
        post_id = str(uuid.uuid4())
        ts = _moment_time()
        with self.db.transaction():
            self.db.insert(
                "dynamic_posts",
                {
                    "id": post_id, "author_type": "agent", "author_id": AGENT_ID, "visibility": "private",
                    "content": text, "source_type": "diary", "source_id": source_id, "allow_comment": 0,
                    "memory_status": "pending", "reply_status": "not_applicable", "status": "published",
                    "read_only": 0, "created_at": ts, "updated_at": ts,
                },
            )
        await self._notify("diary", post_id=post_id)
        return _post_view(self.db.query_one("SELECT * FROM dynamic_posts WHERE id=?", (post_id,)) or {}), True

    # ---------- 查询 ----------
    def unread_inbox(self) -> list[dict[str, Any]]:
        """未读范围独立于动态分页。回复展示原帖和父评论，避免只看见标题就清除未读。"""
        last = self.db.scalar("SELECT last_read_at FROM dynamic_read_state WHERE id=1") or ""
        return self.db.query(
            """
            SELECT 'post:' || id AS key, id AS post_id, source_type, content, created_at,
                   NULL AS post_content, NULL AS parent_content
              FROM dynamic_posts
             WHERE status='published' AND author_type='agent' AND created_at>?
            UNION ALL
            SELECT 'comment:' || c.id, c.dynamic_id, 'comment', c.content, c.created_at,
                   p.content, parent.content
              FROM dynamic_comments c
              LEFT JOIN dynamic_posts p ON p.id=c.dynamic_id AND p.status='published'
              LEFT JOIN dynamic_comments parent ON parent.id=c.parent_comment_id
                   AND parent.dynamic_id=c.dynamic_id AND parent.status='published'
             WHERE c.status='published' AND c.author_type='agent' AND c.created_at>?
             ORDER BY created_at, key
            """,
            (last, last),
        )

    async def mark_read(self, *, seen_ids: list[str] | None = None) -> dict[str, Any]:
        with self.db.transaction():
            if seen_ids is not None:
                # 兼容备份中的单一时间水位。只有当前整批都已展示，才推进到最后一项。
                batch = self.unread_inbox()
                if not batch or seen_ids != [item["key"] for item in batch]:
                    last = self.db.scalar("SELECT last_read_at FROM dynamic_read_state WHERE id=1")
                    return {"last_read_at": last, "unread": len(batch)}
                ts = batch[-1]["created_at"]
            else:
                ts = _moment_time()
            self.db.execute("UPDATE dynamic_read_state SET last_read_at=? WHERE id=1", (ts,))
        await self._notify("read")
        return {"last_read_at": ts, "unread": 0}

    def unread_count(self) -> int:
        row = self.db.query_one("SELECT last_read_at FROM dynamic_read_state WHERE id=1")
        last_read = (row or {}).get("last_read_at") or ""
        posts = int(self.db.scalar(
            "SELECT COUNT(*) FROM dynamic_posts WHERE status='published' AND author_type='agent' AND created_at > ?",
            (last_read,), default=0,
        ))
        comments = int(self.db.scalar(
            "SELECT COUNT(*) FROM dynamic_comments WHERE status='published' AND author_type='agent' AND created_at > ?",
            (last_read,), default=0,
        ))
        return posts + comments

    def list_posts(self, *, limit: int = 50, before: str | tuple[str, str] | None = None) -> dict[str, Any]:
        clauses = ["status='published'"]
        params: list[Any] = []
        if isinstance(before, tuple):
            # 同一秒内可能有多条导入记录，翻页边界必须与排序使用相同的两列。
            clauses.append("(created_at, id) < (?, ?)")
            params.extend(before)
        elif before:
            clauses.append("created_at < ?")
            params.append(before)
        limit = max(1, min(int(limit), 200))
        params.append(limit + 1)
        rows = self.db.query(
            f"SELECT * FROM dynamic_posts WHERE {' AND '.join(clauses)} ORDER BY created_at DESC, id DESC LIMIT ?",
            params,
        )
        posts = []
        for row in rows[:limit]:
            count = int(self.db.scalar(
                "SELECT COUNT(*) FROM dynamic_comments WHERE dynamic_id=? AND status='published'", (row["id"],), default=0
            ))
            posts.append(_post_view(row, comment_count=count))
        return {"posts": posts, "unread": self.unread_count(), "has_more": len(rows) > limit}

    def get_post(self, post_id: str) -> dict[str, Any] | None:
        row = self.db.query_one("SELECT * FROM dynamic_posts WHERE id=? AND status='published'", (post_id,))
        if row is None:
            return None
        comments = self.db.query(
            "SELECT * FROM dynamic_comments WHERE dynamic_id=? AND status='published' ORDER BY created_at ASC, id ASC",
            (post_id,),
        )
        view = _post_view(row, comment_count=len(comments))
        view["comments"] = [_comment_view(c) for c in comments]
        return view

    def read_thread(self, post_id: str, *, target_kind: str = "post", target_id: str | None = None) -> list[dict[str, Any]]:
        post = self.db.query_one("SELECT * FROM dynamic_posts WHERE id=? AND status='published'", (post_id,))
        if post is None:
            return []
        messages: list[dict[str, Any]] = []
        if str(post["content"]).strip():
            messages.append({"id": post["id"], "role": "post", "author_type": post["author_type"], "content": post["content"]})
        if target_kind == "comment" and target_id:
            chain: list[dict[str, Any]] = []
            cursor = self.db.query_one(
                "SELECT * FROM dynamic_comments WHERE id=? AND dynamic_id=? AND status='published'", (target_id, post_id)
            )
            seen: set[str] = set()
            while cursor is not None and cursor["id"] not in seen:
                seen.add(cursor["id"])
                chain.append(cursor)
                parent_id = cursor.get("parent_comment_id")
                if not parent_id:
                    break
                cursor = self.db.query_one(
                    "SELECT * FROM dynamic_comments WHERE id=? AND dynamic_id=? AND status='published'", (parent_id, post_id)
                )
            chain.reverse()
            for row in chain:
                if str(row["content"]).strip():
                    messages.append({"id": row["id"], "role": "comment", "author_type": row["author_type"], "content": row["content"]})
        return messages

    # ---------- 队列 ----------
    def pending_for_reply(self, post_limit: int = 10, comment_limit: int = 20) -> list[dict[str, Any]]:
        targets: dict[str, dict[str, Any]] = {}
        posts = self.db.query(
            "SELECT * FROM dynamic_posts WHERE author_type='user' AND read_only=0 AND status='published' AND reply_status='pending' "
            "ORDER BY created_at ASC, id ASC LIMIT ?", (max(1, int(post_limit)),),
        )
        for row in posts:
            if str(row["content"]).strip():
                targets[row["id"]] = {"kind": "post", "post_id": row["id"], "target_id": row["id"], "created_at": row["created_at"]}
        comments = self.db.query(
            "SELECT c.* FROM dynamic_comments c JOIN dynamic_posts p ON p.id=c.dynamic_id "
            "WHERE c.author_type='user' AND c.read_only=0 AND c.status='published' AND c.reply_status='pending' "
            "AND p.status='published' AND p.source_type != 'system' "
            "ORDER BY c.created_at ASC, c.id ASC LIMIT ?", (max(1, int(comment_limit)),),
        )
        for row in comments:
            if str(row["content"]).strip():
                targets.setdefault(row["id"], {"kind": "comment", "post_id": row["dynamic_id"], "target_id": row["id"], "created_at": row["created_at"]})
        return sorted(targets.values(), key=lambda t: (t["created_at"], 0 if t["kind"] == "post" else 1, t["target_id"]))

    def pending_for_memory(self, post_limit: int = 10, comment_limit: int = 20) -> list[dict[str, Any]]:
        posts = self.db.query(
            "SELECT * FROM dynamic_posts WHERE status='published' AND read_only=0 AND memory_status='pending' "
            "AND source_type != 'system' ORDER BY created_at ASC LIMIT ?", (max(1, int(post_limit)),),
        )
        result = [{"kind": "post", "post_id": row["id"], "target_id": row["id"]} for row in posts]
        comments = self.db.query(
            "SELECT c.* FROM dynamic_comments c JOIN dynamic_posts p ON p.id=c.dynamic_id "
            "WHERE c.status='published' AND c.read_only=0 AND c.memory_status='pending' AND p.status='published' "
            "AND p.source_type != 'system' ORDER BY c.created_at ASC LIMIT ?", (max(1, int(comment_limit)),),
        )
        result.extend({"kind": "comment", "post_id": row["dynamic_id"], "target_id": row["id"]} for row in comments)
        return result

    def mark_reply(self, kind: str, target_id: str, status: str, error: str | None = None) -> None:
        table = "dynamic_posts" if kind == "post" else "dynamic_comments"
        self.db.execute(
            f"UPDATE {table} SET reply_status=?, reply_error=?, updated_at=? WHERE id=?",
            (status, (error or "")[:300] or None, _moment_time(), target_id),
        )

    def mark_memory(self, kind: str, target_id: str, status: str) -> None:
        table = "dynamic_posts" if kind == "post" else "dynamic_comments"
        self.db.execute(f"UPDATE {table} SET memory_status=?, updated_at=? WHERE id=?", (status, _moment_time(), target_id))

    async def index_pending_memory(self, post_limit: int = 10, comment_limit: int = 20) -> dict[str, int]:
        counts = {"written": 0, "failed": 0}
        for target in self.pending_for_memory(post_limit, comment_limit):
            try:
                if target["kind"] == "post":
                    row = self.db.query_one("SELECT * FROM dynamic_posts WHERE id=?", (target["post_id"],))
                    item_id = await self.memory.write_dynamic_post(row) if row else None
                else:
                    row = self.db.query_one("SELECT * FROM dynamic_comments WHERE id=?", (target["target_id"],))
                    item_id = await self.memory.write_dynamic_comment(row) if row else None
                if item_id:
                    counts["written"] += 1
                else:
                    self.mark_memory(target["kind"], target["target_id"], "not_applicable")
            except Exception as exc:  # noqa: BLE001
                log.warning("动态记忆写入失败：%s", type(exc).__name__)
                self.mark_memory(target["kind"], target["target_id"], "failed")
                counts["failed"] += 1
        return counts
