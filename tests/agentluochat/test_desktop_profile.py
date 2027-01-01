from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    import PySide6

    _PLUGINS_ROOT = Path(PySide6.__file__).resolve().parent / "plugins"
    if (_PLUGINS_ROOT / "platforms").is_dir():
        os.environ.setdefault("QT_QPA_PLATFORM_PLUGIN_PATH", str(_PLUGINS_ROOT / "platforms"))
        os.environ.setdefault("QT_PLUGIN_PATH", str(_PLUGINS_ROOT))
except Exception:  # pragma: no cover - PySide6 is a project dependency
    pass

from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox  # noqa: E402

import tests.agentluochat.test_desktop_ui as dui  # noqa: E402
from agentluo_lite.desktop import main_window as main_window_module  # noqa: E402
from agentluo_lite.desktop import settings_dialog as settings_module  # noqa: E402
from agentluo_lite.desktop import widgets as widgets_module  # noqa: E402
from agentluo_lite.desktop.archive_flow import ArchiveFlow  # noqa: E402
from agentluo_lite.desktop.main_window import MainWindow  # noqa: E402
from agentluo_lite.desktop.settings_dialog import SettingsDialog  # noqa: E402


@pytest.fixture(scope="session")
def qt_app():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app


@pytest.fixture()
def window_factory(qt_app, monkeypatch, tmp_path):
    monkeypatch.setattr(main_window_module, "StageWidget", dui.FakeStage)
    monkeypatch.setattr(main_window_module, "AudioController", dui.FakeAudio)
    windows: list[MainWindow] = []

    def _make(boot: dict[str, Any] | None = None, *, show: bool = True) -> tuple[MainWindow, dui.FakeEngine]:
        engine = dui.FakeEngine()
        root = tmp_path / f"install-{len(windows)}"
        root.mkdir()
        resources = tmp_path / f"resources-{len(windows)}"
        resources.mkdir()
        win = MainWindow(
            engine,
            root,
            resources,
            ui_state_path=tmp_path / f"ui-{len(windows)}.ini",
            smoke_mode=True,
        )
        windows.append(win)
        if show:
            win.show()
            win.resize(1100, 700)
            qt_app.processEvents()
        engine.ready.emit(boot if boot is not None else dui.make_boot([]))
        dui._pump(qt_app, 4)
        return win, engine

    yield _make
    for win in windows:
        win._quitting = True
        win._playback_timer.stop()
        win.audio.shutdown()
        win.hide()
        win.deleteLater()
    qt_app.processEvents()


def _open_settings(window: MainWindow, app: QApplication) -> SettingsDialog:
    window.open_settings()
    dui._pump(app)
    assert window.settings_dialog is not None
    return window.settings_dialog


def _answer_pending_memory_status(engine: dui.FakeEngine, state: dict[str, Any]) -> None:
    for call in list(engine.pending("memory_status")):
        engine.respond(call, value=state)


def test_bootstrap_failure_disables_actions_and_retry_recovers_new_profile(window_factory, qt_app) -> None:
    window, engine = window_factory(
        dui.make_boot([dui.make_message("a1", 1, content="A 消息")], profile_version="A"),
        show=True,
    )
    settings = _open_settings(window, qt_app)
    assert window.applied_profile_version == "A"

    # A -> B 成功
    engine.calls.clear()
    engine.event_received.emit({"type": "profile.changed", "version": "B"})
    dui._pump(qt_app)
    boot_b = engine.take("bootstrap")
    engine.respond(boot_b, value=dui.make_boot([dui.make_message("b1", 1, content="B 消息")], profile_version="B"))
    dui._pump(qt_app)
    assert window.profile_ready is True
    assert window.applied_profile_version == "B"
    assert window.history.view_of("b1")["content"] == "B 消息"
    assert window.input.isEnabled()
    assert window.send_btn.isEnabled() == bool(window.input.toPlainText().strip())

    # B -> C 后端成功但 Qt bootstrap 失败
    engine.calls.clear()
    engine.event_received.emit({"type": "profile.changed", "version": "C"})
    dui._pump(qt_app)
    boot_c = engine.take("bootstrap")
    assert window.profile_ready is False
    assert window.applied_profile_version == "B"
    for widget in (window.send_btn, window.input, window.image_btn, settings.calls_btn, window.moments_btn):
        assert not widget.isEnabled()
    window.input.setPlainText("失败草稿")
    engine.calls.clear()
    window.send_text()
    window.choose_image()
    window.stop_playback()
    assert window.call("send_text", ("直接发送",), {}, None) == ""
    window.open_call_records()
    window.open_moments()
    dui._pump(qt_app)
    assert engine.calls == []
    assert window.input.toPlainText() == "失败草稿"

    engine.respond(boot_c, ok=False, error="C bootstrap 失败")
    dui._pump(qt_app)
    assert window.profile_ready is False
    assert window.applied_profile_version == "B"
    assert window.history.view_of("b1")["content"] == "B 消息"
    assert not window.send_btn.isEnabled() and not window.input.isEnabled()
    assert "重试载入档案" in window.status_label.text()
    assert settings.refresh_history_btn.isEnabled()
    assert settings.refresh_history_btn.text() == "重试载入档案"
    engine.event_received.emit(
        {"type": "message.accepted", "message": dui.make_message("late-c", 2, content="失败期间消息")}
    )
    dui._pump(qt_app)
    assert window.history.view_of("late-c") is None

    # 可见重试操作走 bootstrap；成功后恢复新 C，且不混入 B/失败期行
    engine.calls.clear()
    settings.refresh_history_btn.click()
    dui._pump(qt_app)
    retry = engine.take("bootstrap")
    assert not window.profile_ready
    engine.respond(
        retry,
        value=dui.make_boot([dui.make_message("c1", 1, content="C 消息")], profile_version="C"),
    )
    dui._pump(qt_app)
    assert window.profile_ready is True
    assert window.applied_profile_version == "C"
    assert [view["id"] for view in window.history.views()] == ["c1"]
    assert window.history.view_of("b1") is None
    assert window.input.isEnabled()
    assert window.send_btn.isEnabled() == bool(window.input.toPlainText().strip())
    assert settings.refresh_history_btn.text() == "刷新历史"

    engine.calls.clear()
    window.input.setPlainText("恢复后发送")
    window.send_text()
    dui._pump(qt_app)
    send = engine.take("send_text")
    assert send["args"] == ("恢复后发送",)
    assert send["expected_profile_version"] == "C"


