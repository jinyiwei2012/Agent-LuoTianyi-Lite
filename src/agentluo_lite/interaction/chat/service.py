"""本地单会话聊天协调器：同批等待、逐段交付、真实播放终态放行、可打断边界与退出规则。"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from agentluo_lite.character.cognition.generation import ReplyGenerator
from agentluo_lite.character.cognition.prompts import PromptLibrary
from agentluo_lite.character.cognition.reply_text import (
    ToneMapper,
)
from agentluo_lite.character.memory.maintenance import MaintenanceService
from agentluo_lite.character.memory.service import MemoryService
from agentluo_lite.character.skills.singing import SingingSelection, SingingService
from agentluo_lite.infrastructure.events import EventBus
from agentluo_lite.infrastructure.lifecycle import run_settled
from agentluo_lite.infrastructure.models.client import ModelClient, ModelError
from agentluo_lite.infrastructure.models.config import Endpoint, ModelConfigService
from agentluo_lite.infrastructure.platform.paths import ProfilePaths
from agentluo_lite.infrastructure.storage.chat_db import ChatDB
from agentluo_lite.infrastructure.storage.media import MediaError, MediaStore
from agentluo_lite.infrastructure.textutil import row_meta
from agentluo_lite.infrastructure.timeutil import local_iso, now_iso
from agentluo_lite.interaction.touch import TouchService

from . import timing
from .delivery import SegmentDelivery
from .round import ActiveRound

log = logging.getLogger(__name__)

class ChatService:
    def __init__(
        self,
        *,
        profile: ProfilePaths,
        cache_dir: Path,
        db: ChatDB,
        memory: MemoryService,
        maintenance: MaintenanceService,
        config: ModelConfigService,
        client: ModelClient,
        prompts: PromptLibrary,
        media: MediaStore,
        singing: SingingService,
        touch: TouchService,
        events: EventBus,
        tts_reference_loader: Callable[[str], tuple[bytes, str, str]] | None = None,
        clock: Callable[[], float] | None = None,
        pause_guard: Callable[[], bool] | None = None,
        begin_round: Callable[[], None] | None = None,
    ) -> None:
        self.profile = profile
        self.db = db
        self.memory = memory
        self.maintenance = maintenance
        self.config = config
        self.client = client
        self.prompts = prompts
        self.media = media
        self.singing = singing
        self.touch_service = touch
        self.events = events
        self._begin_round = begin_round
        self._pause_guard = pause_guard or (lambda: False)
        self.tts_cache_dir = Path(cache_dir) / "tts"
        self.tts_cache_dir.mkdir(parents=True, exist_ok=True)
        self._clock = clock or time.monotonic
        self.generator = ReplyGenerator(
            config, memory, singing, maintenance, prompts, db, client, ToneMapper(prompts.tone_mapping)
        )
        self._expression_map = self._load_expression_map()
        self._wake = asyncio.Event()
        self._driver_task: asyncio.Task | None = None
        self._maintenance_tasks: set[asyncio.Task] = set()
        self._finalizer_tasks: set[asyncio.Task] = set()
        self._retired_tasks: set[asyncio.Task] = set()
        self._cancelled_tasks: set[asyncio.Task] = set()
        self._admission_lock = asyncio.Lock()
        self._shutdown_task: asyncio.Task | None = None
        self._shutdown_complete = False
        self._pending: list[dict[str, Any]] = []
        self._image_tasks: dict[str, asyncio.Task] = {}
        self._current: ActiveRound | None = None
        self._last_input_at: float | None = None
        self._last_typing_at: float | None = None
        self._typing_active = False
        self._picker_open = False
        self._picker_opened_at: float | None = None
        self._tray = False
        self._exiting = False
        self.delivery = SegmentDelivery(
            db=db, events=events, config=config, client=client, singing=singing,
            expression_map=self._expression_map, tts_cache_dir=self.tts_cache_dir,
            tts_reference_loader=tts_reference_loader, message_view=self.message_view,
            exiting=lambda: self._exiting, in_tray=lambda: self._tray,
        )
        # proactive
        self._proactive_opportunity = False
        self._proactive_idle_since: float | None = None
        self._started = False

    def _load_expression_map(self) -> dict[str, str]:
        path = self.prompts.assets_dir / "live2d" / "interface_config.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return dict(data.get("expression_projection") or {})
        except (OSError, ValueError):
            return {"微笑脸": "normal", "生气脸": "angry", "呆呆脸": "dumb", "害怕脸": "fear", "难过脸": "sad", "温柔脸": "ease", "喜欢脸": "like", "卖萌": "moemoe", "唱歌": "sing"}

    # ------------------------------------------------------------------ 生命周期
    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._recover_interrupted()
        self._driver_task = asyncio.create_task(self._driver(), name="chat-driver")

    def _cancel_once(self, task: asyncio.Task | None) -> None:
        """同一 owned 任务只发起一次取消，避免多次取消打断其 finally 清理。"""
        if task is None or task.done() or task in self._cancelled_tasks:
            return
        self._cancelled_tasks.add(task)
        task.add_done_callback(self._cancelled_tasks.discard)
        task.cancel()

    async def _cancel_and_await(self, tasks: list[asyncio.Task | None]) -> None:
        """取消（若尚未取消）并等待本服务拥有的任务；跳过当前任务避免自等待。"""
        current = asyncio.current_task()
        owned = [task for task in tasks if task is not None and task is not current and not task.done()]
        for task in owned:
            self._cancel_once(task)
        if owned:
            await asyncio.gather(*owned, return_exceptions=True)

    @staticmethod
    async def _wait_task(task: asyncio.Task, *, propagate_error: bool = False) -> None:
        """等待任务真正结束；外部取消不取消该任务，结算后再抛出。"""
        interrupted = False
        failure: BaseException | None = None
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if task.done():
                    break
                interrupted = True
            except BaseException as exc:  # noqa: BLE001
                failure = exc
                if task.done():
                    break
        if task.done() and not task.cancelled():
            try:
                exc = task.exception()
            except BaseException as err:  # noqa: BLE001
                exc = err
            if exc is not None:
                failure = exc
        if interrupted:
            raise asyncio.CancelledError
        if propagate_error and failure is not None:
            raise failure

    def _is_owned_task(self, task: asyncio.Task | None) -> bool:
        if task is None:
            return False
        if task is self._driver_task:
            return True
        if task in self._finalizer_tasks or task in self._retired_tasks or task in self._maintenance_tasks:
            return True
        if task in self._image_tasks.values():
            return True
        rt = self._current
        return rt is not None and task in {
            rt.generation_task,
            rt.delivery_task,
            rt.synth_task,
            rt.settlement_task,
        }

    def begin_shutdown(self) -> None:
        """同步静默：立即阻断新请求/交付/生成，只取消远端任务，不取消本地收尾写入。"""
        if self._exiting:
            return
        self._exiting = True
        self._wake.set()
        for task in list(self._maintenance_tasks):
            self._cancel_once(task)
        for task in list(self._image_tasks.values()):
            self._cancel_once(task)
        rt = self._current
        if rt is not None:
            rt.cancelled = True
            self._stop_sound(rt)
            for task in (rt.generation_task, rt.synth_task, rt.delivery_task):
                self._cancel_once(task)
                # 结算收尾可能先清空 _current；这些已取消的远端任务仍归 shutdown 等待
                self._track_retired_task(task)

    def has_unfinished_work(self) -> bool:
        """当前轮次、待处理输入、图片理解、本地收尾写入或退役任务尚未结算。"""
        if self._current is not None or self._pending:
            return True
        if any(not task.done() for task in self._image_tasks.values()):
            return True
        if any(not task.done() for task in self._finalizer_tasks):
            return True
        return any(not task.done() for task in self._retired_tasks)

    async def settle_background_writes(self) -> None:
        """只等待本地收尾写入完成，不等待仍活动的生成或播放。"""
        current = asyncio.current_task()
        interrupted = False
        while True:
            pending = [task for task in self._finalizer_tasks if task is not current and not task.done()]
            if not pending:
                break
            for task in pending:
                try:
                    await self._wait_task(task)
                except asyncio.CancelledError:
                    interrupted = True
        if interrupted:
            raise asyncio.CancelledError

    def _schedule_settlement(self, rt: ActiveRound, *, cancelled: bool) -> asyncio.Task | None:
        if rt.settlement_task is not None:
            return rt.settlement_task
        if rt.finished:
            return None
        coro = self._finalize_cancelled(rt) if cancelled else self._finalize_round(rt)
        task = asyncio.create_task(coro, name=f"chat-settle-{rt.round_id[:8]}")
        rt.settlement_task = task
        self._finalizer_tasks.add(task)

        def _done(finished: asyncio.Task) -> None:
            self._finalizer_tasks.discard(finished)
            if not finished.cancelled():
                finished.exception()

        task.add_done_callback(_done)
        return task

    def _track_retired_task(self, task: asyncio.Task | None) -> None:
        if task is None or task.done() or task in self._retired_tasks:
            return
        self._retired_tasks.add(task)

        def _done(finished: asyncio.Task) -> None:
            self._retired_tasks.discard(finished)
            if not finished.cancelled():
                finished.exception()

        task.add_done_callback(_done)

    async def _shutdown_impl(self) -> None:
        try:
            self.begin_shutdown()
            await self._cancel_and_await(list(self._maintenance_tasks))
            rt = self._current
            if rt is not None:
                # 只取消生成/播放任务；已开始的本地收尾由独立任务完整执行。
                await self._cancel_and_await([rt.generation_task, rt.delivery_task, rt.synth_task])
                settlement = rt.settlement_task
                if settlement is None and not rt.finished:
                    await self._finalize_exit_round(rt)
                elif settlement is not None:
                    await self._wait_task(settlement)
                if self._current is rt and rt.finished:
                    self._current = None
            # 待处理但未消费的用户消息：标记未答复
            for item in list(self._pending):
                self._mark_unanswered(item["id"])
            self._pending.clear()
            await self._cancel_and_await(list(self._image_tasks.values()))
            self._image_tasks.clear()
            driver = self._driver_task
            await self._cancel_and_await([driver])
            self._driver_task = None
            for task in list(self._retired_tasks):
                await self._wait_task(task)
            await self.settle_background_writes()
        finally:
            self._shutdown_complete = True

    async def shutdown(self) -> None:
        current = asyncio.current_task()
        if current is self._shutdown_task:
            return
        if current is not None and self._is_owned_task(current):
            self.begin_shutdown()
            return
        if self._shutdown_complete:
            return
        task = self._shutdown_task
        if task is None:
            self.begin_shutdown()
            task = asyncio.create_task(self._shutdown_impl(), name="chat-shutdown")
            self._shutdown_task = task
        await self._wait_task(task, propagate_error=True)

    # ------------------------------------------------------------------ 对外命令
    def _recover_interrupted(self) -> None:
        # 兼容旧版桌面端没有 awaiting_reply 的未完成图片。启动不重发识图请求。
        # 只按字段名筛选候选，具体状态交给 row_meta 解析，避免依赖 JSON 的空格格式。
        rows = self.db.query("""SELECT m.* FROM messages m WHERE m.role='user'
            AND m.read_only=0 AND m.history_only=0 AND (m.meta_json LIKE '%"awaiting_reply"%'
            OR (m.kind='image' AND m.meta_json LIKE '%"pending"%'))""")
        live = {item["id"] for item in self._pending}
        for row in rows:
            if row["id"] in live:
                continue
            meta = row_meta(row)
            pending = meta.get("image_status") == "pending"
            if not meta.pop("awaiting_reply", False) and not pending:
                continue
            if pending:
                meta["image_status"] = "failed"
            batch = self.db.messages_for_round(row["round_id"]) if row["round_id"] else []
            if not any(m["role"] == "assistant" for m in batch) and not meta.get("no_reply"):
                meta.update(unanswered=True, interrupted=True)
            self.db.update_message(row["id"], meta_json=json.dumps(meta, ensure_ascii=False))

    async def send_text(self, text: str) -> dict[str, Any]:
        if self._exiting:
            raise RuntimeError("程序正在退出")
        content = (text or "").strip()
        if not content:
            raise ValueError("消息内容不能为空")
        if len(content) > 8000:
            raise ValueError("消息过长")
        async with self._admission_lock:
            if self._exiting:
                raise RuntimeError("程序正在退出")
            message_id = str(uuid.uuid4())
            ts = now_iso()
            row = self.db.add_message(
                id=message_id, role="user", kind="text", content=content, model_content=content,
                status="displayed", created_at=ts,
                meta_json=json.dumps({"awaiting_reply": True}),
            )
            await self._accept_input(row)
            return {"message_id": message_id, "seq": row["seq"]}

    async def send_image(self, path: str, original_name: str | None = None) -> dict[str, Any]:
        if self._exiting:
            raise RuntimeError("程序正在退出")
        source = Path(path)
        if not source.is_file():
            raise MediaError("选择的图片文件不存在")
        # 排队、读取原件和处理识图副本都可能等待，不能把已接纳的图片转交给后来配置的服务。
        endpoint = self.config.endpoint("image")
        media = self.media
        display_name = original_name or source.name
        async with self._admission_lock:
            if self._exiting:
                raise RuntimeError("程序正在退出")
            data = await run_settled(source.read_bytes)
            if self._exiting:
                raise RuntimeError("程序正在退出")
            if self._pause_guard():
                raise RuntimeError("正在备份或恢复档案，请稍候再试")
            record = await run_settled(
                media.save_image_original,
                data,
                display_name,
                on_cancel_result=lambda saved: media.delete(saved["id"]),
            )
            record_id = str(record["id"])
            accepted = False
            try:
                if self._exiting:
                    raise RuntimeError("程序正在退出")
                if self._pause_guard():
                    raise RuntimeError("正在备份或恢复档案，请稍候再试")
                message_id = str(uuid.uuid4())
                ts = now_iso()
                row = self.db.add_message(
                    id=message_id, role="user", kind="image", content="[图片]", model_content="",
                    media_id=record_id, status="displayed", created_at=ts,
                    meta_json=json.dumps({"image_status": "pending", "awaiting_reply": True}),
                )
                accepted = True
                await self._accept_input(row, image_endpoint=endpoint)
                return {"message_id": message_id, "seq": row["seq"], "media_id": record_id}
            finally:
                if not accepted:
                    media.delete(record_id)

    async def _accept_input(self, row: dict[str, Any], *, image_endpoint: Endpoint | None = None) -> None:
        now = self._clock()
        self._last_input_at = now
        self._typing_active = False
        self._picker_open = False
        self._picker_opened_at = None
        if image_endpoint is None and self.config.proactive_enabled():
            self._proactive_opportunity = True
        self._proactive_idle_since = None
        self._pending.append(row)
        if image_endpoint is not None:
            task = asyncio.create_task(self._describe_image(row["id"], str(row["media_id"]), image_endpoint))
            self._image_tasks[row["id"]] = task
            task.add_done_callback(lambda _t, mid=row["id"]: self._image_task_done(mid))
        try:
            await self._emit("message.accepted", message=self.message_view(row))
        finally:
            if self._current is not None and not self._current.first_delivered:
                self._interrupt_pre_delivery(self._current)
            self._wake.set()

    def _image_task_done(self, message_id: str) -> None:
        self._image_tasks.pop(message_id, None)
        self._wake.set()

    async def _describe_image(self, message_id: str, media_id: str, endpoint: Endpoint) -> None:
        if self._exiting:
            return
        row = self.db.get_message(message_id)
        if row is None or self._exiting:
            return
        media = self.media
        if not endpoint.ready:
            self._set_image_result(message_id, None, "未配置图片理解模型")
            return
        try:
            data_url = await run_settled(media.image_data_url_for_model, media_id)
            if self._exiting:
                return
            prompt = self.prompts.template_text("vision_interaction_prompt")
            description = (await self.client.describe_image(prompt, data_url, timeout=120.0, endpoint=endpoint)).strip()
            if self._exiting:
                return
            if not description:
                raise ModelError("图片理解返回空内容")
            self._set_image_result(message_id, description[:4000], None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            if self._exiting:
                return
            log.info("图片理解失败：%s", type(exc).__name__)
            self._set_image_result(message_id, None, "图片理解失败")

    def _set_image_result(self, message_id: str, description: str | None, error: str | None) -> None:
        row = self.db.get_message(message_id)
        if row is None:
            return
        meta = dict(row_meta(row))
        meta["image_status"] = "described" if description else "failed"
        if description:
            meta["image_description"] = description
            if self.config.proactive_enabled():
                self._proactive_opportunity = True
        if error:
            meta["image_error"] = error
        model_content = f"[一张图片]:{description}" if description else ""
        self.db.update_message(message_id, model_content=model_content, meta_json=json.dumps(meta, ensure_ascii=False))
        updated = self.db.get_message(message_id)
        if updated is not None:
            self._emit_nowait("message.updated", message=self.message_view(updated))
        self._wake.set()

    async def input_state(self, state: str) -> dict[str, Any]:
        now = self._clock()
        if state == "typing":
            self._typing_active = True
            self._last_typing_at = now
            if self._current is not None and not self._current.first_delivered:
                self._interrupt_pre_delivery(self._current)
        elif state == "picker_open":
            self._picker_open = True
            self._picker_opened_at = now
            self._typing_active = False
            if self._current is not None and not self._current.first_delivered:
                self._interrupt_pre_delivery(self._current)
        elif state == "picker_cancel":
            self._picker_open = False
            self._picker_opened_at = None
        self._wake.set()
        return {"ok": True}

    @property
    def active_round(self) -> str | None:
        return self._current.round_id if self._current and not self._current.finished else None

    async def stop_playback(self, *, expected_play_id: str | None = None) -> dict[str, Any]:
        if self._current is not None and (expected_play_id is None or self._current.current_play_id == expected_play_id):
            self._stop_sound(self._current)
        return {"ok": True}

    async def playback_ended(self, play_id: str, status: str) -> None:
        if self._current is not None:
            self._current.playback_ended(play_id, status)

    async def set_window_state(self, state: str) -> None:
        self._tray = state == "tray"
        if self._tray and self._current is not None:
            self._stop_sound(self._current)
        self._wake.set()

    async def touch(self, area: str) -> dict[str, Any]:
        reaction = self.touch_service.react(area)
        await self._emit("avatar.expression", expression=reaction["expression"], expression_id=reaction["expression"])
        audio_busy = self._current is not None and self._current.current_play_id is not None
        sound = not self._tray and not audio_busy and not self._exiting and bool(reaction["audio_path"])
        if sound:
            play_id = str(uuid.uuid4())
            await self._emit(
                "play", play_id=play_id, message_id=None, kind="touch", audio_path=reaction["audio_path"],
                duration_ms=0, lines=[], expression=reaction["expression"],
            )
        return {"ok": True, "area": area, "expression": reaction["expression"], "sound": sound}

    def set_proactive_enabled(self, enabled: bool) -> None:
        if not enabled:
            self._proactive_opportunity = False
            self._proactive_idle_since = None
        self._wake.set()

    # ------------------------------------------------------------------ 视图
    def cached_tts_path(self, message_id: str) -> str:
        # 归档中的消息编号来自外部，不能解释为相对路径。
        if not message_id or Path(message_id).name != message_id or ":" in message_id:
            return ""
        for fmt in ("wav", "mp3", "pcm"):
            path = self.tts_cache_dir / f"{message_id}.{fmt}"
            try:
                if path.is_file() and path.stat().st_size:
                    return str(path)
            except FileNotFoundError:
                continue  # 清理线程在两次查询之间删除了文件。
        return ""

    def message_view(self, row: dict[str, Any]) -> dict[str, Any]:
        meta = row_meta(row)
        media = self.media.view(row["media_id"]) if row.get("media_id") else None
        return {
            "id": row["id"],
            "seq": row["seq"],
            "role": row["role"],
            "kind": row["kind"],
            "content": row["content"],
            "media": media,
            "replay_path": self.cached_tts_path(row["id"]) if row["role"] == "assistant" and row["kind"] == "text" else "",
            "media_id": row.get("media_id"),
            "round_id": row.get("round_id"),
            "segment_index": row.get("segment_index"),
            "tone": row.get("tone"),
            "expression": row.get("expression"),
            "expression_id": self._expression_map.get(str(row.get("expression") or ""), "normal") if row.get("role") == "assistant" else None,
            "status": row.get("status"),
            "read_only": bool(row.get("read_only")),
            "meta": meta,
            "created_at": row["created_at"],
            "local_time": local_iso(row["created_at"]),
        }

    def history_page(self, *, before_seq: int | None = None, limit: int = 60) -> dict[str, Any]:
        limit = max(1, min(int(limit), 200))
        rows = self.db.list_messages(limit=limit + 1, before_seq=before_seq)
        has_more = len(rows) > limit
        rows = rows[-limit:]
        return {"messages": [self.message_view(r) for r in rows], "has_more": has_more}

    # ------------------------------------------------------------------ 驱动循环
    def _deadline(self) -> float | None:
        if not self._pending:
            return None
        return timing.input_deadline(
            self._last_input_at,
            self._last_typing_at if self._typing_active else None,
            self._picker_opened_at if self._picker_open else None,
        )

    def _next_timeout(self) -> float:
        now = self._clock()
        if self._pause_guard():
            return 0.2
        timeouts: list[float] = []
        deadline = self._deadline()
        if deadline is not None:
            timeouts.append(max(0.0, deadline - now))
        if self._can_proactive():
            if self._proactive_idle_since is not None:
                elapsed = now - self._proactive_idle_since
                timeouts.append(timing.proactive_delay(elapsed))
        return min(timeouts) if timeouts else 1.0

    def _can_proactive(self) -> bool:
        return (
            not self._exiting
            and self._current is None
            and not self._pending
            and self._proactive_opportunity
            and self.config.proactive_enabled()
        )

    async def _driver(self) -> None:
        while not self._exiting:
            try:
                self._tick()
                timeout = min(max(self._next_timeout(), 0.02), 1.0)
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=timeout)
                except asyncio.TimeoutError:
                    pass
                self._wake.clear()
            except asyncio.CancelledError:
                break
            except Exception:  # noqa: BLE001
                log.exception("聊天驱动循环异常")
                await asyncio.sleep(0.2)

    def _tick(self) -> None:
        if self._exiting or self._pause_guard():
            return
        now = self._clock()
        if self._current is not None and self._current.finished:
            self._current = None
        if self._current is None and self._pending:
            deadline = self._deadline()
            ready = deadline is None or now >= deadline
            pending_ids = {item["id"] for item in self._pending}
            if ready and not any(mid in self._image_tasks for mid in pending_ids):
                self._start_round()
                return
        if self._current is None and not self._pending:
            if self._can_proactive():
                if self._proactive_idle_since is None:
                    self._proactive_idle_since = now
                elapsed = now - self._proactive_idle_since
                if timing.proactive_delay(elapsed) == 0:
                    self._proactive_opportunity = False
                    self._proactive_idle_since = None
                    self._start_round(proactive=True)
            else:
                self._proactive_idle_since = None

    # ------------------------------------------------------------------ 轮次启动
    def _start_round(self, *, proactive: bool = False) -> None:
        if self._begin_round:
            self._begin_round()
        if self._current is not None:
            return
        inputs: list[dict[str, Any]] = []
        if not proactive:
            # 取数据库最新行：图片理解任务会更新模型描述与失败状态，不能用接纳时的旧快照
            raw_inputs = list(self._pending)
            self._pending.clear()
            for item in raw_inputs:
                fresh = self.db.get_message(item["id"])
                inputs.append(fresh if fresh is not None else item)
        if not proactive:
            valid = False
            for item in inputs:
                if item["kind"] == "text" and str(item.get("content") or "").strip():
                    valid = True
                elif item["kind"] == "image":
                    meta = row_meta(item)
                    if meta.get("image_status") == "described":
                        valid = True
            if not valid:
                # 只有失败图片 / 无有效内容：结束本批，不生成虚构回复
                for item in inputs:
                    self._mark_batch_no_reply(item["id"])
                self._last_input_at = None
                self._wake.set()
                return
        round_id = str(uuid.uuid4())
        self.db.create_round(round_id, {"proactive": proactive})
        if not proactive:
            for item in inputs:
                self.db.update_message(item["id"], round_id=round_id)
                item["round_id"] = round_id
        rt = ActiveRound(
            round_id=round_id, inputs=inputs, proactive=proactive, tts_endpoint=self.config.automatic_read_endpoint(),
        )
        self._current = rt
        self._emit_nowait("chat.state", state="thinking", round_id=round_id)
        rt.generation_task = asyncio.create_task(self._generate_round(rt), name=f"chat-gen-{round_id[:8]}")
        rt.delivery_task = asyncio.create_task(self._deliver_round(rt), name=f"chat-deliver-{round_id[:8]}")
        self._last_input_at = None
        self._typing_active = False

    def _interrupt_pre_delivery(self, rt: ActiveRound) -> None:
        if rt.first_delivered or rt.cancelled or rt.finished:
            return
        rt.cancelled = True
        for task in (rt.generation_task, rt.delivery_task, rt.synth_task):
            self._cancel_once(task)
            self._track_retired_task(task)
        if rt.inputs:
            returned = []
            for item in rt.inputs:
                self.db.update_message(item["id"], round_id=None)
                item = dict(item)
                item["round_id"] = None
                returned.append(item)
            existing_ids = {p["id"] for p in self._pending}
            self._pending = [r for r in returned if r["id"] not in existing_ids] + self._pending
        self._current = None
        self._emit_nowait("chat.state", state="idle", round_id=rt.round_id)
        self._schedule_settlement(rt, cancelled=True)
        self._wake.set()

    async def _finalize_cancelled(self, rt: ActiveRound) -> None:
        if rt.finished:
            return
        try:
            try:
                self.db.finalize_round(rt.round_id, "cancelled")
                self.db.execute("UPDATE rounds SET memory_state='none' WHERE id=?", (rt.round_id,))
                if self._exiting and not rt.first_delivered:
                    for row in self.db.messages_for_round(rt.round_id):
                        if row["role"] == "user":
                            self._mark_unanswered(row["id"])
            except Exception:  # noqa: BLE001
                pass
            await self._emit("round_finished", round_id=rt.round_id, status="cancelled")
        finally:
            rt.finished = True
            if self._current is rt:
                self._current = None
            self._wake.set()

    # ------------------------------------------------------------------ 生成
    async def _generate_round(self, rt: ActiveRound) -> None:
        sentinel_pushed = False

        try:
            async for item in self.generator.stream(
                rt.round_id, rt.inputs, proactive=rt.proactive,
                cancelled=lambda: rt.cancelled or self._exiting, notify=self._emit_nowait,
            ):
                kind = "sing" if isinstance(item, SingingSelection) else "draft"
                await rt.queue.put((kind, item))
        except asyncio.CancelledError:
            rt.cancelled = True
        except Exception as exc:  # noqa: BLE001
            rt.generation_error = str(exc)[:240] if isinstance(exc, ModelError) else f"{type(exc).__name__}"
            log.info("生成轮次失败：%s", rt.generation_error)
        finally:
            try:
                if not rt.cancelled and not self._exiting:
                    await rt.queue.put(None)
                    sentinel_pushed = True
            except Exception:  # noqa: BLE001
                pass
            if not sentinel_pushed:
                try:
                    rt.queue.put_nowait(None)
                except Exception:  # noqa: BLE001
                    pass

    # ------------------------------------------------------------------ 交付
    async def _deliver_round(self, rt: ActiveRound) -> None:
        try:
            while not rt.cancelled and not self._exiting:
                item = await rt.queue.get()
                if item is None:
                    break
                kind, payload = item
                if rt.cancelled or self._exiting:
                    break
                if kind == "draft":
                    await self.delivery.deliver_say(rt, payload)
                elif kind == "sing":
                    await self.delivery.deliver_sing(rt, payload)
        except asyncio.CancelledError:
            if not rt.first_delivered:
                rt.cancelled = True
        except Exception as exc:  # noqa: BLE001
            log.warning("交付异常：%s", type(exc).__name__)
            rt.generation_error = rt.generation_error or type(exc).__name__
        finally:
            self._schedule_settlement(rt, cancelled=rt.cancelled and not rt.first_delivered)

    def _stop_sound(self, rt: ActiveRound) -> None:
        self._cancel_once(rt.synth_task)
        play_id = rt.stop_sound()
        if play_id is not None:
            self._emit_nowait("play_stop", play_id=play_id)

    # ------------------------------------------------------------------ 收尾
    async def _finalize_round(self, rt: ActiveRound) -> None:
        if rt.finished:
            return
        try:
            rows = self.db.messages_for_round(rt.round_id)
            user_rows = [r for r in rows if r["role"] == "user" and r["status"] == "displayed"]
            char_rows = [r for r in rows if r["role"] == "assistant" and r["status"] == "displayed" and r["kind"] in {"text", "sing"}]
            if self._exiting or rt.cancelled:
                status = "interrupted"
            elif rt.generation_error:
                status = "failed"
            else:
                status = "completed"
            self.db.finalize_round(rt.round_id, status)
            if rt.generation_error and not char_rows:
                for r in user_rows:
                    self._mark_unanswered(r["id"])
                if not rt.proactive:
                    await self._emit("chat.error", round_id=rt.round_id, error=rt.generation_error or "生成失败")
            else:
                for row in user_rows:
                    self._set_message_flags(row["id"], awaiting_reply=False)
                if rt.generation_error:
                    await self._emit("chat.error", round_id=rt.round_id, error=rt.generation_error or "生成中断", partial=True)
            # 本地记忆正本写入（不调用远端向量）
            if user_rows or char_rows:
                try:
                    await self.memory.write_chat_round(rt.round_id, user_rows=user_rows, character_rows=char_rows)
                except Exception as exc:  # noqa: BLE001
                    log.warning("轮次记忆写入失败：%s", type(exc).__name__)
            if not rt.proactive and char_rows:
                self.maintenance.note_round_completed()
                self._schedule_maintenance()
            await self._emit("round_finished", round_id=rt.round_id, status=status, error=rt.generation_error)
            await self._emit("chat.state", state="idle", round_id=rt.round_id)
        finally:
            rt.finished = True
            if self._current is rt:
                self._current = None
            if self._proactive_opportunity and self._proactive_idle_since is None and not self._pending and not self._exiting:
                self._proactive_idle_since = self._clock()
            self._wake.set()

    async def _finalize_exit_round(self, rt: ActiveRound) -> None:
        """退出时仅做必要本地写入：保留已提交消息、标记未答复输入、不调用摘要/画像模型。"""
        if rt.finished:
            return
        try:
            rows = self.db.messages_for_round(rt.round_id)
            user_rows = [r for r in rows if r["role"] == "user" and r["status"] == "displayed"]
            char_rows = [r for r in rows if r["role"] == "assistant" and r["status"] == "displayed"]
            if not rt.first_delivered or not char_rows:
                for r in user_rows:
                    self._mark_unanswered(r["id"])
            self.db.finalize_round(rt.round_id, "interrupted")
            if user_rows or char_rows:
                try:
                    await self.memory.write_chat_round(rt.round_id, user_rows=user_rows, character_rows=char_rows)
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            pass
        finally:
            rt.finished = True
            if self._current is rt:
                self._current = None
            self._wake.set()

    def _set_message_flags(self, message_id: str, **flags: bool) -> None:
        row = self.db.get_message(message_id)
        if row is None:
            return
        meta = row_meta(row)
        if flags.get("interrupted") and meta.get("image_status") == "pending":
            meta["image_status"] = "failed"
        for key, value in flags.items():
            meta[key] = value
        self.db.update_message(message_id, meta_json=json.dumps(meta, ensure_ascii=False))
        updated = self.db.get_message(message_id)
        if updated is not None:
            self._emit_nowait("message.updated", message=self.message_view(updated))

    def _mark_unanswered(self, message_id: str) -> None:
        self._set_message_flags(message_id, unanswered=True, interrupted=True, awaiting_reply=False)

    def _mark_batch_no_reply(self, message_id: str) -> None:
        self._set_message_flags(message_id, no_reply=True, awaiting_reply=False)

    def _schedule_maintenance(self) -> None:
        if self._exiting:
            return

        async def run() -> None:
            try:
                if self._pause_guard():
                    return
                result = await self.maintenance.run_cycle()
                if any(result.get(k) for k in ("compacted", "profile_updated")):
                    await self._emit("maintenance.updated", **{k: v for k, v in result.items() if k != "profile"})
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.info("后台维护失败：%s", type(exc).__name__)

        task = asyncio.create_task(run(), name="maintenance-cycle")
        self._maintenance_tasks.add(task)
        task.add_done_callback(self._maintenance_tasks.discard)

    def wake(self) -> None:
        self._wake.set()

    async def cancel_background_maintenance(self) -> None:
        """备份/恢复暂停期间停止后台摘要/画像写入，避免快照与设置/数据库不一致。"""
        current = asyncio.current_task()
        tasks = [task for task in self._maintenance_tasks if task is not current and not task.done()]
        for task in tasks:
            self._cancel_once(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------------ 事件
    async def _emit(self, event_type: str, **payload: Any) -> None:
        await self.events.emit(event_type, **payload)

    def _emit_nowait(self, event_type: str, **payload: Any) -> None:
        try:
            task = asyncio.create_task(self.events.emit(event_type, **payload))
            task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        except RuntimeError:
            pass
