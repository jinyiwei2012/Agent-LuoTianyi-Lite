from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from pathlib import Path

import pytest
from PIL import Image

import agentluo_lite.interaction.chat.timing as chat_module
from agentluo_lite.infrastructure.storage.media import MediaError
from tests.agentluochat.conftest import AutoPlayback, configure_one_key, make_core, wait_until


def _png(path: Path) -> Path:
    Image.new("RGB", (24, 24), (80, 160, 220)).save(path, format="PNG")
    return path


def _blocked_memory(core):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = {"count": 0}
    original = core.memory.write_item

    async def gated(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            started.set()
            await release.wait()
        return await original(*args, **kwargs)

    core.memory.write_item = gated  # type: ignore[method-assign]
    return started, release, calls


def _gated_image_save(core, *, fail: bool = False):
    started = threading.Event()
    release = threading.Event()
    original = core.media.save_image_original

    def save(data, original_name=None, *, kind="image"):
        started.set()
        release.wait(timeout=5)
        if fail:
            raise MediaError("图片保存失败")
        return original(data, original_name, kind=kind)

    core.media.save_image_original = save  # type: ignore[method-assign]
    return started, release


@pytest.mark.asyncio
async def test_normal_finalize_settles_all_memory_before_backup(paths, backend, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.05)
    core = make_core(paths, backend)
    started, release, calls = _blocked_memory(core)
    try:
        await configure_one_key(core)
        backend.chat_responses.append("[中性]正常收尾的回复已经足够长了。")
        await core.start()
        await core.send_text("正常收尾测试")
        await asyncio.wait_for(started.wait(), timeout=3)
        core.chat.wake()
        await asyncio.sleep(0.1)
        assert core.chat.has_unfinished_work() is True
        backup = asyncio.create_task(core.backup(str(tmp_path / "backup.zip")))
        await asyncio.sleep(0.1)
        assert not backup.done()
        round_row = core.chat_db.query_one("SELECT * FROM rounds ORDER BY created_at DESC LIMIT 1")
        assert round_row["memory_state"] == "pending"
        release.set()
        await asyncio.wait_for(backup, timeout=5)
        assert calls["count"] == 2
        round_row = core.chat_db.query_one("SELECT * FROM rounds ORDER BY created_at DESC LIMIT 1")
        assert round_row["status"] == "completed" and round_row["memory_state"] == "written"
        assert len(core.memory.list_items()) == 2
        await wait_until(lambda: not core.chat.has_unfinished_work())
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_core_shutdown_waits_normal_finalize_before_closing_db(paths, backend, monkeypatch) -> None:
    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.05)
    core = make_core(paths, backend)
    started, release, calls = _blocked_memory(core)
    try:
        await configure_one_key(core)
        backend.chat_responses.append("[中性]退出前正常收尾的回复足够长。")
        await core.start()
        await core.send_text("退出收尾测试")
        await asyncio.wait_for(started.wait(), timeout=3)
        shutdown = asyncio.create_task(core.shutdown())
        await asyncio.sleep(0.1)
        assert not shutdown.done()
        release.set()
        await asyncio.wait_for(shutdown, timeout=5)
        assert calls["count"] == 2
        conn = sqlite3.connect(core.profile.chat_db)
        try:
            rounds = conn.execute("SELECT status, memory_state FROM rounds").fetchall()
        finally:
            conn.close()
        assert rounds and rounds[0] == ("completed", "written")
        mem = sqlite3.connect(core.profile.memory_db)
        try:
            count = mem.execute("SELECT COUNT(*) FROM memory_items").fetchone()[0]
        finally:
            mem.close()
        assert count == 2
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_chat_shutdown_reentrant_calls_join_one_drain(paths, backend, monkeypatch) -> None:
    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.05)
    core = make_core(paths, backend)
    started, release, calls = _blocked_memory(core)
    try:
        await configure_one_key(core)
        backend.chat_responses.append("[中性]重入关闭测试的回复也足够长。")
        await core.start()
        await core.send_text("重入关闭测试")
        await asyncio.wait_for(started.wait(), timeout=3)
        first = asyncio.create_task(core.chat.shutdown())
        await asyncio.sleep(0.1)
        assert not first.done()
        second = asyncio.create_task(core.chat.shutdown())
        await asyncio.sleep(0.05)
        assert not second.done()
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=5)
        assert calls["count"] == 2
        await asyncio.wait_for(core.chat.shutdown(), timeout=1)  # completed latch
        round_row = core.chat_db.query_one("SELECT * FROM rounds ORDER BY created_at DESC LIMIT 1")
        assert round_row["status"] == "completed" and round_row["memory_state"] == "written"
        assert len(core.memory.list_items()) == 2
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_image_save_serializes_later_text_into_submission_order(paths, backend, tmp_path) -> None:
    core = make_core(paths, backend)
    photo = _png(tmp_path / "photo.png")
    started, release = _gated_image_save(core)
    try:
        image_task = asyncio.create_task(core.send_image(str(photo)))
        await wait_until(lambda: started.is_set())
        text_task = asyncio.create_task(core.send_text("图片之后发送的文字"))
        await asyncio.sleep(0.1)
        assert core.chat_db.query("SELECT * FROM messages") == []
        assert not text_task.done()
        release.set()
        image = await asyncio.wait_for(image_task, timeout=3)
        text = await asyncio.wait_for(text_task, timeout=3)
        rows = core.chat_db.query("SELECT * FROM messages ORDER BY seq")
        assert [r["kind"] for r in rows] == ["image", "text"]
        assert rows[0]["seq"] < rows[1]["seq"]
        assert image["seq"] < text["seq"]
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_image_cancel_waits_worker_cleans_media_and_releases_text(paths, backend, tmp_path) -> None:
    core = make_core(paths, backend)
    photo = _png(tmp_path / "photo.png")
    started, release = _gated_image_save(core)
    try:
        image_task = asyncio.create_task(core.send_image(str(photo)))
        await wait_until(lambda: started.is_set())
        text_task = asyncio.create_task(core.send_text("取消后仍应发送"))
        await asyncio.sleep(0.1)
        assert core.chat_db.query("SELECT * FROM messages") == []
        image_task.cancel()
        await asyncio.sleep(0.1)
        assert not image_task.done()
        assert core.chat_db.query("SELECT * FROM messages") == []
        assert not text_task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(image_task, timeout=3)
        await asyncio.wait_for(text_task, timeout=3)
        rows = core.chat_db.query("SELECT * FROM messages ORDER BY seq")
        assert len(rows) == 1 and rows[0]["kind"] == "text" and rows[0]["content"] == "取消后仍应发送"
        assert core.chat_db.query("SELECT * FROM media") == []
        assert [p for p in core.profile.media_dir.rglob("*") if p.is_file()] == []
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_image_save_failure_releases_order_slot_without_dummy_message(paths, backend, tmp_path) -> None:
    core = make_core(paths, backend)
    photo = _png(tmp_path / "photo.png")
    started, release = _gated_image_save(core, fail=True)
    try:
        image_task = asyncio.create_task(core.send_image(str(photo)))
        await wait_until(lambda: started.is_set())
        text_task = asyncio.create_task(core.send_text("图片保存失败后的文字"))
        await asyncio.sleep(0.1)
        assert core.chat_db.query("SELECT * FROM messages") == []
        assert not text_task.done()
        release.set()
        with pytest.raises(MediaError):
            await asyncio.wait_for(image_task, timeout=3)
        await asyncio.wait_for(text_task, timeout=3)
        rows = core.chat_db.query("SELECT * FROM messages ORDER BY seq")
        assert len(rows) == 1 and rows[0]["kind"] == "text" and rows[0]["content"] == "图片保存失败后的文字"
        assert core.chat_db.query("SELECT * FROM media") == []
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.parametrize("stage", ["original", "copy"])
async def test_image_binding_change_during_local_work_cannot_redirect_photo(paths, backend, tmp_path, stage):
    core = make_core(paths, backend)
    photo = _png(tmp_path / "photo.png")
    if stage == "original":
        started, release = _gated_image_save(core)
    else:
        started, release = threading.Event(), threading.Event()
        prepare = core.media.image_data_url_for_model

        def gated_copy(media_id):
            started.set()
            assert release.wait(5)
            return prepare(media_id)

        core.media.image_data_url_for_model = gated_copy
    try:
        await configure_one_key(core)
        sending = asyncio.create_task(core.send_image(str(photo)))
        await wait_until(started.is_set)
        await core.save_manual_model("image", base_url="https://new.invalid/v1", model="next", api_key="test-only")
        release.set()
        accepted = await sending
        await wait_until(lambda: not core.chat._image_tasks)
        row = core.chat_db.get_message(accepted["message_id"])
        assert json.loads(row["meta_json"])["image_status"] == "failed"
        assert core.media.read_bytes(accepted["media_id"]) == photo.read_bytes()
        assert not backend.requests
        await core.send_image(str(photo))
        await wait_until(lambda: not core.chat._image_tasks)
        assert len(backend.requests) == 1 and backend.requests[0]["url"].startswith("https://new.invalid/")
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_describe_image_worker_cancel_settled_before_shutdown_closes_db(paths, backend, tmp_path) -> None:
    core = make_core(paths, backend)
    photo = _png(tmp_path / "photo.png")
    started = threading.Event()
    release = threading.Event()

    def slow_image_data(media_id: str) -> str:
        started.set()
        release.wait(timeout=5)
        return "data:image/png;base64,iVBORw0KGgo="

    core.media.image_data_url_for_model = slow_image_data  # type: ignore[method-assign]
    try:
        await configure_one_key(core)
        await core.send_image(str(photo))
        await wait_until(lambda: started.is_set())
        shutdown = asyncio.create_task(core.shutdown())
        await asyncio.sleep(0.15)
        assert not shutdown.done()
        release.set()
        await asyncio.wait_for(shutdown, timeout=5)
        image_reqs = [r for r in backend.requests if r["url"].endswith("/chat/completions") and not r["body"].get("stream")]
        assert image_reqs == []
        conn = sqlite3.connect(core.profile.chat_db)
        try:
            row = conn.execute("SELECT meta_json FROM messages WHERE kind='image'").fetchone()
        finally:
            conn.close()
        assert row is not None and json.loads(row[0])["image_status"] == "failed"
        reopened = make_core(paths, backend)
        try:
            await reopened.start()
            image = reopened.chat_db.query_one("SELECT meta_json FROM messages WHERE kind='image'")
            flags = json.loads(image["meta_json"])
            assert flags["unanswered"] and flags["interrupted"] and flags["image_status"] == "failed"
            assert not reopened.chat._image_tasks and not backend.requests
        finally:
            await reopened.shutdown()
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_begin_shutdown_blocks_old_delta_and_finalizes_accepted_before_close(paths, backend, monkeypatch) -> None:
    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.05)
    core = make_core(paths, backend)
    events: list[dict] = []
    core.events.subscribe(lambda event: events.append(event))
    stream_started = asyncio.Event()
    release_delta = asyncio.Event()
    original_stream = core.client.chat_stream

    async def gated_stream(purpose, messages, **kwargs):
        if purpose == "chat":
            stream_started.set()
            try:
                await release_delta.wait()
            except asyncio.CancelledError:
                pass
            yield "[欣喜]退出后返回的旧增量不应该被展示，"
            yield "[温柔]第二段旧内容也不能出现。"
            return
        async for chunk in original_stream(purpose, messages, **kwargs):
            yield chunk

    core.client.chat_stream = gated_stream  # type: ignore[method-assign]
    try:
        await configure_one_key(core)
        await core.start()
        await core.send_text("等待旧增量")
        await asyncio.wait_for(stream_started.wait(), timeout=3)
        before_requests = len(backend.requests)
        core.chat.begin_shutdown()
        with pytest.raises(RuntimeError):
            await core.send_text("退出后的新消息")
        assert len(core.chat_db.query("SELECT * FROM messages WHERE role='user'")) == 1
        release_delta.set()
        await asyncio.sleep(0.15)
        assert core.chat_db.query("SELECT * FROM messages WHERE role='assistant'") == []
        assert not any(e["type"] == "present_segment" for e in events)
        assert len(backend.requests) == before_requests
        assert not [r for r in backend.requests if "SpeechSynthesizer" in r["url"]]
        await asyncio.wait_for(core.shutdown(), timeout=5)
        conn = sqlite3.connect(core.profile.chat_db)
        try:
            user_row = conn.execute("SELECT meta_json, round_id FROM messages WHERE role='user'").fetchone()
            rounds = conn.execute("SELECT status, memory_state FROM rounds").fetchall()
        finally:
            conn.close()
        assert user_row is not None and user_row[1] is not None
        meta = json.loads(user_row[0])
        assert meta.get("unanswered") is True and meta.get("interrupted") is True
        assert rounds and rounds[0][0] in {"cancelled", "interrupted"}
        assert rounds[0][1] == "none"
    finally:
        release_delta.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_begin_shutdown_cancels_generation_once_and_shutdown_awaits_cleanup(paths, backend, monkeypatch) -> None:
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

    core.client.chat_stream = slow_stream  # type: ignore[method-assign]
    try:
        await core.start()
        await core.send_text("只取消一次的生成清理")
        await asyncio.wait_for(started.wait(), timeout=3)
        core.chat.begin_shutdown()
        await asyncio.wait_for(core.chat.shutdown(), timeout=3)
        assert cleanup_done.is_set()
        assert core.chat._current is None and not core.chat.has_unfinished_work()
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_begin_shutdown_stops_sound_and_blocks_later_segments(paths, backend, monkeypatch) -> None:
    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.05)
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.set_tts_consent(True)
        playback = AutoPlayback(core, status=lambda event: None)
        backend.chat_responses.append(["[欣喜]第一段话已经足够长了，", "第二段话不应该再出现。"])
        await core.start()
        await core.send_text("请说两段")
        await wait_until(lambda: len(playback.plays) == 1)
        core.chat.begin_shutdown()
        await wait_until(lambda: any(e["type"] == "play_stop" for e in playback.events))
        await asyncio.sleep(0.1)
        assert len(playback.plays) == 1
        assert len(core.chat_db.query("SELECT * FROM messages WHERE role='assistant'")) == 1
        await asyncio.wait_for(core.shutdown(), timeout=5)
    finally:
        await core.shutdown()
