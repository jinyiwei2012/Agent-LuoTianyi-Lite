from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

import agentluo_lite.interaction.chat.timing as chat_module
from tests.agentluochat.conftest import AutoPlayback, configure_one_key, make_core, wait_until, wav_bytes


async def test_abrupt_exit_only_marks_pending_input_as_interrupted(paths, backend):
    # 第一轮已有正式答复，仍在播放。第二条已接纳但尚未分配轮次，直接终止进程。
    script = """
import asyncio
import os
import sys
from tests.agentluochat.conftest import AutoPlayback, FakeBackend, InstallPaths, configure_one_key, make_core, wait_until
from agentluo_lite.interaction.chat import timing

async def run():
    timing.WAIT_AFTER_INPUT = 0.02
    core = make_core(InstallPaths(sys.argv[1]), FakeBackend())
    await configure_one_key(core)
    await core.set_tts_consent(True)
    playback = AutoPlayback(core, status=None)
    await core.start()
    await core.send_text("第一条")
    await wait_until(lambda: playback.plays)
    await core.send_text("第二条")
    os._exit(0)

asyncio.run(run())
"""
    subprocess.run(
        [sys.executable, "-c", script, str(paths.root)], check=True, timeout=30, cwd=Path(__file__).resolve().parents[2],
    )
    core = make_core(paths, backend)
    try:
        await core.start()
        history = (await core.bootstrap())["history"]["messages"]
        assert [m["role"] for m in history] == ["user", "assistant", "user"]
        assert [m["content"] for m in history if m["role"] == "user"] == ["第一条", "第二条"]
        assert not history[0]["meta"].get("unanswered") and not history[0]["meta"].get("interrupted")
        assert history[-1]["meta"]["unanswered"] and history[-1]["meta"]["interrupted"]
        assert not core.chat.has_unfinished_work()
        assert not backend.requests
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_interrupted_recovery_parses_compact_meta_json_once(paths, backend):
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        core.chat_db.add_message(
            id="compact-text", role="user", kind="text", content="紧凑元数据的消息",
            model_content="紧凑元数据的消息", status="displayed",
            meta_json='{"awaiting_reply":true}',
        )
        core.chat_db.add_message(
            id="compact-image", role="user", kind="image", content="[图片]", status="displayed",
            meta_json='{"image_status":"pending","awaiting_reply":true}',
        )
        core.chat_db.add_message(
            id="compact-false", role="user", kind="text", content="已经处理过的消息",
            model_content="已经处理过的消息", status="displayed",
            meta_json='{"awaiting_reply":false}',
        )
        await core.start()
        text = json.loads(core.chat_db.get_message("compact-text")["meta_json"])
        assert "awaiting_reply" not in text
        assert text["unanswered"] is True and text["interrupted"] is True
        image = json.loads(core.chat_db.get_message("compact-image")["meta_json"])
        assert "awaiting_reply" not in image and image["image_status"] == "failed"
        assert image["unanswered"] is True and image["interrupted"] is True
        assert core.chat_db.get_message("compact-false")["meta_json"] == '{"awaiting_reply":false}'
        snapshot = {
            message_id: core.chat_db.get_message(message_id)["meta_json"]
            for message_id in ("compact-text", "compact-image", "compact-false")
        }
        await core.shutdown()
        core = make_core(paths, backend)
        await core.start()
        assert {
            message_id: core.chat_db.get_message(message_id)["meta_json"]
            for message_id in ("compact-text", "compact-image", "compact-false")
        } == snapshot
    finally:
        await core.shutdown()


def _write_song_pack(resources: Path) -> None:
    pack = resources / "song_pack"
    audio = pack / "segments" / "s_star" / "seg01.wav"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(wav_bytes(300))
    catalog = {
        "pack_version": 1,
        "songs": [
            {
                "song_id": "s_star",
                "title": "测试小星星",
                "aliases": ["小星星"],
                "emotion_tags": ["开心"],
                "segments": [
                    {
                        "segment_id": "seg01",
                        "description": "第一段",
                        "audio_rel_path": "segments/s_star/seg01.wav",
                        "duration_ms": 2000,
                        "lines": [
                            {"start_ms": 0, "end_ms": 800, "text": "一闪一闪亮晶晶"},
                            {"start_ms": 800, "end_ms": 1600, "text": "满天都是小星星"},
                        ],
                    }
                ],
            }
        ],
    }
    (pack / "catalog.json").write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    (pack / "knowledge.json").write_text("[]", encoding="utf-8")