def _switch_to_b(engine: dui.FakeEngine) -> None:
    engine.event_received.emit({"type": "profile.changed", "version": "B"})
    engine.respond(engine.take("bootstrap"), value=dui.make_boot([], profile_version="B"))


@pytest.mark.parametrize("entry", ["image", "cancel_image", "backup", "lite", "upstream"])
def test_file_dialog_result_cannot_cross_profiles(window_factory, monkeypatch, entry) -> None:
    boot = dui.make_boot([], profile_version="A")
    boot["profile"]["import_available"] = True
    window, engine = window_factory(boot)

    def choose(*args, **kwargs):
        _switch_to_b(engine)
        if entry == "image":
            return "A.png", ""
        if entry == "cancel_image":
            return "", ""
        if entry == "backup":
            return "A.zip", ""
        return "A.zip"

    monkeypatch.setattr(QFileDialog, "getOpenFileName", choose)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", choose)
    monkeypatch.setattr(ArchiveFlow, "_choose_archive", choose)
    {
        "image": window.choose_image, "cancel_image": window.choose_image,
        "backup": window.create_backup_flow, "lite": window.restore_lite_flow,
        "upstream": window.import_upstream_flow,
    }[entry]()
    assert window.applied_profile_version == "B"
    calls = [(c["method"], c["args"], c["expected_profile_version"]) for c in engine.calls
             if c["method"] in {"send_image", "input_state", "backup", "preview_archive"}]
    assert calls == ([("input_state", ("picker_open",), "A")] if "image" in entry else [])


@pytest.mark.parametrize("entry", ["image", "backup", "preview", "confirm", "commit_error", "commit_ok"])
def test_late_file_results_are_ignored_except_successful_restore(window_factory, monkeypatch, entry) -> None:
    window, engine = window_factory(dui.make_boot([], profile_version="A"))
    notices = []

    def notice(parent, title, *args):
        notices.append(title)
        if entry == "confirm":
            _switch_to_b(engine)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "warning", notice)
    monkeypatch.setattr(QMessageBox, "information", notice)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: ("A.png", ""))
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: ("A", ""))
    monkeypatch.setattr(ArchiveFlow, "_choose_archive", lambda *_: "A.zip")
    preview = {"kind": "lite", "preview_id": "preview-A"}
    if entry == "image":
        window.choose_image()
        pending = engine.take("send_image")
        assert pending["args"] == ("A.png",)
    elif entry == "backup":
        window.create_backup_flow()
        pending = engine.take("backup")
        assert pending["args"] == ("A.zip",)
    else:
        window.restore_lite_flow()
        pending = engine.take("preview_archive")
        if entry != "preview":
            engine.respond(pending, value=preview)
            assert notices == ["确认整档恢复"]
            if entry == "confirm":
                assert not engine.pending("commit_archive")
                return
            pending = engine.take("commit_archive")
            notices.clear()
    assert pending["expected_profile_version"] == "A"
    _switch_to_b(engine)
    window.set_status("B 就绪")
    engine.respond(pending, ok=entry in {"backup", "preview", "commit_ok"},
                   value=preview if entry == "preview" else {"profile_version": "B"}, error="旧操作失败")
    assert notices == (["恢复完成"] if entry == "commit_ok" else [])
    if entry != "commit_ok":
        assert window.status_label.text() == "B 就绪"
        assert not engine.pending("commit_archive")


