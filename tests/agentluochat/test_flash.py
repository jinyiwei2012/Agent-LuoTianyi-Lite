"""流式朗读须先播后缓存，失败和停止时保留文字并丢弃残片。"""

import asyncio
import base64
import json
import wave
from pathlib import Path

import pytest

import agentluo_lite.infrastructure.models.flash as flash
import agentluo_lite.interaction.chat.timing as timing
from agentluo_lite.runtime.core import CoreError
from tests.agentluochat.conftest import AutoPlayback, make_core, wait_until


@pytest.mark.parametrize("end", ["complete", "stop", "disconnect", "cache_error"])
async def test_flash_delivery(paths, backend, monkeypatch, end):
    core = make_core(paths, backend)
    monkeypatch.setattr(timing, "WAIT_AFTER_INPUT", 0.01)
    tail = asyncio.Event()
    closed = asyncio.Event()
    first = b"\x55\x11" * 9600
    second = b"\x11\x33" * 4800
    registrations = []

    async def register(ep, url, payload, **kwargs):
        registrations.append((url, payload["input"]))
        return {"output": {"voice_id": "lively-test"}}

    class Socket:
        def __init__(self):
            self.actions = []
            self.step = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            closed.set()

        async def send(self, msg):
            data = json.loads(msg)
            self.task = data["header"]["task_id"]
            self.actions.append(data["header"]["action"])
            if len(self.actions) == 1:
                assert data["payload"]["parameters"]["voice"] == "lively-test"

        async def recv(self):
            self.step += 1
            if self.step == 1:
                return json.dumps({"header": {"task_id": self.task, "event": "task-started"}})
            assert self.actions == ["run-task", "continue-task", "finish-task"]
            if self.step == 2:
                return first
            await tail.wait()
            if end == "disconnect":
                raise ConnectionError()
            if self.step == 3:
                return second
            return json.dumps({"header": {"task_id": self.task, "event": "task-finished"}})

    def connect(url, **kwargs):
        assert url == "wss://ws-test.cn-beijing.maas.aliyuncs.com/api-ws/v1/inference"
        return Socket()

    monkeypatch.setattr(flash, "connect", connect)
    original = core.client._request_json

    async def route(ep, *args, **kwargs):
        return await (register if ep.purpose == "tts" else original)(ep, *args, **kwargs)

    monkeypatch.setattr(core.client, "_request_json", route)
    try:
        await core.save_one_key("sk-test", "ws-test")
        assert core.config.endpoint("tts").model == "qwen-audio-3.1-tts-flash"
        core.settings_store.update({"tts": {"consent": True}})
        with pytest.raises(CoreError, match="参考音频"):
            await core.verify_model("tts")
        assert not registrations
        await core.set_tts_consent(True)
        listener = AutoPlayback(core, status=lambda event: None)
        if end == "cache_error":
            mkdir = Path.mkdir

            def deny_cache(path, *args, **kwargs):
                if path == core.chat.tts_cache_dir:
                    raise PermissionError()
                return mkdir(path, *args, **kwargs)

            monkeypatch.setattr(Path, "mkdir", deny_cache)
        backend.chat_responses.append(["[欣喜]今天过得怎么样呀？"])
        await core.start()
        await core.send_text("你好")
        events = listener.events
        await wait_until(lambda: any(e["type"] == ("play_stop" if end == "cache_error" else "play_pcm") for e in events))
        url, payload = registrations[0]
        assert url == "https://ws-test.cn-beijing.maas.aliyuncs.com/api/v1/services/audio/tts/customization"
        assert base64.b64decode(payload["audio"].split(",")[1]) == (paths.resources / "tts/flash_lively.wav").read_bytes()
        assert payload["max_prompt_audio_length"] >= 19
        play = listener.plays[0]
        assert play["stream_rate"] == 24000
        mid = play["message_id"]
        assert not core.cached_tts_path(mid)
        if end == "complete":
            # 清理不能删掉正在写入的临时流，首轮仍须正确提交重播文件。
            assert (await core.clear_cache())["freed"] == 0
        if end == "stop":
            await core.stop_playback()
        else:
            tail.set()
        await asyncio.wait_for(closed.wait(), 3)
        if end == "complete":
            await wait_until(lambda: core.cached_tts_path(mid))
            assert [e["pcm"] for e in events if e["type"] == "play_pcm"] == [first, second, b""]
            with wave.open(core.cached_tts_path(mid)) as wav:
                assert wav.getframerate() == 24000 and wav.readframes(wav.getnframes()) == first + second
            assert not any(e["type"] == "round_finished" for e in events)
            await core.playback_ended(play["play_id"], "completed")
            assert (await core.verify_model("tts"))["ok"]
            assert len(registrations) == 1
        else:
            await wait_until(lambda: any(e["type"] == "play_stop" for e in events))
            assert not core.cached_tts_path(mid)
            assert not list(Path(core.chat.tts_cache_dir).glob("*.tmp"))
        await wait_until(lambda: any(e["type"] == "round_finished" for e in events))
        errors = [e["type"] for e in events if e["type"] in {"playback.error", "tts.error"}]
        assert errors == {"disconnect": ["tts.error"], "cache_error": ["playback.error"]}.get(end, [])
        assert "今天过得怎么样" in (await core.bootstrap())["history"]["messages"][-1]["content"]
        if end == "complete":
            size = Path(core.cached_tts_path(mid)).stat().st_size
            assert (await core.clear_cache())["freed"] == size
            assert not core.cached_tts_path(mid)
            for i in (2, 3):
                backend.chat_responses.append(["[欣喜]继续说说你今天的事情吧！"])
                await core.send_text(f"第{i}次")
                await wait_until(lambda: len(listener.plays) == i)
                current = listener.plays[-1]
                await wait_until(lambda: core.cached_tts_path(current["message_id"]))
                chunks = [e["pcm"] for e in events if e["type"] == "play_pcm" and e["play_id"] == current["play_id"]]
                assert chunks == [first, second, b""]
                await core.playback_ended(current["play_id"], "completed")
                await wait_until(lambda: sum(e["type"] == "round_finished" for e in events) == i)
            assert not any(e["type"] in {"tts.error", "playback.error"} for e in events)
    finally:
        await core.shutdown()


