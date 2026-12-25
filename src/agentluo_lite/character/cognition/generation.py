from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

from agentluo_lite.character.cognition.prompts import PromptLibrary, ReplyDraft
from agentluo_lite.character.cognition.reply_text import (
    SingingCue,
    SingingSegment,
    StreamingReplyParser,
    ToneMapper,
)
from agentluo_lite.character.memory.maintenance import MaintenanceService
from agentluo_lite.character.memory.service import MemoryService
from agentluo_lite.character.preferences import build_preference_context
from agentluo_lite.character.skills.singing import SingingSelection, SingingService
from agentluo_lite.infrastructure.models.client import ModelClient, ModelNotReady
from agentluo_lite.infrastructure.models.config import ModelConfigService
from agentluo_lite.infrastructure.storage.chat_db import ChatDB
from agentluo_lite.infrastructure.textutil import PROFILE_LIMIT, row_meta
from agentluo_lite.infrastructure.timeutil import beijing_now

log = logging.getLogger(__name__)

# 仅按公历固定日期提供话题，不推算农历或调休安排。
_FIXED_HOLIDAYS = {
    (1, 1): "元旦",
    (3, 8): "妇女节",
    (5, 1): "劳动节",
    (5, 4): "青年节",
    (6, 1): "儿童节",
    (9, 10): "教师节",
    (10, 1): "国庆节",
}


@dataclass
class ReplyGenerator:
    """从本轮输入构建角色上下文，流式返回台词与演唱选择。"""

    config: ModelConfigService
    memory: MemoryService
    singing: SingingService
    maintenance: MaintenanceService
    prompts: PromptLibrary
    db: ChatDB
    client: ModelClient
    tone_mapper: ToneMapper

    async def _context(
        self, round_id: str, inputs: list[dict[str, Any]], proactive: bool,
        cancelled: Callable[[], bool], notify: Callable[..., None],
    ) -> tuple[list[dict[str, str]], SingingSelection | None, SingingSegment | None]:
        if cancelled():
            raise asyncio.CancelledError
        address_instruction, preference_context = build_preference_context(self.config.preferences())
        function = self.config.endpoint("function") if not proactive else None
        if proactive:
            query = "主动发起或延续一次交谈"
            reply_topic = "（现在没有新的用户消息。你可以主动发起或延续一次交谈；如果实在没有想说的，可以保持沉默。）"
        else:
            parts: list[str] = []
            raw_parts: list[str] = []
            valid_index = 0
            for item in inputs:
                if item["kind"] == "image":
                    meta = row_meta(item)
                    if meta.get("image_status") == "described" and meta.get("image_description"):
                        valid_index += 1
                        parts.append(f"{valid_index}. [一张图片]：{meta['image_description']}")
                        raw_parts.append(f"[一张图片]：{meta['image_description']}")
                    # 失败图片被排除，不虚构描述
                else:
                    text = str(item.get("content") or "").strip()
                    if text:
                        valid_index += 1
                        parts.append(f"{valid_index}. {text}")
                        raw_parts.append(text)
            reply_topic = "【本批用户消息（按发送顺序）】\n" + "\n".join(parts)
            # 选曲/回忆使用原始用户文本（不带编号前缀），保证显式点歌命令能正确匹配
            query = "\n".join(raw_parts)
        # 长期回忆
        recall = None
        try:
            if cancelled():
                raise asyncio.CancelledError
            recall = await self.memory.recall(query, exclude_round_ids={round_id})
            if not recall.available and recall.reason and self.config.settings.get("memory.recall_enabled", False):
                notify("memory.unavailable", reason=recall.reason, round_id=round_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.info("回忆失败：%s", type(exc).__name__)
        knowledge = ""
        singing_context = ""
        singing_required = False
        selection: SingingSelection | None = None
        segment: SingingSegment | None = None
        if not proactive:
            if cancelled():
                raise asyncio.CancelledError
            try:
                plan = await self.singing.prepare(query, endpoint=function)
            except Exception as exc:  # noqa: BLE001
                log.info("点歌规划失败：%s", type(exc).__name__)
                plan = None
            if plan is not None:
                singing_context = plan.context or ""
                if plan.kind == "sing" and plan.segment is not None and plan.selection is not None:
                    singing_required = True
                    selection = plan.selection
                    segment = plan.segment
                elif plan.kind in {"no_sing", "no_match", "clarify"}:
                    singing_context = plan.context or ""
            knowledge = self.singing.knowledge_context(query)
        # 点歌可能长时间等待。最后一次等待结束后再核验材料，同步组装并提交聊天。
        memory_text = self.memory.revalidate(recall).render() if recall is not None else ""
        extra_knowledge = "\n".join(part for part in (memory_text, knowledge) if part)
        conversation_history = self.maintenance.render_history()
        template = self.prompts.reply_template("reply_agentluo")
        now = beijing_now()
        if proactive and (holiday := _FIXED_HOLIDAYS.get((now.month, now.day))):
            reply_topic += f"\n今天是{holiday}。如果和刚才的话题有关，可以自然提起。不要据此推断用户身份、假期或庆祝安排。"
        messages = template.render(
            character_persona=self.prompts.character_persona,
            speaking_style=self.prompts.speaking_style,
            address_instruction=address_instruction,
            user_persona=(self.db.get_profile().get("description") or "（暂无画像）")[:PROFILE_LIMIT],
            preference_context=preference_context,
            extra_knowledge=extra_knowledge or "无",
            singing_context=singing_context,
            singing_required=singing_required,
            current_time=now.strftime("%Y-%m-%d %H:%M"),
            conversation_history=conversation_history,
            proactive=proactive,
            reply_topic=reply_topic,
        )
        return messages, selection, segment

    async def stream(
        self, round_id: str, inputs: list[dict[str, Any]], *, proactive: bool,
        cancelled: Callable[[], bool], notify: Callable[..., None],
    ) -> AsyncIterator[ReplyDraft | SingingSelection]:
        chat = self.config.endpoint("chat")
        messages, selection, segment = await self._context(round_id, inputs, proactive, cancelled, notify)
        if cancelled():
            raise asyncio.CancelledError
        if not chat.ready:
            raise ModelNotReady("聊天模型尚未就绪，请先在设置中配置并验证聊天模型")
        parser = StreamingReplyParser(self.tone_mapper, segment=segment)

        def resolve(items):
            for item in items:
                if cancelled():
                    raise asyncio.CancelledError
                if isinstance(item, SingingCue):
                    if selection is not None:
                        yield selection
                else:
                    yield item

        async for delta in self.client.chat_stream("chat", messages, endpoint=chat):
            if cancelled():
                raise asyncio.CancelledError
            for part in resolve(parser.feed(delta)):
                yield part
        for part in resolve(parser.finish()):
            yield part
