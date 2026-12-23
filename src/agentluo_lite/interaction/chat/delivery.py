from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from agentluo_lite.character.cognition.prompts import ReplyDraft
from agentluo_lite.character.cognition.reply_text import (
    build_sound_content,
)
from agentluo_lite.character.skills.singing import SingingSelection, SingingService
from agentluo_lite.infrastructure.events import EventBus
from agentluo_lite.infrastructure.models.client import ModelClient, ModelError
from agentluo_lite.infrastructure.models.config import ModelConfigService
from agentluo_lite.infrastructure.storage.chat_db import ChatDB
from agentluo_lite.infrastructure.timeutil import now_iso
from agentluo_lite.infrastructure.tts_timing import TtsTiming

from .round import ActiveRound

log = logging.getLogger(__name__)


@dataclass
class SegmentDelivery:
    """提交一个回复片段，按当前窗口和播放状态交付声音。"""

    db: ChatDB
    events: EventBus
    config: ModelConfigService
    client: ModelClient
    singing: SingingService
    expression_map: dict[str, str]
    tts_cache_dir: Path
    tts_reference_loader: Callable[[str], tuple[bytes, str, str]] | None
    message_view: Callable[[dict[str, Any]], dict[str, Any]]
    exiting: Callable[[], bool]
    in_tray: Callable[[], bool]

    async def _present_segment(
        self,
        rt: ActiveRound,
        *,
        kind: str,
        content: str,
        model_content: str,
        tone: str,
        expression: str,
        expression_id: str,
        notify_body: str,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if rt.cancelled or self.exiting():
            return None
        rt.segment_index += 1
        message_id = str(uuid.uuid4())
        extra = {"meta_json": json.dumps(meta, ensure_ascii=False)} if meta is not None else {}
        row = self.db.add_message(
            id=message_id, role="assistant", kind=kind, content=content, model_content=model_content,
            round_id=rt.round_id, segment_index=rt.segment_index, tone=tone, expression=expression,
            status="displayed", created_at=now_iso(), **extra,
        )
        rt.first_delivered = True
        await self.events.emit(
            "present_segment", round_id=rt.round_id, message=self.message_view(row), expression_id=expression_id,
        )
        if self.in_tray():
            await self.events.emit("tray_notify", title="洛天依", body=notify_body)
        return row

    def _sound_suppressed(self, rt: ActiveRound) -> bool:
        return rt.sound_stopped or self.in_tray() or self.exiting()

    async def deliver_say(self, rt: ActiveRound, draft: ReplyDraft) -> None:
        timing = TtsTiming(segment=rt.segment_index + 1)
        row = await self._present_segment(
            rt,
            kind="text",
            content=draft.content,
            model_content=draft.sound_content,
            tone=draft.tone,
            expression=draft.expression,
            expression_id=self.expression_map.get(draft.expression, "normal"),
            notify_body=draft.content[:80],
        )
        if row is None:
            return
        await self._maybe_speak(rt, row, draft.sound_content, draft.tone, timing)

    async def deliver_sing(self, rt: ActiveRound, selection: SingingSelection) -> None:
        content = f"♪《{selection.title}》· {selection.segment_name}"
        meta = {"sing": {"song_id": selection.song_id, "title": selection.title, "segment_id": selection.segment_id, "segment_name": selection.segment_name, "audio_path": selection.audio_path, "duration_ms": selection.duration_ms}}
        row = await self._present_segment(
            rt,
            kind="sing",
            content=content,
            model_content=content,
            tone="happy",
            expression="唱歌",
            expression_id="sing",
            notify_body=content,
            meta=meta,
        )
        if row is None:
            return
        # 点唱不受关闭自动朗读影响，但驻留/停止时同样静音，也不记入最近演唱
        if self._sound_suppressed(rt):
            return
        lines = [{"start_ms": line.start_ms, "end_ms": line.end_ms, "text": line.text} for line in selection.lines]
        await self._play(
            rt,
            message_id=row["id"],
            kind="sing",
            audio_path=selection.audio_path,
            duration_ms=selection.duration_ms,
            lines=lines,
            expression="唱歌",
            error_text="演唱音频播放失败",
            on_started=lambda: self.singing.record_played(selection),
        )

    async def _play(
        self,
        rt: ActiveRound,
        *,
        message_id: str,
        kind: str,
        audio_path: str,
        duration_ms: int,
        lines: list[dict[str, Any]],
        expression: str | None,
        error_text: str,
        on_started: Callable[[], None] | None = None,
        timing: TtsTiming | None = None,
    ) -> None:
        play_id = str(uuid.uuid4())
        rt.current_play_id = play_id
        rt.play_future = asyncio.get_running_loop().create_future()
        metrics = {}
        if timing is not None:
            issued = timing.mark("dispatch", timing.origin)
            metrics["tts_timing"] = {"id": timing.trace_id, "origin": timing.origin, "issued": issued}
        await self.events.emit(
            "play", play_id=play_id, message_id=message_id, kind=kind, audio_path=audio_path,
            duration_ms=duration_ms, lines=lines, expression=expression, **metrics,
        )
        if on_started is not None:
            on_started()
        status = await rt.wait_play(play_id)
        if timing is not None:
            timing.mark("playback", issued, status)
        if status == "stopped":
            rt.sound_stopped = True
        elif status == "failed":
            await self.events.emit("playback.error", message_id=message_id, error=error_text)

    async def _maybe_speak(
        self, rt: ActiveRound, row: dict[str, Any], sound_text: str, tone: str, timing: TtsTiming,
    ) -> None:
        allowed = not self._sound_suppressed(rt) and self.config.auto_read() and self.config.tts_consent()
        if not allowed or not self.config.endpoint("tts").ready or self.tts_reference_loader is None:
            return
        sound = build_sound_content(sound_text)
        if not sound.strip():
            return
        message_id = row["id"]
        tts_cfg = self.config.model_cfg("tts")
        out_format = str(tts_cfg.get("format") or "wav")
        cache_path = self.tts_cache_dir / f"{message_id}.{out_format}"
        try:
            if cache_path.is_file() and cache_path.stat().st_size > 0:
                timing.mark("cache_hit", timing.origin)
                audio_path = cache_path
            else:
                rt.synth_task = asyncio.create_task(self._synthesize_audio(sound, tone, cache_path, tts_cfg, timing))
                try:
                    audio_path = await rt.synth_task
                except asyncio.CancelledError:
                    rt.synth_task = None
                    if self._sound_suppressed(rt):
                        return
                    raise
                finally:
                    rt.synth_task = None
        except Exception as exc:  # noqa: BLE001
            if self._sound_suppressed(rt):
                return
            message = str(exc)[:160] if isinstance(exc, ModelError) else f"语音合成失败（{type(exc).__name__}）"
            log.info("TTS 失败：%s", message)
            await self.events.emit("tts.error", message_id=message_id, error=message)
            return
        await self.events.emit("message.updated", message=self.message_view(row))
        if self._sound_suppressed(rt):
            return
        await self._play(
            rt,
            message_id=message_id,
            kind="say",
            audio_path=str(audio_path),
            duration_ms=0,
            lines=[],
            expression=row.get("expression"),
            error_text="语音播放失败",
            timing=timing,
        )

    async def _synthesize_audio(
        self, text: str, tone: str, cache_path: Path, tts_cfg: dict[str, Any], timing: TtsTiming,
    ) -> Path:
        if self.tts_reference_loader is None:
            raise ModelError("缺少参考音频")
        with timing.measure("reference"):
            reference = await asyncio.to_thread(self.tts_reference_loader, tone)
            audio_bytes, mime, _name = reference
        if self.exiting():
            raise asyncio.CancelledError
        fmt = str(tts_cfg.get("format") or "wav")
        blob = await self.client.synthesize_tts(
            text, audio_bytes, mime, output_format=fmt, timing=timing,
            sample_rate=int(tts_cfg.get("sample_rate") or 48000), channels=int(tts_cfg.get("channels") or 1),
            rate=float(tts_cfg.get("rate") or 1.0),
        )
        if len(blob) < 44:
            raise ModelError("TTS 音频无效")
        with timing.measure("cache_write"):
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.with_name(cache_path.name + ".tmp")
            tmp.write_bytes(blob)
            tmp.replace(cache_path)
        return cache_path
