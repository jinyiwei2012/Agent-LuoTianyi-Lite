from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agentluo_lite.infrastructure.events import EventBus
from agentluo_lite.infrastructure.lifecycle import run_settled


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
            # 扫描和删除都在工作线程中执行。扫描期间新交付的消息可能已经开始写临时流，
            # 删除期间完成的音频也不能被随后发出的清理事件误判为失效。
            started: set[str] = set()
            published: set[str] = set()

            def observe(event: dict[str, Any]) -> None:
                row = event.get("message") or {}
                if event["type"] == "present_segment":
                    started.add(row["id"])
                elif event["type"] == "message.updated" and row.get("replay_path"):
                    published.add(row["id"])

            unsubscribe = self.events.subscribe(observe)
            try:
                files = await run_settled(lambda: list(self.root.rglob("*")))
                freed, failed, retained, deleted = await run_settled(
                    self._remove_files, files, writing(), started | published,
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
        self, files: list[Path], writing: bool, protected: set[str],
    ) -> tuple[int, int, set[str], set[str]]:
        freed = failed = 0
        retained = set()
        deleted = set()
        for child in files:
            if writing and child.suffix == ".tmp":
                continue
            audio = child.with_suffix("") if child.suffix == ".tmp" else child
            if audio.parent == self.root / "tts" and audio.stem in protected:
                continue
            is_audio = child.parent == self.root / "tts" and child.suffix in {".wav", ".mp3", ".pcm"}
            try:
                if child.is_symlink() or not child.is_file():
                    continue
                size = child.stat().st_size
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
