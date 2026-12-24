from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentluo_lite.infrastructure.events import EventBus


@dataclass
class ProfileCache:
    """当前档案的朗读缓存，清理完成后通知界面刷新占用量。"""

    root: Path
    events: EventBus

    def cache_size(self) -> int:
        root = self.root
        if not root.is_dir():
            return 0
        return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())

    async def clear_cache(self, *, writing: bool = False) -> dict[str, Any]:
        # 保留服务仍在使用的目录和在写的临时流，逐个统计实际释放的文件。
        freed = failed = 0
        retained = []
        for child in self.root.rglob("*"):
            if writing and child.suffix == ".tmp":
                continue
            try:
                if child.is_symlink() or not child.is_file():
                    continue
                size = child.stat().st_size
                child.unlink()
                freed += size
            except FileNotFoundError:
                continue
            except OSError as exc:
                failed += 1
                if child.parent == self.root / "tts" and child.suffix in {".wav", ".mp3", ".pcm"}:
                    retained.append(child.stem)
                logging.getLogger(__name__).warning("清理缓存失败：%s", type(exc).__name__)
        await self.events.emit("cache.cleared", freed=freed, failed=failed, retained_ids=retained)
        return {"freed": freed, "failed": failed}