@pytest.mark.parametrize("method", ["set_tts_consent", "verify_model", "clear_model_key", "clear_cache", "save_one_key"])
@pytest.mark.parametrize("event_delivered", [True, False])
def test_settings_confirmation_is_bound_to_original_profile(
    window_factory, qt_app, monkeypatch, method, event_delivered
) -> None:
    window, engine = window_factory(dui.make_boot([], profile_version="A"))
    settings = _open_settings(window, qt_app)
    settings.one_key.setText("test-only")
    engine.calls.clear()

    def confirm(*args):
        if event_delivered:
            engine.event_received.emit({"type": "profile.changed", "version": "B"})
            boot_b = dui.make_boot([], profile_version="B")
            boot_b["settings"]["tts_consent"] = True
            engine.respond(engine.take("bootstrap"), value=boot_b)
        else:
            # 同索引确认的延迟通知场景，后台必须能看到最初的 A。
            window._boot_profile_version = "B"
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", confirm)
    actions = {
        "set_tts_consent": lambda: settings._toggle_tts_consent(True),
        "verify_model": lambda: settings._verify_model("chat"),
        "clear_model_key": lambda: settings._clear_model_key("chat"),
        "clear_cache": settings._clear_cache,
        "save_one_key": settings._save_one_key,
    }
    actions[method]()
    dui._pump(qt_app)
    if event_delivered:
        assert window.applied_profile_version == "B"
        assert not engine.pending(method)
        assert settings.tts_consent.isChecked()
    else:
        assert engine.take(method)["expected_profile_version"] == "A"


def test_clear_cache_shows_rejection_reason_and_refreshes_size(window_factory, qt_app, monkeypatch) -> None:
    window, engine = window_factory(dui.make_boot([], profile_version="A"))
    settings = _open_settings(window, qt_app)
    engine.calls.clear()
    warnings = []
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[1:]))
    settings._clear_cache()
    engine.respond(engine.take("clear_cache"), ok=False, error="正在备份，请稍后再试")
    assert warnings == [("清理朗读缓存失败", "正在备份，请稍后再试")]
    assert "正在备份" in window.status_label.text()
    engine.respond(engine.take("cache_size"), value=2048)
    assert "2.0 KB" in settings.cache_label.text()
    # 工作线程并发统计时，清理前的迟到回执不能覆盖清理后已展示的占用量。
    settings.refresh_cache()
    stale = engine.take("cache_size")
    engine.event_received.emit({"type": "cache.cleared", "freed": 2048})
    dui._pump(qt_app)
    engine.respond(engine.take("cache_size", -1), value=0)
    engine.respond(stale, value=2048)
    assert "0.0 KB" in settings.cache_label.text()


@pytest.mark.parametrize("ok", [True, False])
def test_late_settings_results_cannot_change_new_profile(window_factory, qt_app, monkeypatch, ok) -> None:
    window, engine = window_factory(dui.make_boot([], profile_version="A"))
    settings = _open_settings(window, qt_app)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[1:]))
    settings.pref_address.setText("旧档案改名")
    settings._save_preferences()
    key = settings._model_rows["chat"]["key"]
    key.setText("draft-A")
    settings._save_model("chat")
    settings._toggle_auto_read(False)
    settings._volume_save()
    settings._toggle_proactive(False)
    pending = [
        engine.take(name) for name in (
            "save_preferences", "save_manual_model", "set_auto_read", "set_volume", "set_proactive", "cache_size",
        )
    ]
    assert all(call["expected_profile_version"] == "A" for call in pending)

    engine.event_received.emit({"type": "profile.changed", "version": "B"})
    boot = dui.make_boot([], profile_version="B")
    boot["preferences"]["address"] = "新档案B昵称"
    engine.respond(engine.take("bootstrap"), value=boot)
    engine.respond(engine.take("cache_size", -1), value=2048)
    key.setText("draft-B")
    window.set_status("新档案就绪")
    for call in pending:
        value = {"address": "旧档案改名"} if call["method"] == "save_preferences" else 1024
        engine.respond(call, ok=ok, value=value, error="旧档案保存失败")
    dui._pump(qt_app)
    assert warnings == []
    assert window.boot["preferences"]["address"] == settings.pref_address.text() == "新档案B昵称"
    assert settings.pref_status.text() == ""
    assert key.text() == "draft-B"
    assert "2.0 KB" in settings.cache_label.text()
    assert window.status_label.text() == "新档案就绪"

    # 当前档案的成功与失败仍需反馈。
    settings.pref_address.setText("新称呼")
    settings._save_preferences()
    engine.respond(engine.take("save_preferences"), ok=ok, error="本次失败")
    assert window.boot["preferences"]["address"] == ("新称呼" if ok else "新档案B昵称")
    assert warnings == ([] if ok else [("保存失败", "本次失败")])


def test_settings_error_does_not_overwrite_reload_status_during_warning(window_factory, qt_app, monkeypatch) -> None:
    window, engine = window_factory(dui.make_boot([], profile_version="A"))
    settings = _open_settings(window, qt_app)

    def warn(*args):
        engine.event_received.emit({"type": "profile.changed", "version": "B"})

    monkeypatch.setattr(QMessageBox, "warning", warn)
    settings._toggle_auto_read(False)
    engine.respond(engine.take("set_auto_read"), ok=False, error="A 档案保存失败")
    assert not window.profile_ready
    assert "正在切换档案" in window.status_label.text()


