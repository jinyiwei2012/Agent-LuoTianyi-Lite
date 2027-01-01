from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import agentluo_lite.interaction.chat.timing as chat_module
import agentluo_lite.runtime.core as core_module
from agentluo_lite.runtime.core import CoreError
from agentluo_lite.infrastructure.storage.archive import ArchiveError
from tests.agentluochat.conftest import AutoPlayback, configure_one_key, make_core, wait_until

BEIJING = timezone(timedelta(hours=8))


def _read_backup_rows(backup_path: Path, sql: str, params: tuple = ()) -> list[dict]:
    with zipfile.ZipFile(backup_path) as archive:
        blob = archive.read("chat.sqlite")
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "chat.sqlite"
        path.write_bytes(blob)
        con = sqlite3.connect(str(path))
        con.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in con.execute(sql, params).fetchall()]
        finally:
            con.close()


def _collect_events(core):
    events = []

    async def listener(event):
        events.append(event)

    core.events.subscribe(listener)
    return events


@pytest.mark.asyncio
async def test_backup_pauses_and_waits_running_dynamic_write(paths, backend, tmp_path) -> None:
    core = make_core(paths, backend, dynamic_interval=0.03, diary_interval=999)
    try:
        await configure_one_key(core)
        post = await core.publish_post("正在被动态回复的帖子")
        backend.function_responses.append(
            json.dumps({"should_reply": True, "reply": "慢慢写好的动态回复"}, ensure_ascii=False)
        )
        started = asyncio.Event()
        release = asyncio.Event()
        original = core.moments.publish_agent_reply

        async def blocking_publish(*args, **kwargs):
            started.set()
            await release.wait()
            return await original(*args, **kwargs)

        core.moments.publish_agent_reply = blocking_publish
        await core.start()
        await asyncio.wait_for(started.wait(), timeout=3)

        backup_path = tmp_path / "dynamic.zip"
        task = asyncio.create_task(core.backup(str(backup_path)))
        await asyncio.sleep(0.1)
        assert not task.done()
        with pytest.raises(CoreError):
            await core.save_preferences({"address": "暂停中"})
        with pytest.raises(CoreError):
            await core.send_text("暂停中")
        assert not backup_path.exists()

        release.set()
        result = await asyncio.wait_for(task, timeout=5)
        assert Path(result["path"]).is_file()
        replies = _read_backup_rows(
            backup_path, "SELECT content FROM dynamic_comments WHERE author_type='agent' AND dynamic_id=?", (post["id"],)
        )
        assert [row["content"] for row in replies] == ["慢慢写好的动态回复"]
        post_rows = _read_backup_rows(backup_path, "SELECT reply_status FROM dynamic_posts WHERE id=?", (post["id"],))
        assert post_rows[0]["reply_status"] == "replied"
        assert core._paused is False
        assert await core.save_preferences({"address": "恢复后"})
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_startup_diary_check_is_gated_and_drained_before_backup(paths, backend, tmp_path) -> None:
    clock = {"now": datetime(2026, 3, 1, 22, 30, tzinfo=BEIJING)}
    core = make_core(paths, backend, clock=lambda: clock["now"], dynamic_interval=999, diary_interval=999)
    try:
        await configure_one_key(core)
        for i in range(50):
            core.chat_db.add_message(
                id=f"m-{i}", role="user" if i % 2 == 0 else "assistant", kind="text",
                content=f"今天的消息{i}", model_content=f"今天的消息{i}", status="displayed",
                created_at="2026-03-01T12:00:00+08:00",
            )
        started = asyncio.Event()
        release = asyncio.Event()
        original_chat = core.client.chat

        async def slow_chat(purpose, messages, **kwargs):
            started.set()
            await release.wait()
            return await original_chat(purpose, messages, **kwargs)

        core.client.chat = slow_chat
        backend.function_responses.append("心情：温柔\n正文：今天写下的日记内容，要在备份里完整出现。")
        start_task = asyncio.create_task(core.start())
        await asyncio.wait_for(started.wait(), timeout=3)

        backup_path = tmp_path / "diary.zip"
        backup_task = asyncio.create_task(core.backup(str(backup_path)))
        await asyncio.sleep(0.1)
        assert not backup_task.done()
        with pytest.raises(CoreError):
            await core.save_preferences({"address": "备份中"})

        release.set()
        result = await asyncio.wait_for(backup_task, timeout=5)
        assert Path(result["path"]).is_file()
        await asyncio.wait_for(start_task, timeout=5)
        diaries = _read_backup_rows(backup_path, "SELECT content FROM dynamic_posts WHERE source_type='diary'")
        assert len(diaries) == 1
        assert diaries[0]["content"].endswith("今天写下的日记内容，要在备份里完整出现。")
        states = _read_backup_rows(backup_path, "SELECT status FROM diary_state WHERE target_date='2026-03-01'")
        assert states == [{"status": "published"}]
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_backup_rejects_active_chat_promptly_and_resumes_gate(paths, backend, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.05)
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.set_tts_consent(True)
        playback = AutoPlayback(core, status=lambda event: None)
        backend.chat_responses.append("[欣喜]正在播放中的回复内容。")
        await core.start()
        await core.send_text("开始")
        await wait_until(lambda: len(playback.plays) == 1)
        started = time.monotonic()
        with pytest.raises(CoreError):
            await asyncio.wait_for(core.backup(str(tmp_path / "active.zip")), timeout=1.5)
        assert time.monotonic() - started < 1.5
        assert core.chat._current is not None
        assert core._paused is False
        assert await core.save_preferences({"address": "拒绝后仍可保存"})
        await core.stop_playback()
        await wait_until(lambda: core.chat._current is None)
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_backup_awaits_chat_background_settler(paths, backend, tmp_path) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def slow_settle():
            calls.append("settle")
            entered.set()
            await release.wait()

        core.chat.settle_background_writes = slow_settle
        backup_path = tmp_path / "settle.zip"
        task = asyncio.create_task(core.backup(str(backup_path)))
        await asyncio.wait_for(entered.wait(), timeout=2)
        await asyncio.sleep(0.05)
        assert not task.done() and not backup_path.exists()
        release.set()
        result = await asyncio.wait_for(task, timeout=5)
        assert calls and all(call == "settle" for call in calls) and Path(result["path"]).is_file()
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_backup_cancel_during_snapshot_waits_worker_and_releases_gate(
    paths, backend, tmp_path, monkeypatch
) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        started = threading.Event()
        release = threading.Event()
        snapshot_dir = tmp_path / "snapshot-worker"
        snapshot_dir.mkdir()

        def slow_snapshot(profile):
            started.set()
            assert release.wait(5)
            return {"tmp_dir": snapshot_dir, "manifest": {}, "media_files": []}

        monkeypatch.setattr(core_module, "snapshot_lite_backup", slow_snapshot)
        backup_path = tmp_path / "cancelled.zip"
        task = asyncio.create_task(core.backup(str(backup_path)))
        await wait_until(started.is_set, timeout=3)
        await wait_until(lambda: core._paused, timeout=2)
        task.cancel()
        await asyncio.sleep(0.1)
        assert not task.done(), "must not release gate before snapshot worker settles"
        assert core._paused is True
        with pytest.raises(CoreError):
            await core.save_preferences({"address": "取消等待中"})
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        assert core._paused is False
        assert not snapshot_dir.exists(), "cancelled snapshot temp dir must be cleaned"
        assert not backup_path.exists()
        assert await core.save_preferences({"address": "取消后"})
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_backup_worker_failure_releases_gate_and_recovers(paths, backend, tmp_path, monkeypatch) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        original = core_module.snapshot_lite_backup
        calls = {"count": 0}

        def flaky(profile):
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("injected snapshot failure")
            return original(profile)

        monkeypatch.setattr(core_module, "snapshot_lite_backup", flaky)
        with pytest.raises(RuntimeError):
            await core.backup(str(tmp_path / "fail.zip"))
        assert core._paused is False
        assert not (tmp_path / "fail.zip").exists()
        assert await core.save_preferences({"address": "失败后可用"})
        result = await core.backup(str(tmp_path / "ok.zip"))
        assert Path(result["path"]).is_file()
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_backup_cancel_while_waiting_drain_releases_gate(paths, backend, tmp_path) -> None:
    core = make_core(paths, backend, dynamic_interval=0.03, diary_interval=999)
    try:
        await configure_one_key(core)
        post = await core.publish_post("等待中的动态")
        backend.function_responses.append(json.dumps({"should_reply": True, "reply": "慢回复"}, ensure_ascii=False))
        started = asyncio.Event()
        release = asyncio.Event()
        original = core.moments.publish_agent_reply

        async def blocking(*args, **kwargs):
            started.set()
            await release.wait()
            return await original(*args, **kwargs)

        core.moments.publish_agent_reply = blocking
        await core.start()
        await asyncio.wait_for(started.wait(), timeout=3)
        backup_path = tmp_path / "drain-cancel.zip"
        task = asyncio.create_task(core.backup(str(backup_path)))
        await wait_until(lambda: core._paused, timeout=2)
        await asyncio.sleep(0.05)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
        assert core._paused is False
        assert not backup_path.exists()
        release.set()
        await wait_until(
            lambda: core.chat_db.query(
                "SELECT id FROM dynamic_comments WHERE author_type='agent' AND dynamic_id=?", (post["id"],)
            ),
            timeout=4,
        )
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_restore_cancel_waits_worker_keeps_old_profile_and_releases_gate(
    paths, backend, tmp_path, monkeypatch
) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.save_preferences({"address": "取消前"})
        backup = await core.backup(str(tmp_path / "cancel-restore.zip"))
        await core.save_preferences({"address": "取消后仍在"})
        preview = await core.preview_archive("lite", backup["path"])
        versions_before = {p.name for p in core.paths.profiles.iterdir()}
        started = threading.Event()
        release = threading.Event()

        def slow_restore(archive, profile):
            started.set()
            assert release.wait(5)
            return None

        monkeypatch.setattr(core_module, "restore_lite_backup_into_profile", slow_restore)
        events = _collect_events(core)
        task = asyncio.create_task(core.commit_archive(preview["preview_id"], confirm_replace=True))
        await wait_until(started.is_set, timeout=3)
        await wait_until(lambda: core._paused, timeout=2)
        task.cancel()
        await asyncio.sleep(0.1)
        assert not task.done()
        assert core._paused is True
        with pytest.raises(CoreError):
            await core.save_preferences({"address": "取消等待中"})
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        assert core._paused is False
        assert core.paths.active_version() == core.profile.version
        assert core.config.preferences()["address"] == "取消后仍在"
        assert {p.name for p in core.paths.profiles.iterdir()} == versions_before
        assert not [event for event in events if event["type"] == "profile.changed"]
        assert await core.save_preferences({"address": "取消后可继续"})
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_restore_worker_failure_keeps_profile_and_cleans_new_dir(paths, backend, tmp_path, monkeypatch) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.save_preferences({"address": "旧档案"})
        backup = await core.backup(str(tmp_path / "old.zip"))
        await core.save_preferences({"address": "新档案"})
        preview = await core.preview_archive("lite", backup["path"])
        versions_before = {p.name for p in core.paths.profiles.iterdir()}
        original = core_module.restore_lite_backup_into_profile

        def boom(*args, **kwargs):
            raise RuntimeError("injected restore failure")

        monkeypatch.setattr(core_module, "restore_lite_backup_into_profile", boom)
        with pytest.raises(RuntimeError):
            await core.commit_archive(preview["preview_id"], confirm_replace=True)
        assert core.paths.active_version() == core.profile.version
        assert core.config.preferences()["address"] == "新档案"
        assert core._paused is False
        assert {p.name for p in core.paths.profiles.iterdir()} == versions_before
        assert await core.save_preferences({"address": "失败后仍可用"})
        monkeypatch.setattr(core_module, "restore_lite_backup_into_profile", original)
        result = await core.commit_archive(preview["preview_id"], confirm_replace=True)
        assert result["committed"] is True
        assert core.config.preferences()["address"] == "旧档案"
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_switch_failure_rolls_back_current_marker_and_services(paths, backend, tmp_path, monkeypatch) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.save_preferences({"address": "原档案"})
        backup = await core.backup(str(tmp_path / "rollback.zip"))
        await core.save_preferences({"address": "切换前"})
        preview = await core.preview_archive("lite", backup["path"])
        old_version = core.profile.version
        original_build = core._build_services
        attempted: list[str] = []

        def flaky_build(profile):
            if profile.version != old_version:
                attempted.append(profile.version)
                raise RuntimeError("injected build failure")
            return original_build(profile)

        monkeypatch.setattr(core, "_build_services", flaky_build)
        events = _collect_events(core)
        with pytest.raises(RuntimeError):
            await core.commit_archive(preview["preview_id"], confirm_replace=True)
        assert attempted and attempted[0] != old_version
        assert core.paths.active_version() == old_version
        assert core.profile.version == old_version
        assert core._paused is False
        assert not (core.paths.profiles / attempted[0]).exists()
        assert core.config.preferences()["address"] == "切换前"
        assert await core.save_preferences({"address": "回滚后仍可用"})
        assert not [event for event in events if event["type"] == "profile.changed"]
        again = await core.backup(str(tmp_path / "after-rollback.zip"))
        assert Path(again["path"]).is_file()
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_preview_is_bound_to_profile_version(paths, backend, tmp_path) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.save_preferences({"address": "版本一"})
        backup1 = await core.backup(str(tmp_path / "one.zip"))
        preview1 = await core.preview_archive("lite", backup1["path"])
        await core.save_preferences({"address": "版本二"})
        backup2 = await core.backup(str(tmp_path / "two.zip"))
        preview2 = await core.preview_archive("lite", backup2["path"])
        switched = await core.commit_archive(preview2["preview_id"], confirm_replace=True)
        assert switched["committed"] is True
        new_version = switched["profile_version"]
        with pytest.raises(ArchiveError):
            await core.commit_archive(preview1["preview_id"], confirm_replace=True)
        assert core.paths.active_version() == new_version
        assert core.config.preferences()["address"] == "版本二"
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_shutdown_waits_for_cancelled_snapshot_worker_before_closing_db(
    paths, backend, tmp_path, monkeypatch
) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        started = threading.Event()
        release = threading.Event()
        snapshot_dir = tmp_path / "shutdown-snapshot"
        snapshot_dir.mkdir()

        def slow_snapshot(profile):
            started.set()
            assert release.wait(5)
            return {"tmp_dir": snapshot_dir, "manifest": {}, "media_files": []}

        monkeypatch.setattr(core_module, "snapshot_lite_backup", slow_snapshot)
        backup_path = tmp_path / "shutdown-cancel.zip"
        backup_task = asyncio.create_task(core.backup(str(backup_path)))
        await wait_until(started.is_set, timeout=3)
        await wait_until(lambda: core._paused, timeout=2)
        backup_task.cancel()
        await asyncio.sleep(0.1)
        assert not backup_task.done(), "worker barrier keeps canceled backup task settling"
        shutdown_task = asyncio.create_task(core.shutdown())
        await asyncio.sleep(0.1)
        assert not shutdown_task.done()
        assert core.chat_db.scalar("SELECT COUNT(*) FROM messages") == 0
        with pytest.raises(CoreError):
            await core.save_preferences({"address": "关闭中"})
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(backup_task, timeout=5)
        await asyncio.wait_for(shutdown_task, timeout=5)
        assert not snapshot_dir.exists()
        assert not backup_path.exists()
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_shutdown_cancels_active_archive_and_waits_worker(paths, backend, tmp_path, monkeypatch) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        started = threading.Event()
        release = threading.Event()
        snapshot_dir = tmp_path / "active-snapshot"
        snapshot_dir.mkdir()

        def slow_snapshot(profile):
            started.set()
            assert release.wait(5)
            return {"tmp_dir": snapshot_dir, "manifest": {}, "media_files": []}

        monkeypatch.setattr(core_module, "snapshot_lite_backup", slow_snapshot)
        backup_path = tmp_path / "shutdown-active.zip"
        backup_task = asyncio.create_task(core.backup(str(backup_path)))
        await wait_until(started.is_set, timeout=3)
        shutdown_task = asyncio.create_task(core.shutdown())
        await asyncio.sleep(0.1)
        assert not shutdown_task.done()
        assert core.chat_db.scalar("SELECT COUNT(*) FROM messages") == 0
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(backup_task, timeout=5)
        await asyncio.wait_for(shutdown_task, timeout=5)
        assert not snapshot_dir.exists()
        assert not backup_path.exists()
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_shutdown_cancel_waits_snapshot_worker_settlement(
    paths, backend, tmp_path, monkeypatch
) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        started = threading.Event()
        release = threading.Event()
        snapshot_dir = tmp_path / "cancel-shutdown-snapshot"
        snapshot_dir.mkdir()

        def slow_snapshot(profile):
            started.set()
            assert release.wait(5)
            return {"tmp_dir": snapshot_dir, "manifest": {}, "media_files": []}

        monkeypatch.setattr(core_module, "snapshot_lite_backup", slow_snapshot)
        backup_path = tmp_path / "cancel-shutdown.zip"
        backup_task = asyncio.create_task(core.backup(str(backup_path)))
        await wait_until(started.is_set, timeout=3)
        shutdown_task = asyncio.create_task(core.shutdown())
        await asyncio.sleep(0.05)
        shutdown_task.cancel()
        await asyncio.sleep(0.1)
        assert not shutdown_task.done()
        assert core.chat_db.scalar("SELECT COUNT(*) FROM messages") == 0
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(shutdown_task, timeout=5)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(backup_task, timeout=5)
        assert not snapshot_dir.exists()
        assert not backup_path.exists()
        with pytest.raises(Exception):
            core.chat_db.scalar("SELECT COUNT(*) FROM messages")
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_profile_switch_awaits_old_index_and_chat_shutdown(paths, backend, tmp_path) -> None:
    core = make_core(paths, backend)
    # 启动或准备索引失败时也能清理，避免 finally 覆盖最初的异常。
    embed_release = asyncio.Event()
    shutdown_release = asyncio.Event()
    try:
        await configure_one_key(core)
        await core.memory.write_item(
            kind="chat", source_type="manual", source_id="switch-1", content="切换前记忆", speaker="user"
        )
        await core.set_recall_enabled(True)
        backup = await core.backup(str(tmp_path / "switch.zip"))
        preview = await core.preview_archive("lite", backup["path"])
        old_version = core.profile.version
        embed_started = asyncio.Event()
        original_embed = core.client.embed

        async def slow_embed(texts, *args, **kwargs):
            embed_started.set()
            await embed_release.wait()
            return await original_embed(texts, *args, **kwargs)

        core.client.embed = slow_embed
        started = await core.start_build_index()
        assert started["started"] is True
        await asyncio.wait_for(embed_started.wait(), timeout=3)
        old_task = core._index_task
        shutdown_started = asyncio.Event()
        old_chat = core.chat
        original_shutdown = old_chat.shutdown

        async def slow_shutdown():
            shutdown_started.set()
            await shutdown_release.wait()
            await original_shutdown()

        old_chat.shutdown = slow_shutdown
        events = _collect_events(core)
        commit_task = asyncio.create_task(core.commit_archive(preview["preview_id"], confirm_replace=True))
        await asyncio.wait_for(shutdown_started.wait(), timeout=5)
        await asyncio.sleep(0.05)
        assert not commit_task.done()
        assert old_task.done(), "old index task must be cancelled and awaited before closing resources"
        assert not [event for event in events if event["type"] == "profile.changed"]
        shutdown_release.set()
        result = await asyncio.wait_for(commit_task, timeout=5)
        assert result["committed"] is True
        assert result["profile_version"] != old_version
        assert core.paths.active_version() == result["profile_version"]
        assert (await core.memory_status())["state"] == "disabled"
        after_change = False
        for event in events:
            if event["type"] == "profile.changed":
                after_change = True
                continue
            if after_change:
                assert not str(event["type"]).startswith("memory.index_"), event
    finally:
        embed_release.set()
        shutdown_release.set()
        await core.shutdown()
