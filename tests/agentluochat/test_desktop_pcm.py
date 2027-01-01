"""用当前 Qt 返回的声卡状态验证流式朗读结算，不要求测试机有声卡。"""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from agentluo_lite.desktop.audio import AudioController  # noqa: E402
from agentluo_lite.desktop.pcm import PcmOutput  # noqa: E402


@pytest.fixture
def playback(monkeypatch):
    app = QApplication.instance() or QApplication([])

    def start(stream, volume):
        # 模拟已打开的设备，保留真实 QAudioSink 及其状态枚举，不向系统播放声音。
        stream.device = object()

    monkeypatch.setattr(PcmOutput, "start", start)
    audio = AudioController()
    results = []
    audio.finished.connect(lambda play_id, status: results.append((play_id, status)))
    audio.play_event({"play_id": "stream", "stream_rate": 24000})
    try:
        yield audio, audio._pcm, results
    finally:
        audio.shutdown()
        app.processEvents()


def test_only_finish_after_eof_and_device_drain(playback, monkeypatch):
    audio, stream, results = playback
    states = type(stream.sink.state())
    current = states.IdleState
    monkeypatch.setattr(stream.sink, "state", lambda: current)
    levels = []
    audio.mouth_level.connect(levels.append)

    stream._pump()  # 网络断续，缓冲暂空只闭嘴。
    assert levels == [0.0] and not results and audio.is_playing
    current = states.ActiveState
    audio.push_pcm("stream", b"")
    stream._pump()
    assert not results and audio.is_playing

    current = states.IdleState
    stream._pump()
    assert results == [("stream", "completed")] and not audio.is_playing


def test_stopped_sink_reports_failure_even_with_open_device(playback):
    audio, stream, results = playback
    stream._pump()
    assert results == [("stream", "failed")] and not audio.is_playing


def test_explicit_stop_ignores_late_pcm_and_end_signal(playback):
    audio, stream, results = playback
    audio.stop("stream")
    audio.push_pcm("stream", b"")
    stream.ended.emit("completed")
    assert not results and not audio.is_playing