def test_settings_ignores_result_with_another_profile_version(window_factory, qt_app) -> None:
    window, engine = window_factory(dui.make_boot([], profile_version="B"))
    settings = _open_settings(window, qt_app)
    settings.pref_address.setText("待保存的称呼")
    settings._save_preferences()
    call = engine.take("save_preferences")
    engine.result.emit({
        "id": call["id"], "profile_version": "A", "ok": True, "value": {"address": "其他档案的称呼"},
    })
    assert window.boot["preferences"]["address"] == ""
    assert settings.pref_status.text() == ""


def test_delayed_profile_event_index_uses_captured_version_envelope(window_factory, qt_app, monkeypatch) -> None:
    state_a = {
        "state": "error", "build_active": False, "enabled": True,
        "counts": {"items": 5, "chunks": 5}, "reason": "状态 A",
        "progress": {"status": "error", "processed": 0, "total": 0, "error": "状态 A"},
    }
    window, engine = window_factory(dui.make_boot([], profile_version="A"), show=True)
    _answer_pending_memory_status(engine, state_a)
    dui._pump(qt_app)
    settings = _open_settings(window, qt_app)
    _answer_pending_memory_status(engine, state_a)
    dui._pump(qt_app)
    assert settings.build_index_btn.isEnabled()
    engine.calls.clear()
    # 后端已 B 的 memory_status/progress 带 profile_version=B，但 Qt 仍应用 A：不得落入 B 的 3 条记忆状态
    window.refresh_memory()
    status_b = engine.take("memory_status")
    engine.respond(
        status_b,
        value={
            "profile_version": "B",
            "state": "error", "build_active": False, "enabled": True,
            "counts": {"items": 3, "chunks": 3}, "reason": "B 状态",
            "progress": {"status": "error", "processed": 0, "total": 0, "error": "B 状态"},
        },
    )
    dui._pump(qt_app)
    assert window.memory_state["counts"]["items"] == 5
    engine.event_received.emit(
        {"type": "memory.index_progress", "status": "building", "profile_version": "B", "processed": 1, "total": 3}
    )
    dui._pump(qt_app)
    assert window.memory_state.get("state") != "building"
    assert not settings.cancel_index_btn.isEnabled()

    def question(*args, **kwargs):
        # 模拟后端已切 B、但 profile.changed 事件尚未送达 Qt：当前界面仍应用 A，
        # 即使此处把当前属性改成 B，也必须使用确认前捕获的 A。
        window._boot_profile_version = "B"
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(settings_module.QMessageBox, "question", staticmethod(question))
    monkeypatch.setattr(settings_module.QMessageBox, "warning", staticmethod(lambda *a, **k: None))
    settings.build_index_btn.click()
    dui._pump(qt_app)
    start = engine.take("start_build_index")
    assert start["args"] == ()
    assert start["kwargs"] == {"expected_profile_version": "A"}
    assert start["expected_profile_version"] == "A"
    # 模拟后端按 B 档案拒绝 A 版本请求
    engine.respond(start, ok=False, error="索引建立请求对应的档案版本 A 与当前档案 B 不一致")
    dui._pump(qt_app)
    assert not any(call["method"] == "start_build_index" and call is not start for call in engine.calls)


def test_memory_dialog_single_live_binds_creation_profile_and_delete_envelope(
    window_factory, qt_app, monkeypatch
) -> None:
    window, engine = window_factory(
        dui.make_boot([dui.make_message("a1", 1, content="A")], profile_version="A"),
        show=True,
    )
    settings = _open_settings(window, qt_app)
    engine.calls.clear()
    settings._open_memory_list()
    dui._pump(qt_app)
    first = settings.memory_dialog
    assert isinstance(first, widgets_module.MemoryListDialog)
    req = engine.take("memory_list")
    settings._open_memory_list()
    dui._pump(qt_app)
    assert settings.memory_dialog is first
    assert len(engine.pending("memory_list")) == 1
    assert len(settings.findChildren(widgets_module.MemoryListDialog)) == 1
    engine.respond(
        req,
        value={"items": [{"id": "same-id", "kind": "chat", "local_time": "10:00", "content": "A 记忆"}], "status": {"state": "ready"}},
    )
    dui._pump(qt_app)
    first.list.setCurrentRow(0)

    # A -> B 成功：旧记忆窗口永久失效并隐藏，旧引用不再写入 B
    engine.calls.clear()
    engine.event_received.emit({"type": "profile.changed", "version": "B"})
    dui._pump(qt_app)
    boot_b = engine.take("bootstrap")
    engine.respond(boot_b, value=dui.make_boot([], profile_version="B"))
    dui._pump(qt_app)
    assert first.isHidden()
    assert settings.memory_dialog is None
    assert not first.is_live()
    assert not any(
        isinstance(w, widgets_module.MemoryListDialog) and w.isVisible()
        for w in qt_app.topLevelWidgets()
    )
    engine.calls.clear()
    first._delete()
    dui._pump(qt_app)
    assert engine.calls == []
    assert "档案已切换，请重新确认" in first.info.text()

    # B 中重新打开得到新窗口，同 id 的 B 记忆删除只会发 B 版本信封
    settings._open_memory_list()
    dui._pump(qt_app)
    second = settings.memory_dialog
    assert isinstance(second, widgets_module.MemoryListDialog) and second is not first
    req_b = engine.take("memory_list")
    engine.respond(
        req_b,
        value={"items": [{"id": "same-id", "kind": "chat", "local_time": "10:00", "content": "B 记忆"}], "status": {"state": "ready"}},
    )
    dui._pump(qt_app)
    second.list.setCurrentRow(0)
    monkeypatch.setattr(
        widgets_module.QMessageBox,
        "question",
        staticmethod(lambda *args, **kwargs: QMessageBox.StandardButton.Yes),
    )
    engine.calls.clear()
    second._delete()
    dui._pump(qt_app)
    delete_call = engine.take("delete_memory")
    assert delete_call["args"] == ("same-id",)
    assert delete_call["kwargs"] == {}
    assert delete_call["expected_profile_version"] == "B"
    engine.respond(delete_call, value={"deleted": True})
    dui._pump(qt_app)
    reload_call = engine.take("memory_list")
    assert reload_call["expected_profile_version"] == "B"
    second.hide()
    dui._pump(qt_app)