@pytest.mark.asyncio
async def test_lifecycle_public_work_tracking_settles_finalizers(paths, backend, monkeypatch) -> None:
    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.05)
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        release = asyncio.Event()
        blocked = asyncio.Event()

        async def hold_cancelled(event):
            if event.get("type") == "round_finished" and event.get("status") == "cancelled":
                blocked.set()
                await release.wait()

        core.events.subscribe(hold_cancelled)
        slow_started = asyncio.Event()
        original_stream = core.client.chat_stream

        async def delayed_stream(purpose, messages, **kwargs):
            if purpose == "chat":
                joined = "".join(str(m.get("content") or "") for m in messages)
                if "被取消的第一条" in joined and "第二条" not in joined:
                    slow_started.set()
                    await asyncio.sleep(5.0)
            async for chunk in original_stream(purpose, messages, **kwargs):
                yield chunk

        core.client.chat_stream = delayed_stream
        backend.chat_responses.append("[中性]这是合并后的最终回答哦。")
        await core.start()
        assert core.chat.has_unfinished_work() is False
        await core.send_text("被取消的第一条")
        await asyncio.wait_for(slow_started.wait(), timeout=3)
        # 首段交付前的新输入取消旧轮并留下本地收尾 finalizer
        await core.send_text("第二条")
        await asyncio.wait_for(blocked.wait(), timeout=3)
        await wait_until(lambda: core.chat._current is None and not core.chat._pending)
        await wait_until(lambda: core.chat_db.query("SELECT * FROM messages WHERE role='assistant'"))
        assert core.chat.has_unfinished_work() is True
        settle = asyncio.create_task(core.chat.settle_background_writes())
        await asyncio.sleep(0.05)
        assert not settle.done()
        release.set()
        await asyncio.wait_for(settle, timeout=3)
        await wait_until(lambda: not core.chat.has_unfinished_work())
        rounds = core.chat_db.query("SELECT * FROM rounds")
        assert any(r["status"] == "cancelled" for r in rounds)
        # 待处理输入也算未完成工作
        monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 5.0)
        await core.send_text("还在排队等待")
        assert core.chat.has_unfinished_work() is True
        monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.02)
        backend.chat_responses.append("[中性]排队消息的回复也要足够长。")
        core.chat.wake()
        await wait_until(lambda: not core.chat.has_unfinished_work() and len(core.chat_db.query("SELECT * FROM messages WHERE role='assistant'")) >= 2)
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_lifecycle_has_unfinished_work_includes_image_tasks(paths, backend, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.05)
    core = make_core(paths, backend)
    release = asyncio.Event()
    try:
        await configure_one_key(core)
        started = asyncio.Event()

        async def slow_describe(prompt, data_url, *, timeout=120.0, endpoint=None):
            started.set()
            await release.wait()
            return "一张测试图片。"

        core.client.describe_image = slow_describe  # type: ignore[method-assign]
        photo = tmp_path / "photo.png"
        Image.new("RGB", (16, 16), (10, 20, 30)).save(photo, format="PNG")
        backend.chat_responses.append("[欣喜]我看到一张测试图片啦～")
        await core.start()
        await core.send_image(str(photo))
        await asyncio.wait_for(started.wait(), timeout=3)
        assert core.chat.has_unfinished_work() is True
        release.set()
        await wait_until(lambda: not core.chat.has_unfinished_work(), timeout=8)
        assert len(core.chat_db.query("SELECT * FROM messages WHERE role='assistant'")) == 1
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_shutdown_awaits_generation_cleanup_and_clears_owned_state(paths, backend, monkeypatch) -> None:
    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.05)
    core = make_core(paths, backend)
    await configure_one_key(core)
    started = asyncio.Event()
    cleanup_done = asyncio.Event()

    async def slow_stream(purpose, messages, **kwargs):
        if purpose == "chat":
            started.set()
            try:
                await asyncio.sleep(5.0)
            finally:
                await asyncio.sleep(0.05)
                cleanup_done.set()
        if False:
            yield ""

    core.client.chat_stream = slow_stream
    try:
        await core.start()
        await core.send_text("退出时取消我")
        await asyncio.wait_for(started.wait(), timeout=3)
        await asyncio.wait_for(core.shutdown(), timeout=3)
        assert cleanup_done.is_set()
        assert core.chat._current is None and core.chat._pending == [] and core.chat._image_tasks == {}
        assert core.chat._driver_task is None
        assert not core.chat.has_unfinished_work()
        conn = sqlite3.connect(core.profile.chat_db)
        try:
            statuses = [row[0] for row in conn.execute("SELECT status FROM rounds")]
        finally:
            conn.close()
        assert statuses and statuses[0] in {"interrupted", "cancelled"}
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_shutdown_waits_for_blocked_finalizer_before_returning(paths, backend, monkeypatch) -> None:
    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.05)
    core = make_core(paths, backend)
    release = asyncio.Event()
    blocked = asyncio.Event()
    try:
        await configure_one_key(core)

        async def hold_cancelled(event):
            if event.get("type") == "round_finished" and event.get("status") == "cancelled":
                blocked.set()
                await release.wait()

        core.events.subscribe(hold_cancelled)
        slow_started = asyncio.Event()
        original_stream = core.client.chat_stream

        async def delayed_stream(purpose, messages, **kwargs):
            if purpose == "chat":
                joined = "".join(str(m.get("content") or "") for m in messages)
                if "被取消的第一条" in joined and "第二条" not in joined:
                    slow_started.set()
                    await asyncio.sleep(5.0)
            async for chunk in original_stream(purpose, messages, **kwargs):
                yield chunk

        core.client.chat_stream = delayed_stream
        await core.start()
        await core.send_text("被取消的第一条")
        await asyncio.wait_for(slow_started.wait(), timeout=3)
        monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 5.0)
        await core.send_text("第二条")
        await asyncio.wait_for(blocked.wait(), timeout=3)
        shutdown = asyncio.create_task(core.shutdown())
        await asyncio.sleep(0.05)
        assert not shutdown.done()
        release.set()
        await asyncio.wait_for(shutdown, timeout=3)
        assert core.chat._current is None and core.chat._pending == [] and core.chat._image_tasks == {}
        assert all(task.done() for task in core.chat._finalizer_tasks)
        assert core.chat._driver_task is None
        assert not core.chat.has_unfinished_work()
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_sing_stopped_before_its_turn_skips_play_and_recent_record(paths, backend, monkeypatch) -> None:
    _write_song_pack(paths.resources)
    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.05)
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.set_tts_consent(True)
        playback = AutoPlayback(core, status=lambda event: None)
        backend.chat_responses.append("[欣喜]第一段话已经足够长了，\n<sing/>")
        await core.start()
        await core.send_text("唱一首测试小星星")
        await wait_until(lambda: len(playback.plays) == 1)
        assert playback.plays[0]["kind"] == "say"
        await core.stop_playback()
        await wait_until(lambda: core.chat._current is None and len(core.chat_db.query("SELECT * FROM messages WHERE kind='sing'")) == 1)
        assert not any(p["kind"] == "sing" for p in playback.plays)
        assert core.chat_db.query("SELECT * FROM messages WHERE kind='sing'")[0]["status"] == "displayed"
        assert core.chat_db.get_kv("singing_recent", "[]") == "[]"
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_sing_in_tray_skips_play_and_recent_record(paths, backend, monkeypatch) -> None:
    _write_song_pack(paths.resources)
    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.05)
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.set_tts_consent(True)
        playback = AutoPlayback(core, status=lambda event: None)
        backend.chat_responses.append("[温柔]驻留前第一段话已经足够长了，\n<sing/>")
        await core.start()
        await core.send_text("唱一首测试小星星")
        await wait_until(lambda: len(playback.plays) == 1)
        await core.set_window_state("tray")
        await wait_until(lambda: core.chat._current is None and len(core.chat_db.query("SELECT * FROM messages WHERE kind='sing'")) == 1)
        assert not any(p["kind"] == "sing" for p in playback.plays)
        assert any(e["type"] == "tray_notify" for e in playback.events)
        assert core.chat_db.get_kv("singing_recent", "[]") == "[]"
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_pre_first_cancel_never_records_song_and_new_message_answers(paths, backend, monkeypatch) -> None:
    _write_song_pack(paths.resources)
    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.05)
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        playback = AutoPlayback(core, status="completed")
        started = asyncio.Event()
        original_stream = core.client.chat_stream

        async def delayed_stream(purpose, messages, **kwargs):
            if purpose == "chat":
                joined = "".join(str(m.get("content") or "") for m in messages)
                if "唱一首测试小星星" in joined and "先聊两句" not in joined:
                    started.set()
                    await asyncio.sleep(5.0)
            async for chunk in original_stream(purpose, messages, **kwargs):
                yield chunk

        core.client.chat_stream = delayed_stream
        backend.chat_responses.append("[欣喜]好呀先聊天吧，今天过得怎么样呀。")
        await core.start()
        await core.send_text("唱一首测试小星星")
        await asyncio.wait_for(started.wait(), timeout=3)
        await core.send_text("先聊两句吧")
        await wait_until(
            lambda: core.chat._current is None
            and not core.chat.has_unfinished_work()
            and len(core.chat_db.query("SELECT * FROM messages WHERE role='assistant'")) == 1
        )
        assert not any(p["kind"] == "sing" for p in playback.plays)
        assert core.chat_db.query("SELECT * FROM messages WHERE kind='sing'") == []
        assert core.chat_db.get_kv("singing_recent", "[]") == "[]"
        assert not any(e["type"] == "present_segment" and e["message"]["kind"] == "sing" for e in playback.events)
    finally:
        await core.shutdown()
