from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from agentluo_lite.infrastructure.models.config import Endpoint


@dataclass
class ActiveRound:
    round_id: str
    inputs: list[dict[str, Any]]
    tts_endpoint: Endpoint | None = field(repr=False)
    proactive: bool = False
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=32))
    generation_task: asyncio.Task | None = None
    delivery_task: asyncio.Task | None = None
    first_delivered: bool = False
    cancelled: bool = False
    sound_stopped: bool = False
    generation_error: str | None = None
    segment_index: int = 0
    synth_task: asyncio.Task | None = None
    play_future: asyncio.Future | None = None
    current_play_id: str | None = None
    finished: bool = False
    settlement_task: asyncio.Task | None = None

    def playback_ended(self, play_id: str, status: str) -> None:
        if self.current_play_id != play_id or self.play_future is None or self.play_future.done():
            return
        self.play_future.set_result(status if status in {"completed", "stopped", "failed"} else "failed")

    async def wait_play(self, play_id: str) -> str:
        if self.play_future is None:
            return "completed"
        try:
            status = await asyncio.wait_for(asyncio.shield(self.play_future), timeout=900.0)
        except asyncio.TimeoutError:
            status = "failed"
        except asyncio.CancelledError:
            raise
        if self.current_play_id == play_id:
            self.current_play_id = None
            self.play_future = None
        return str(status)

    def stop_sound(self) -> str | None:
        self.sound_stopped = True
        play_id = None
        if self.play_future is not None and not self.play_future.done():
            self.play_future.set_result("stopped")
            play_id = self.current_play_id
        self.current_play_id = None
        self.play_future = None
        return play_id