def test_moments_marks_only_the_painted_unread_batch(window_factory, qt_app) -> None:
    window, engine = window_factory(dui.make_boot([], profile_version="A"))
    window.refresh_moments_badge({"ok": True, "value": {"unread": 2}})
    engine.calls.clear()
    window.open_moments()
    dialog = window.moments_dialog
    page = {
        "posts": [{"id": "p", "content": "今天晴天", "created_at": "2026-12-21T10:00:00"}],
        "unread": 2,
        "inbox": [
            {"key": "comment:c", "source_type": "comment", "post_content": "一篇旧帖",
             "parent_content": "旧帖的评论", "content": "来自旧帖的新回复"},
            {"key": "post:d", "source_type": "diary", "content": "新的私密日记"},
        ],
    }
    first = engine.take("moments_list")
    assert first["kwargs"] == {"include_inbox": True}
    assert not engine.pending("mark_read")
    engine.respond(first, ok=False)
    dui._pump(qt_app)
    assert "加载失败" in dialog.unread_label.text()
    assert not engine.pending("mark_read")
    assert "2 条未读" in window.moments_btn.accessibleName()

    # 上一次加载晚到、首帧前关闭，都不能把尚未显示的回应标为已读。
    dialog.reload()
    dialog.reload()
    engine.respond(engine.take("moments_list"), value=page)
    dui._pump(qt_app)
    assert not engine.pending("mark_read")
    engine.respond(engine.take("moments_list"), value=page)
    dialog.close()
    dui._pump(qt_app)
    assert not engine.pending("mark_read")

    window.open_moments()
    engine.respond(engine.take("moments_list"), value=page)
    dui._pump(qt_app, 8)
    assert dialog.inbox.isVisible()
    for text in ("来自旧帖的新回复", "一篇旧帖", "旧帖的评论", "新的私密日记"):
        assert text in dialog.inbox.toPlainText()
    # 不同字体下第二条正文可能只露出顶端，滚动到最后一行才保证两条都显示过。
    bar = dialog.inbox.verticalScrollBar()
    bar.setValue(bar.maximum())
    dui._pump(qt_app)
    assert len(engine.pending("mark_read")) == 1
    mark = engine.take("mark_read")
    assert mark["expected_profile_version"] == "A"
    assert mark["kwargs"] == {"seen_ids": ["comment:c", "post:d"]}
    engine.event_received.emit({"type": "moments.updated", "reason": "read"})
    engine.respond(mark, value={"unread": 0})
    dui._pump(qt_app)
    assert window.moments_btn.accessibleName() == "动态"
    assert not dialog.unread_label.isVisible()
    assert dialog.inbox.isVisible()
    assert not engine.pending("mark_read")
    assert not any(call["kwargs"].get("include_inbox") for call in engine.pending("moments_list"))


