"""主线程向声卡连续送入单声道、16 位小端 PCM。"""

from __future__ import annotations

import numpy as np
from PySide6.QtCore import QObject, QTimer, Signal, Qt
from PySide6.QtMultimedia import QAudioFormat, QAudioSink


class PcmOutput(QObject):
    level = Signal(float)
    ended = Signal(str)

    def __init__(self, rate: int, parent: QObject) -> None:
        super().__init__(parent)
        fmt = QAudioFormat()
        fmt.setSampleRate(rate)
        fmt.setChannelCount(1)
        fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
        self.sink = QAudioSink(fmt, self)
        self.sink.setBufferSize(fmt.bytesForDuration(80000))
        self.block = fmt.bytesForDuration(20000)
        self.pending = bytearray()
        self.eof = False
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.timeout.connect(self._pump)

    def start(self, volume: float) -> None:
        self.sink.setVolume(volume)
        self.device = self.sink.start()
        self.timer.start(10)

    def close(self) -> None:
        self.timer.stop()
        self.sink.reset()
        self.deleteLater()

    def push(self, data: bytes) -> None:
        if data:
            self.pending.extend(data)
        else:
            self.eof = True

    def _pump(self) -> None:
        state = self.sink.state()
        # PySide6 版本间可能返回 QAudio.State 或 QtAudio.State，同名枚举值不能跨类型比较。
        states = type(state)
        if self.device is None or state == states.StoppedState:
            self.ended.emit("failed")
            return
        if not self.pending:
            # 网络暂时没有数据也会进入 Idle，必须同时收到合成结束标志。
            if state == states.IdleState:
                self.level.emit(0.0)
                if self.eof:
                    self.ended.emit("completed")
            return
        free = self.sink.bytesFree()
        if self.sink.bufferSize() - free >= 2 * self.block:
            return
        count = min(len(self.pending), self.block, free) & ~1
        if not count:
            return
        block = bytes(self.pending[:count])
        written = self.device.write(block)
        if written < 0 or written % 2:
            self.ended.emit("failed")
        elif written:
            del self.pending[:written]
            samples = np.frombuffer(block, dtype="<i2", count=written // 2).astype(np.float32) / 32768
            self.level.emit(float(np.sqrt(np.mean(samples * samples))))
