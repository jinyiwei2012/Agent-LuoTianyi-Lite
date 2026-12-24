from __future__ import annotations

import asyncio
import logging
from typing import Any

from agentluo_lite.character.cognition.prompts import PromptLibrary
from agentluo_lite.character.life.moments import generate_reply
from agentluo_lite.infrastructure.events import EventBus
from agentluo_lite.infrastructure.models.client import ModelClient, ModelNotReady
from agentluo_lite.infrastructure.models.config import ModelConfigService
from agentluo_lite.infrastructure.storage.chat_db import ChatDB
from agentluo_lite.interaction.social.moments import MomentsService

log = logging.getLogger(__name__)


class DynamicInteractionRunner:
    """动态互动：约每 240 秒检查待处理帖/评论；天依对原帖与评论都可回复或明确不回复。"""

    def __init__(
        self,
        db: ChatDB,
        moments: MomentsService,
        config: ModelConfigService,
        client: ModelClient,
        prompts: PromptLibrary,
        events: EventBus | None = None,
        *,
        post_limit: int = 10,
        comment_limit: int = 20,
    ) -> None:
        self.db = db
        self.moments = moments
        self.config = config
        self.client = client
        self.prompts = prompts
        self.events = events
        self.post_limit = post_limit
        self.comment_limit = comment_limit
        self._lock = asyncio.Lock()

    async def _generate_reply(self, target: dict[str, Any]) -> tuple[bool, str]:
        thread = self.moments.read_thread(target["post_id"], target_kind=target["kind"], target_id=target["target_id"])
        # 在第一次可能交出控制权的外发前提交状态。取消、断电或重启时，未知结果不能再自动付费。
        self.moments.mark_reply(target["kind"], target["target_id"], "submitted")
        return await generate_reply(target["kind"], thread, self.config, self.client, self.prompts)

    async def run_once(self) -> dict[str, int]:
        async with self._lock:
            memory_counts = await self.moments.index_pending_memory(self.post_limit, self.comment_limit)
            counts = {"replied": 0, "ignored": 0, "failed": 0, "memory_written": memory_counts["written"], "memory_failed": memory_counts["failed"]}
            targets = self.moments.pending_for_reply(self.post_limit, self.comment_limit)
            if not targets:
                return counts
            if not self.config.endpoint("function").ready:
                counts["skipped"] = len(targets)
                return counts
            for target in targets:
                kind = target["kind"]
                target_id = target["target_id"]
                try:
                    if kind == "comment":
                        already = self.db.query_one(
                            "SELECT id FROM dynamic_comments WHERE author_type='agent' AND dynamic_id=? AND parent_comment_id=? AND status='published'",
                            (target["post_id"], target_id),
                        )
                    else:
                        already = self.db.query_one(
                            "SELECT id FROM dynamic_comments WHERE author_type='agent' AND dynamic_id=? AND source_id=? AND status='published'",
                            (target["post_id"], f"reply:{target['post_id']}:{target['post_id']}"),
                        )
                    if already:
                        self.moments.mark_reply(kind, target_id, "replied")
                        counts["replied"] += 1
                        continue
                    try:
                        should_reply, reply = await self._generate_reply(target)
                    except ModelNotReady:
                        # chat 在提交前拒绝了该请求（如切到后台），仍可由后续前台检查处理。
                        self.moments.mark_reply(kind, target_id, "pending")
                        counts["skipped"] = counts.get("skipped", 0) + 1
                        continue
                    if not should_reply:
                        self.moments.mark_reply(kind, target_id, "ignored")
                        counts["ignored"] += 1
                        continue
                    parent_id = target_id if kind == "comment" else None
                    await self.moments.publish_agent_reply(post_id=target["post_id"], parent_comment_id=parent_id, content=reply)
                    counts["replied"] += 1
                except Exception as exc:  # noqa: BLE001
                    log.warning("动态回复失败：%s", type(exc).__name__)
                    self.moments.mark_reply(kind, target_id, "failed", str(exc)[:200])
                    counts["failed"] += 1
            if self.events:
                await self.events.emit("dynamics.checked", **counts)
            return counts