def test_moments_unread_batch_keeps_visible_body_for_empty_or_blank_rows(window_factory, qt_app) -> None:
    window, engine = window_factory(dui.make_boot([], profile_version="A"))
    engine.calls.clear()
    window.open_moments()
    dialog = window.moments_dialog
    entries = [
        {"key": "comment:normal", "source_type": "comment",
         "content": "正常回复\n第二行\n第三行\n第四行\n第五行"},
        {"key": "post:blank-middle", "source_type": "post", "content": "  \t\n   "},
        {"key": "comment:ref", "source_type": "comment", "content": "带引用的回复\n补充一行\n再一行",
         "post_content": "原帖内容", "parent_content": "原评论"},
        {"key": "post:empty-last", "source_type": "post", "content": ""},
    ]
    page = {
        "posts": [{"id": "p", "content": "今天晴天", "created_at": "2026-12-21T10:00:00"}],
        "unread": len(entries),
        "inbox": entries,
    }
    engine.respond(engine.take("moments_list"), value=page)
    dui._pump(qt_app)
    text = dialog.inbox.toPlainText()
    assert "正常回复" in text and "带引用的回复" in text
    assert text.count("（无正文）") == 2
    assert not engine.pending("mark_read")
    bar = dialog.inbox.verticalScrollBar()
    for offset in range(bar.maximum(), -1, -1):
        bar.setValue(offset)
        qt_app.processEvents()
    dui._pump(qt_app)
    assert len(engine.pending("mark_read")) == 1
    mark = engine.take("mark_read")
    assert mark["kwargs"] == {"seen_ids": [entry["key"] for entry in entries]}


def test_moments_scroll_jump_and_post_paging_do_not_skip_unseen_replies(window_factory, qt_app) -> None:
    window, engine = window_factory(dui.make_boot([], profile_version="A"))
    engine.calls.clear()
    window.open_moments()
    dialog = window.moments_dialog
    page = {
        "posts": [{"id": str(i), "content": "旧帖", "created_at": "2026-12-21T10:00:00"} for i in range(10)],
        "has_more": True,
        "unread": 40,
        "inbox": [
            {"key": f"comment:{i}", "source_type": "comment", "content": f"回复 {i}\n第二行",
             "post_content": "多行\r\n原帖"} for i in range(40)
        ],
    }
    engine.respond(engine.take("moments_list"), value=page)
    dui._pump(qt_app)
    assert "40 条" in dialog.unread_label.text()
    assert not engine.pending("mark_read")
    bar = dialog.inbox.verticalScrollBar()
    bar.setValue(bar.maximum())
    dui._pump(qt_app)
    assert not engine.pending("mark_read")

    # 翻的是普通动态页，不能使正在阅读的收件列表失效。
    posts = dialog.post_list.verticalScrollBar()
    posts.setValue(posts.maximum())
    engine.respond(engine.take("moments_list"), value={"posts": [], "has_more": False})
    for offset in range(bar.maximum(), -1, -1):
        bar.setValue(offset)
        qt_app.processEvents()
    dui._pump(qt_app)
    assert len(engine.pending("mark_read")) == 1
    mark = engine.take("mark_read")
    assert mark["kwargs"] == {"seen_ids": [entry["key"] for entry in page["inbox"]]}
    # 确认时又收到新回应，旧批次与当前未读不再相符，更新两处计数并重新取列表。
    engine.respond(mark, value={"unread": 41})
    assert "41 条" in dialog.unread_label.text()
    assert "41 条未读" in window.moments_btn.accessibleName()
    assert engine.take("moments_list")["kwargs"] == {"include_inbox": True}


def test_moments_publish_survives_query_reload_and_preserves_new_draft(window_factory, qt_app, monkeypatch) -> None:
    window, engine = window_factory(dui.make_boot([], profile_version="A"), show=True)
    engine.calls.clear()
    window.open_moments()
    dui._pump(qt_app)
    moments = window.moments_dialog
    assert moments is not None
    for mark in list(engine.pending("mark_read")):
        engine.respond(mark, value={"ok": True})
    initial = engine.take("moments_list")
    engine.respond(initial, value={"posts": [], "unread": 0})
    dui._pump(qt_app)

    # 发布结果未返回前先收到 moments.updated 导致查询重载；不得使发布成功回调失效
    moments.new_post.setPlainText("第一条动态")
    engine.calls.clear()
    moments._publish_post()
    dui._pump(qt_app)
    publish = engine.take("publish_post")
    engine.event_received.emit({"type": "moments.updated"})
    dui._pump(qt_app)
    engine.respond(publish, value={"id": "post-1"})
    dui._pump(qt_app)
    assert moments.new_post.toPlainText() == ""
    pending_reloads = engine.pending("moments_list")
    assert pending_reloads
    engine.respond(
        pending_reloads[-1],
        value={
            "posts": [
                {"id": "post-1", "content": "第一条动态", "comment_count": 0, "created_at": "2026-12-21T10:00:00"}
            ],
            "unread": 0,
        },
    )
    dui._pump(qt_app)
    assert moments.post_list.item(1).text() == "已经到底了"
    assert moments.post_list.currentRow() == 0
    for req in list(engine.pending("moment_detail")):
        engine.respond(req, value={"id": "post-1", "author_type": "user", "created_at": "2026-12-21T10:00:00", "content": "第一条动态", "image_refs": [], "comments": [], "allow_comment": True, "status": "published", "source_type": "post"})
        break

    # 等待期间用户输入了新草稿：成功后不得清掉新草稿
    moments.new_post.setPlainText("第二版草稿")
    engine.calls.clear()
    moments._publish_post()
    dui._pump(qt_app)
    publish2 = engine.take("publish_post")
    moments.new_post.setPlainText("等待期间新写的内容")
    engine.respond(publish2, value={"id": "post-2"})
    dui._pump(qt_app)
    assert moments.new_post.toPlainText() == "等待期间新写的内容"

    # 错档案迟到发布成功不得清掉新草稿
    moments.new_post.setPlainText("错档案动态")
    engine.calls.clear()
    moments._publish_post()
    dui._pump(qt_app)
    stale_post = engine.take("publish_post")
    moments.new_post.setPlainText("错档案新草稿")
    engine.event_received.emit({"type": "profile.changed", "version": "B"})
    dui._pump(qt_app)
    boot_b = engine.take("bootstrap")
    engine.respond(boot_b, value=dui.make_boot([], profile_version="B"))
    dui._pump(qt_app)
    engine.respond(stale_post, value={"id": "post-stale"})
    dui._pump(qt_app)
    assert moments.isHidden()
    assert moments.new_post.toPlainText() == "错档案新草稿"