@pytest.mark.parametrize("action", ["receive", "stop", "fail", "tray", "replace", "silent"])
async def test_flash_caption_waits_for_first_chunk(paths, backend, monkeypatch, action):
    core = make_core(paths, backend)
    monkeypatch.setattr(timing, "WAIT_AFTER_INPUT", 0.01)
    started = asyncio.Event()
    release = asyncio.Event()

    async def stream(text, endpoint):
        started.set()
        await release.wait()
        if action == "fail":
            raise ConnectionError()
        yield b"\x01\x02" * 1000

    monkeypatch.setattr(core.client, "stream_tts", stream)
    try:
        await core.save_one_key("sk-test", "ws-test")
        await core.set_tts_consent(True)
        await core.set_auto_read(action != "silent")
        playback = AutoPlayback(core)
        events = playback.events
        backend.chat_responses.append(["[欣喜]小笼包！"])
        await core.start()
        await core.send_text("吃什么")
        if action != "silent":
            await asyncio.wait_for(started.wait(), 4)
            assert not any(e["type"] == "present_segment" for e in events)
            assert not any(m["role"] == "assistant" for m in (await core.bootstrap())["history"]["messages"])
            if action == "stop":
                await core.stop_playback()
            elif action == "tray":
                await core.set_window_state("tray")
            elif action == "replace":
                backend.chat_responses.append(["[欣喜]改吃面条！"])
                await core.send_text("换一个")
            release.set()
        expected = "改吃面条！" if action == "replace" else "小笼包！"
        await wait_until(lambda: any(e["type"] == "present_segment" and expected in e["message"]["content"] for e in events))
        shown = [e["message"]["content"] for e in events if e["type"] == "present_segment"]
        assert shown == [expected]
        if action in ("receive", "replace"):
            await wait_until(lambda: bool(playback.plays))
            kinds = [e["type"] for e in events]
            assert kinds.index("present_segment") < kinds.index("play")
        else:
            assert not playback.plays
            assert any(e["type"] == "tts.error" for e in events) == (action == "fail")
        if action == "silent":
            assert not started.is_set()
    finally:
        await core.shutdown()
