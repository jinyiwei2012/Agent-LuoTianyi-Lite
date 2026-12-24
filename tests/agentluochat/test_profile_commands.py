from __future__ import annotations

import asyncio

import pytest

import agentluo_lite.interaction.chat.timing as chat_module
from agentluo_lite.runtime.core import CoreError
from tests.agentluochat.conftest import (
    AutoPlayback,
    configure_one_key,
    make_core,
    wait_until,
)


async def _wait_index_done(core, timeout: float = 15.0) -> None:
    await wait_until(lambda: core._index_task is not None and core._index_task.done(), timeout=timeout)


@pytest.mark.asyncio
async def test_start_build_index_rejects_stale_expected_version_before_reservation_or_remote(
    paths, backend, tmp_path
) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.set_recall_enabled(True)
        await core.memory.write_item(
            kind="chat", source_type="manual", source_id="ver-guard", content="版本守卫材料。", speaker="user"
        )
        backup = await core.backup(str(tmp_path / "version-a.zip"))
        old_version = core.profile.version
        old_boot = await core.bootstrap()
        old_state = await core.memory_status()
        assert old_boot["profile"]["version"] == old_version
        assert old_state["profile_version"] == old_version

        preview = await core.preview_archive("lite", backup["path"])
        switched = await core.commit_archive(preview["preview_id"], confirm_replace=True)
        new_version = switched["profile_version"]
        assert new_version != old_version and core.profile.version == new_version
        boot = await core.bootstrap()
        state = await core.memory_status()
        assert boot["profile"]["version"] == new_version
        assert state["profile_version"] == new_version

        events = []
        core.events.subscribe(lambda event: events.append(event))
        requests_before = len(backend.requests)
        with pytest.raises(CoreError) as excinfo:
            await core.start_build_index(expected_profile_version=old_version)
        assert "档案" in str(excinfo.value) or "版本" in str(excinfo.value)
        assert core._index_build is None
        assert core._index_reserved is False
        assert core._index_task is None or core._index_task.done()
        await asyncio.sleep(0.1)
        assert len(backend.requests) == requests_before
        assert not [event for event in events if str(event["type"]).startswith("memory.index_")]

        await configure_one_key(core)
        await core.set_recall_enabled(True)
        started = await core.start_build_index(expected_profile_version=new_version)
        assert started == {"started": True}
        await _wait_index_done(core)
        await wait_until(
            lambda: [event for event in events if event["type"] == "memory.index_updated"][-1].get(
                "profile_version"
            )
            == new_version,
            timeout=3,
        )
        assert (await core.memory_status())["state"] == "ready"

        # 旧无参直接调用 API 保持兼容
        previous_task = core._index_task
        direct = await core.start_build_index()
        assert direct == {"started": True}
        await wait_until(
            lambda: core._index_task is not None
            and core._index_task is not previous_task
            and core._index_task.done(),
            timeout=15,
        )
        assert (await core.memory_status())["state"] == "ready"
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_profile_switch_preserves_tray_intent_before_new_chat_driver_starts(
    paths, backend, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.05)
    core = make_core(paths, backend)
    events = []
    plays = []

    async def collect(event):
        events.append(event)
        if event["type"] == "play":
            plays.append(event)

    core.events.subscribe(collect)
    try:
        await configure_one_key(core)
        await core.set_tts_consent(True)
        await core.set_window_state("tray")
        backup = await core.backup(str(tmp_path / "tray.zip"))
        preview = await core.preview_archive("lite", backup["path"])
        requests_before = len(backend.requests)
        restored = await core.commit_archive(preview["preview_id"], confirm_replace=True)
        assert restored["committed"] is True
        await asyncio.sleep(0.15)
        # Qt 尚未消费任何新窗口事件；仅切换档案不得产生模型或 TTS 调用
        assert len(backend.requests) == requests_before

        assert not core.config.tts_consent() and not core.config.auto_read()
        await configure_one_key(core)
        await core.set_tts_consent(True)
        await core.set_auto_read(True)
        await core.start()
        tray_touch = await core.touch("头")
        assert tray_touch["sound"] is False
        assert not [play for play in plays if play.get("kind") == "touch"]

        tts_before = len([r for r in backend.requests if "SpeechSynthesizer" in r["url"]])
        backend.chat_responses.append("[欣喜]托盘中的回复只显示文字。")
        await core.send_text("托盘里发一句")
        await wait_until(
            lambda: len(core.chat_db.query("SELECT * FROM messages WHERE role='assistant'")) == 1, timeout=8
        )
        await wait_until(lambda: not core.chat.has_unfinished_work(), timeout=5)
        assert len([r for r in backend.requests if "SpeechSynthesizer" in r["url"]]) == tts_before
        assert not plays
        assert any(event["type"] == "tray_notify" for event in events)

        await core.set_window_state("foreground")
        foreground_touch = await core.touch("手")
        assert foreground_touch["sound"] is True
        await wait_until(lambda: any(play.get("kind") == "touch" for play in plays), timeout=3)

        playback = AutoPlayback(core, status="completed")
        backend.chat_responses.append("[温柔]回到前台后的回复。")
        await core.send_text("回到前台聊一句")
        await wait_until(
            lambda: len([r for r in backend.requests if "SpeechSynthesizer" in r["url"]]) > tts_before,
            timeout=8,
        )
        await wait_until(lambda: len(playback.plays) >= 1, timeout=8)
        await wait_until(
            lambda: len(core.chat_db.query("SELECT * FROM messages WHERE role='assistant'")) == 2, timeout=8
        )
        await wait_until(lambda: not core.chat.has_unfinished_work(), timeout=8)
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_default_foreground_and_minimized_are_not_treated_as_tray(paths, backend, tmp_path) -> None:
    core = make_core(paths, backend)
    events = []
    core.events.subscribe(lambda event: events.append(event))
    try:
        await configure_one_key(core)
        startup_touch = await core.touch("手")
        assert startup_touch["sound"] is True
        await core.set_window_state("minimized")
        backup = await core.backup(str(tmp_path / "minimized.zip"))
        preview = await core.preview_archive("lite", backup["path"])
        await core.commit_archive(preview["preview_id"], confirm_replace=True)
        restored_touch = await core.touch("手")
        assert restored_touch["sound"] is True
        assert len([e for e in events if e["type"] == "play" and e.get("kind") == "touch"]) >= 2
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_tray_state_preserved_after_failed_switch_recovery(paths, backend, tmp_path) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.set_window_state("tray")
        backup = await core.backup(str(tmp_path / "tray-rollback.zip"))
        preview = await core.preview_archive("lite", backup["path"])
        old_version = core.profile.version
        original_switch = core.paths.switch_current

        def mutating_failure(version):
            original_switch(version)
            if version != old_version:
                raise RuntimeError("marker failure after mutation")

        core.paths.switch_current = mutating_failure
        with pytest.raises(RuntimeError):
            await core.commit_archive(preview["preview_id"], confirm_replace=True)
        assert core.paths.active_version() == old_version
        assert (await core.touch("头"))["sound"] is False
        await core.set_window_state("foreground")
        assert (await core.touch("手"))["sound"] is True
    finally:
        await core.shutdown()