def test_moments_comment_survives_query_reload_and_wrong_profile_does_not_clear(
    window_factory, qt_app, monkeypatch
) -> None:
    window, engine = window_factory(dui.make_boot([], profile_version="A"), show=True)
    engine.calls.clear()
    window.open_moments()
    dui._pump(qt_app)
    moments = window.moments_dialog
    assert moments is not None
    for mark in list(engine.pending("mark_read")):
        engine.respond(mark, value={"ok": True})
    initial = engine.take("moments_list")
    engine.respond(
        initial,
        value={
            "posts": [
                {"id": "post-1", "content": "动态", "comment_count": 0, "created_at": "2026-12-21T10:00:00"}
            ],
            "unread": 0,
        },
    )
    dui._pump(qt_app)
    detail = engine.take("moment_detail")
    post_view = {
        "id": "post-1", "author_type": "user", "created_at": "2026-12-21T10:00:00",
        "content": "动态", "image_refs": [], "comments": [], "allow_comment": True,
        "status": "published", "source_type": "post",
    }
    engine.respond(detail, value=post_view)
    dui._pump(qt_app)
    moments.comment_input.setPlainText("评论内容")
    engine.calls.clear()
    moments._publish_comment()
    dui._pump(qt_app)
    comment = engine.take("comment")
    engine.event_received.emit({"type": "moments.updated"})
    dui._pump(qt_app)
    engine.respond(comment, value={"id": "comment-1"})
    dui._pump(qt_app)
    assert moments.comment_input.toPlainText() == ""
    pending_reloads = engine.pending("moments_list")
    assert pending_reloads
    engine.respond(
        pending_reloads[-1],
        value={
            "posts": [
                {"id": "post-1", "content": "动态", "comment_count": 1, "created_at": "2026-12-21T10:00:00"}
            ],
            "unread": 0,
        },
    )
    dui._pump(qt_app)
    detail_reloads = engine.pending("moment_detail")
    assert detail_reloads
    engine.respond(
        detail_reloads[-1],
        value=dict(
            post_view,
            comments=[{"author_type": "user", "content": "评论内容", "parent_comment_id": None}],
        ),
    )
    dui._pump(qt_app)
    assert "评论内容" in [label.text() for label in moments.detail.findChildren(dui.QLabel)]

    # 错档案迟到评论成功不得清掉新输入的草稿
    moments.comment_input.setPlainText("错档案旧评论")
    engine.calls.clear()
    moments._publish_comment()
    dui._pump(qt_app)
    stale_comment = engine.take("comment")
    moments.comment_input.setPlainText("错档案新草稿")
    engine.event_received.emit({"type": "profile.changed", "version": "B"})
    dui._pump(qt_app)
    boot_b = engine.take("bootstrap")
    engine.respond(boot_b, value=dui.make_boot([], profile_version="B"))
    dui._pump(qt_app)
    engine.respond(stale_comment, value={"id": "comment-stale"})
    dui._pump(qt_app)
    assert moments.isHidden()
    assert moments.comment_input.toPlainText() == "错档案新草稿"


