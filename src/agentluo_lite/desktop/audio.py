"""统一音频播放器：文件播放和流式朗读共用音量、口型和播放终态。"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

import numpy as np
from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtMultimedia import QAudioBuffer, QAudioBufferOutput, QAudioFormat, QAudioOutput, QMediaPlayer

from .pcm import PcmOutput

log = logging.getLogger(__name__)


class AudioController(QObject):
    """收到核心 play 事件后播放文件或实时音频；只在自然播完或失败时回报一次终态。"""

    mouth_level = Signal(float)
    finished = Signal(str, str)  # play_id, status(completed/failed)
    progress = Signal(str, int, int)  # play_id, position_ms, duration_ms

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._pcm: PcmOutput | None = None
        self._player = QMediaPlayer(self)
        self._output = QAudioOutput(self)
        self._player.setAudioOutput(self._output)
        # 读取同一播放器解码后的音频，不二次播放或访问麦克风。
        fmt = QAudioFormat()
        fmt.setSampleRate(32000)
        fmt.setChannelCount(1)
        fmt.setSampleFormat(QAudioFormat.SampleFormat.Float)
        self._samples = QAudioBufferOutput(fmt, self)
        self._samples.audioBufferReceived.connect(self._on_samples)
        self._player.setAudioBufferOutput(self._samples)
        self._volume = 0.8
        self._output.setVolume(self._volume)
        self._current: dict[str, Any] | None = None
        self._local = False
        self._manual_stop = False
        self._reported = True
        self._player.mediaStatusChanged.connect(self._on_media_status)
        self._player.errorOccurred.connect(self._on_error)
        self._player.positionChanged.connect(self._on_position)
        self._player.durationChanged.connect(self._on_duration)
        self._player.playbackStateChanged.connect(self._on_state)

    # ------------------------------------------------------------------ 控制
    def set_volume(self, volume: float) -> None:
        self._volume = max(0.0, min(1.0, float(volume)))
        self._output.setVolume(self._volume)
        if self._pcm:
            self._pcm.sink.setVolume(self._volume)

    @property
    def volume(self) -> float:
        return self._volume

    @property
    def is_playing(self) -> bool:
        return self._pcm is not None or self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState

    @property
    def current_play_id(self) -> str:
        return str((self._current or {}).get("play_id") or "")

    def play_event(self, event: dict[str, Any]) -> None:
        if event.get("stream_rate"):
            self.stop()
            self._current = {"play_id": event["play_id"], "kind": "say", "event": event}
            self._local = self._manual_stop = self._reported = False
            self._pcm = PcmOutput(event["stream_rate"], self)
            self._pcm.level.connect(self._level)
            self._pcm.ended.connect(self._finish)
            self._pcm.start(self._volume)
            return
        self.play_file(
            str(event.get("audio_path") or ""),
            play_id=str(event.get("play_id") or ""),
            local=False,
            event=event,
        )

    def push_pcm(self, play_id: str, data: bytes) -> None:
        if self._pcm is not None and self.current_play_id == play_id:
            self._pcm.push(data)

    def _close_stream(self) -> None:
        if self._pcm is not None:
            self._pcm.close()
            self._pcm = None

    def play_local(self, path: str, *, title: str = "") -> str:
        play_id = "local-" + Path(path).stem[:24] + "-" + str(id(path))
        self.play_file(path, play_id=play_id, local=True, event={"kind": "history", "title": title})
        return play_id

    def play_file(self, path: str, *, play_id: str, local: bool, event: dict[str, Any]) -> None:
        self._manual_stop = True
        self._stop_player_silently()
        self._manual_stop = False
        target = Path(path)
        if not play_id or not path or not target.is_file():
            # 音频缺失：朗读缓存缺失不自动重新合成，直接回报失败
            self._current = {"play_id": play_id, "kind": event.get("kind")}
            self._reported = False
            self._local = local
            self._manual_stop = False
            self._player.setSource(QUrl())
            if not local and play_id:
                self._finish("failed", delay_by_event_loop=True)
            return
        self._current = {"play_id": play_id, "kind": event.get("kind"), "path": str(target), "event": event}
        self._local = local
        self._manual_stop = False
        self._reported = False
        self._player.setSource(QUrl.fromLocalFile(str(target)))
        self._player.setPosition(0)
        self._player.play()

    def stop(self, play_id: str | None = None) -> None:
        """核心要求停音（停止按钮/入托盘/切换档案）。不回报 completed。"""
        if not self._current:
            if play_id and self._current is None:
                self._player.stop()
            return
        if play_id and self._current.get("play_id") != play_id and self._current.get("play_id") not in (None, ""):
            return
        self._manual_stop = True
        self._current = None
        self._reported = True
        self._stop_player_silently()

    def _stop_player_silently(self) -> None:
        self._close_stream()
        self.mouth_level.emit(0.0)
        try:
            self._player.stop()
            self._player.setSource(QUrl())
        except Exception:  # noqa: BLE001
            pass

    def shutdown(self) -> None:
        self._manual_stop = True
        self._reported = True
        self._current = None
        self._stop_player_silently()

    # ------------------------------------------------------------------ 播放器回调
    def _finish(self, status: str, *, delay_by_event_loop: bool = False) -> None:
        if self._current is None or self._reported:
            return
        self._reported = True
        self._close_stream()
        play_id = str(self._current.get("play_id") or "")
        local = self._local
        self._current = None
        self.mouth_level.emit(0.0)
        if not local and play_id:
            if delay_by_event_loop:
                from PySide6.QtCore import QTimer

                QTimer.singleShot(0, lambda pid=play_id, st=status: self.finished.emit(pid, st))
            else:
                self.finished.emit(play_id, status)
        elif local:
            self.progress.emit(play_id, 0, 0)

    def _on_samples(self, buffer: QAudioBuffer) -> None:
        if self._pcm is not None:
            return
        if self._manual_stop or self._current is None or not buffer.frameCount():
            self.mouth_level.emit(0.0)
            return
        samples = np.frombuffer(buffer.constData(), dtype=np.float32, count=buffer.frameCount())
        self._level(float(np.sqrt(np.mean(samples * samples))))

    def _level(self, rms: float) -> None:
        if self._current is None:
            return
        timing = self._current.get("event", {}).get("tts_timing")
        if timing and not self._current.get("signal_seen"):
            now = time.perf_counter()
            first_buffer = not self._current.get("buffer_seen")
            if first_buffer:
                self._current["buffer_seen"] = True
                log.info("tts.timing id=%s stage=first_buffer from_dispatch_ms=%.2f elapsed_ms=%.2f",
                         timing["id"], (now - timing["issued"]) * 1000, (now - timing["origin"]) * 1000)
            if rms > 0.003:
                self._current["signal_seen"] = True
                log.info("tts.timing id=%s stage=first_signal from_dispatch_ms=%.2f elapsed_ms=%.2f",
                         timing["id"], (now - timing["issued"]) * 1000, (now - timing["origin"]) * 1000)
        # 略去底噪，按随包人声的均方根振幅映射到闭嘴至全开。
        self.mouth_level.emit(min(1.0, max(0.0, (rms - 0.003) * 10.0)))

    def _on_media_status(self, status: QMediaPlayer.MediaStatus) -> None:
        if self._pcm is not None or self._current is None or self._manual_stop:
            return
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._finish("completed")
        elif status == QMediaPlayer.MediaStatus.InvalidMedia:
            self._finish("failed")

    def _on_error(self, error: QMediaPlayer.Error, error_string: str = "") -> None:
        if self._pcm is None and error != QMediaPlayer.Error.NoError:
            log.info("音频播放错误：%s", error_string or int(error))
            if self._current is not None and not self._manual_stop:
                self._finish("failed")

    def _on_state(self, state: QMediaPlayer.PlaybackState) -> None:
        if self._pcm is None and state == QMediaPlayer.PlaybackState.StoppedState and self._current is not None and not self._manual_stop:
            # Stopped 可能是自然结束或错误；由 EndOfMedia/errorOccurred 判定。若播放器静默停止且未回报，延迟兜底。
            status = self._player.mediaStatus()
            if status in (QMediaPlayer.MediaStatus.EndOfMedia, QMediaPlayer.MediaStatus.InvalidMedia):
                return
            from PySide6.QtCore import QTimer

            current = self._current

            def fallback() -> None:
                if self._current is current and not self._manual_stop and not self._reported:
                    self._finish("completed" if self._player.position() > 0 else "failed")

            QTimer.singleShot(120, fallback)

    def _on_position(self, position: int) -> None:
        if self._current is not None:
            duration = self._player.duration()
            self.progress.emit(str(self._current.get("play_id") or ""), int(position), int(duration or 0))

    def _on_duration(self, duration: int) -> None:
        if self._current is not None:
            self.progress.emit(str(self._current.get("play_id") or ""), int(self._player.position()), int(duration or 0))
