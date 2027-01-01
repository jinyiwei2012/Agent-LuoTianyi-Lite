from __future__ import annotations

import asyncio
import logging
import queue
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agentluo_lite.infrastructure.events import EventBus
from agentluo_lite.infrastructure.lifecycle import run_settled

_AUDIO_SUFFIXES = {".wav", ".mp3", ".pcm"}


class _Protection:
    """清理期间的音频保护集合；事件线程不阻塞，工作线程在删除决定中合并新事件。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._protected: set[str] = set()

    def record(self, message_id: str) -> None:
        # 事件线程不能等待工作线程可能阻塞的 unlink；抢不到锁时先排队，等下一次删除决定合并。
        if self._lock.acquire(blocking=False):
            try:
                self._protected.add(message_id)
            finally:
                self._lock.release()
        else:
            self._pending.put(message_id)

    @contextmanager
    def locked(self) -> Iterator[set[str]]:
        with self._lock:
            while True:
                try:
                    self._protected.add(self._pending.get_nowait())
                except queue.Empty:
                    break
            yield self._protected

    def is_protected(self, message_id: str) -> bool:
        with self.locked() as protected:
            return message_id in protected


@dataclass
class ProfileCache:
    """当前档案的朗读缓存，清理完成后通知界面刷新占用量。"""

    root: Path
    events: EventBus
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    revision: int = field(default=0, init=False)
    retained_ids: list[str] = field(default_factory=list, init=False)

    def cache_size(self) -> int:
        size = 0
        for child in self.root.rglob("*"):
            try:
                if not child.is_symlink() and child.is_file():
                    size += child.stat().st_size
            except FileNotFoundError:
                continue  # 正在清理或临时音频刚提交。
        return size

    async def clear_cache(self, *, writing: Callable[[], bool]) -> dict[str, Any]:
        async with self._lock:
            # 扫描和删除都在工作线程中执行。扫描期间新交付的消息可能已经开始写临时流；
            # 删除期间收到的交付/发布事件也不能使用启动前快照，工作线程在最终删除决定里复合并复查。
            protection = _Protection()
            published: set[str] = set()

            def observe(event: dict[str, Any]) -> None:
                row = event.get("message") or {}
                if event["type"] == "present_segment":
                    protection.record(row["id"])
                elif event["type"] == "message.updated" and row.get("replay_path"):
                    published.add(row["id"])
                    protection.record(row["id"])

            unsubscribe = self.events.subscribe(observe)
            try:
                files = await run_settled(lambda: list(self.root.rglob("*")))
                freed, failed, retained, deleted = await run_settled(
                    self._remove_files, files, writing(), protection,
                )
            finally:
                unsubscribe()
            self.revision += 1
            # Flash 在文件提交和消息更新之间还需送出末帧。迟到的更新不能恢复已删除的文件。
            self.retained_ids = sorted(retained | (published - deleted))
            await self.events.emit("cache.cleared", freed=freed, failed=failed,
                                   cache_revision=self.revision, retained_ids=self.retained_ids)
            return {"freed": freed, "failed": failed}

    def _remove_files(
        self, files: list[Path], writing: bool, protection: _Protection,
    ) -> tuple[int, int, set[str], set[str]]:
        freed = failed = 0
        retained: set[str] = set()
        deleted: set[str] = set()
        for child in files:
            audio = child.with_suffix("") if child.suffix == ".tmp" else child
            audio_id = audio.stem if audio.parent == self.root / "tts" else None
            is_audio = child.parent == self.root / "tts" and child.suffix in _AUDIO_SUFFIXES
            if writing and child.suffix == ".tmp":
                if audio_id is not None:
                    retained.add(audio_id)
                continue
            if audio_id is not None and protection.is_protected(audio_id):
                retained.add(audio_id)
                continue
            if writing and is_audio:
                # 未结束的聊天可能在提交文件与发送 message.updated 之间，清理看不到此前事件。
                retained.add(child.stem)
                continue
            try:
                if child.is_symlink() or not child.is_file():
                    continue
                size = child.stat().st_size
                # 读取元数据后仍可能有事件到达：在同一把锁里复查并开始 unlink。
                # 事件线程争不到锁时只排队，不阻塞主循环等待可能很慢的 unlink。
                with protection.locked() as protected:
                    if audio_id is not None and audio_id in protected:
                        retained.add(audio_id)
                        continue
                    child.unlink()
                freed += size
                if is_audio:
                    deleted.add(child.stem)
            except FileNotFoundError:
                continue
            except OSError as exc:
                failed += 1
                if is_audio:
                    retained.add(child.stem)
                logging.getLogger(__name__).warning("清理缓存失败：%s", type(exc).__name__)
        return freed, failed, retained, deleted