_MINIMIZED_CHILD = r"""
import asyncio
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(os.environ["LITE_ROOT"])
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

import httpx

import tests.agentluochat.test_desktop_ui as dui
from agentluo_lite.runtime.core import Core
from agentluo_lite.desktop import main_window as mw
from agentluo_lite.infrastructure.platform.paths import InstallPaths
from tests.agentluochat.conftest import FakeBackend

tmp = Path(os.environ["LITE_PROBE_TMP"])
root = tmp / "install"
root.mkdir(parents=True, exist_ok=True)
shutil.copytree(ROOT / "resources", root / "resources", ignore=shutil.ignore_patterns("song_pack"))
paths = InstallPaths(root)
core = Core(paths, transport=httpx.MockTransport(FakeBackend().handler))


class CoreEngine(dui.FakeEngine):
    def __init__(self, core):
        super().__init__()
        self.core = core
        self.foreground_commands = 0
        self.tray_commands = 0
        self.playback_acks = []

    def invoke(self, op_id, method, args=(), kwargs=None, *, expected_profile_version=None):
        super().invoke(op_id, method, args, kwargs, expected_profile_version=expected_profile_version)
        if method == "set_window_state":
            state = str(args[0])
            asyncio.run(self.core.set_window_state(state))
            if state == "foreground":
                self.foreground_commands += 1
            elif state == "tray":
                self.tray_commands += 1
            self.respond(self.calls[-1], value={"ok": True})
        elif method == "playback_ended":
            self.playback_acks.append((tuple(args), expected_profile_version))
            asyncio.run(self.core.playback_ended(*args))
            self.respond(self.calls[-1], value={"ok": True})


engine = CoreEngine(core)
mw.StageWidget = dui.FakeStage
mw.AudioController = dui.FakeAudio
app = dui.QApplication([])
win = mw.MainWindow(engine, root, root / "resources", ui_state_path=tmp / "ui.ini", smoke_mode=True)
win.show()
app.processEvents()
actual_version = core.profile.version
engine.ready.emit(dui.make_boot([], profile_version=actual_version))
for _ in range(5):
    app.processEvents()
assert win.isVisible() and win.profile_ready
assert core.chat._tray is False

# 最小化不是托盘；不得发送 tray，也不得丢弃播放
win.showMinimized()
for _ in range(5):
    app.processEvents()
    time.sleep(0.02)
assert win.isMinimized(), "Qt 最小化状态未生效"
assert win._tray_intent is False
assert engine.tray_commands == 0
before_play = len(win.audio.actions)
engine.event_received.emit(
    {"type": "play", "play_id": "min-play", "kind": "say", "message_id": "m1", "audio_path": "x.wav", "lines": []}
)
for _ in range(4):
    app.processEvents()
assert win.current_play_event is not None and win.current_play_event.get("play_id") == "min-play"
assert any(action[0] == "play_event" for action in win.audio.actions[before_play:])
win.audio.finished.emit("min-play", "completed")
for _ in range(4):
    app.processEvents()
assert engine.playback_acks, "最小化期间播放结束未回报 playback_ended"
ack_args, ack_version = engine.playback_acks[-1]
assert ack_args == ("min-play", "completed")
assert ack_version == actual_version

# 从最小化显式恢复必须发送 foreground（即使 Qt isVisible 可能仍为 True）
before_foreground = engine.foreground_commands
win.show_main()
for _ in range(5):
    app.processEvents()
    time.sleep(0.02)
assert not win.isMinimized() and win.isVisible()
assert engine.foreground_commands == before_foreground + 1
assert win._tray_intent is False and win._core_foreground is True
assert core.chat._tray is False

# 最小化期间切档：不能误当托盘，不能发 tray；bootstrap 后仍非托盘
win.showMinimized()
for _ in range(5):
    app.processEvents()
    time.sleep(0.02)
assert win.isMinimized()
before_tray = engine.tray_commands
engine.calls.clear()
engine.event_received.emit({"type": "profile.changed", "version": "cut"})
for _ in range(3):
    app.processEvents()
assert not any(call["method"] == "set_window_state" and call["args"] == ("tray",) for call in engine.calls)
bootstrap = engine.take("bootstrap")
engine.respond(bootstrap, value=dui.make_boot([], profile_version=actual_version))
for _ in range(5):
    app.processEvents()
    time.sleep(0.02)
assert engine.tray_commands == before_tray
assert win._tray_intent is False
assert core.chat._tray is False
assert win.profile_ready

win._quitting = True
win.audio.shutdown()
win.hide()
app.processEvents()
print("MINIMIZED_OK", engine.foreground_commands, engine.tray_commands, core.chat._tray)
"""


@pytest.mark.skipif(os.name != "nt", reason="需要真实 Windows Qt/QPA 最小化语义")
def test_minimized_qt_core_playback_and_profile_cut_do_not_enter_tray(tmp_path: Path) -> None:
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[2]
    plugins = Path(PySide6.__file__).resolve().parent / "plugins"
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "windows"
    env["QT_QPA_PLATFORM_PLUGIN_PATH"] = str(plugins / "platforms")
    env["QT_PLUGIN_PATH"] = str(plugins)
    env["PYTHONIOENCODING"] = "utf-8"
    env["LITE_ROOT"] = str(root)
    env["LITE_PROBE_TMP"] = str(tmp_path)
    result = subprocess.run(
        [sys.executable, "-u", "-c", _MINIMIZED_CHILD],
        cwd=str(root),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    assert "MINIMIZED_OK" in result.stdout


@pytest.mark.asyncio
async def test_real_core_rejects_stale_expected_version_before_index_build(paths, backend) -> None:
    from agentluo_lite.runtime.core import CoreError
    from tests.agentluochat.conftest import make_core

    core = make_core(paths, backend)
    try:
        current = core.profile.version
        with pytest.raises(CoreError, match="档案已切换"):
            await core.start_build_index(expected_profile_version=current + "-stale")
        assert core._index_build is None
        assert not core._index_is_live()
    finally:
        await core.shutdown()
