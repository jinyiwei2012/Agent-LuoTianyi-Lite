from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    import PySide6

    _PLUGINS_ROOT = Path(PySide6.__file__).resolve().parent / "plugins"
    _PLATFORMS = _PLUGINS_ROOT / "platforms"
    if _PLATFORMS.is_dir():
        os.environ.setdefault("QT_QPA_PLATFORM_PLUGIN_PATH", str(_PLATFORMS))
        os.environ.setdefault("QT_PLUGIN_PATH", str(_PLUGINS_ROOT))
except Exception:  # pragma: no cover - PySide6 is a project dependency
    pass

from PIL import Image, ImageOps  # noqa: E402
from PySide6.QtCore import QObject, QPoint, Qt, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QMessageBox, QWidget  # noqa: E402

from agentluo_lite.application.profile.avatar_crop import MAX_AVATAR_BYTES, render_avatar_crop  # noqa: E402
from agentluo_lite.desktop import main_window as main_window_module  # noqa: E402
from agentluo_lite.desktop import settings_dialog as settings_module  # noqa: E402
from agentluo_lite.desktop.avatar_crop_dialog import (  # noqa: E402
    AvatarCropDialog,
    AvatarImageError,
    load_avatar_image,
)
from agentluo_lite.desktop.main_window import MainWindow  # noqa: E402
from agentluo_lite.desktop.settings_dialog import SettingsDialog  # noqa: E402
from agentluo_lite.infrastructure.models.registry import (  # noqa: E402
    PURPOSES,
    canonical_url,
    provider_descriptors,
    purpose_spec,
)


@pytest.fixture(scope="session")
def qt_app():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app


class FakeLive(QObject):
    def __init__(self) -> None:
        super().__init__()
        self.expressions: list[str] = []
        self.mouths: list[float] = []

    def set_expression(self, value: str) -> None:
        self.expressions.append(str(value))

    def set_mouth(self, value: float) -> None:
        self.mouths.append(float(value))


class FakeStage(QWidget):
    touched = Signal(str)

    def __init__(self, resources: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.resources = resources
        self.live = FakeLive()
        self.speech = QLabel("", self)
        self.thinking = False
        self.calls: list[tuple[str, Any]] = []
        self.lyrics: list[str | None] = []

    def set_thinking(self, visible: bool) -> None:
        self.thinking = bool(visible)
        self.calls.append(("thinking", bool(visible)))

    def show_speech(self, text: str) -> None:
        self.speech.setText(str(text))
        self.speech.show()
        self.calls.append(("speech", str(text)))

    def show_lyric(self, text: str | None) -> None:
        self.lyrics.append(text)
        self.calls.append(("lyric", text))


class FakeAudio(QObject):
    mouth_level = Signal(float)
    finished = Signal(str, str)
    progress = Signal(str, int, int)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.volume = 0.8
        self.is_playing = False
        self.current_play_id = ""
        self.actions: list[tuple[str, Any]] = []

    def set_volume(self, volume: float) -> None:
        self.volume = float(volume)
        self.actions.append(("volume", self.volume))

    def play_event(self, event: dict[str, Any]) -> None:
        self.is_playing = True
        self.current_play_id = event["play_id"]
        self.actions.append(("play_event", dict(event)))

    def play_local(self, path: str, *, title: str = "") -> str:
        self.actions.append(("play_local", (path, title)))
        return "local-test"

    def stop(self, play_id: str | None = None) -> None:
        self.is_playing = False
        self.current_play_id = ""
        self.actions.append(("stop", play_id))

    def shutdown(self) -> None:
        self.is_playing = False
        self.actions.append(("shutdown", None))


class FakeEngine(QObject):
    event_received = Signal(dict)
    ready = Signal(dict)
    failed = Signal(str)
    result = Signal(dict)
    finished = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[dict[str, Any]] = []
        self.shutdown_requested = False

    def invoke(
        self,
        op_id: str,
        method: str,
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] | None = None,
        *,
        expected_profile_version: str | None = None,
    ) -> None:
        self.calls.append(
            {
                "id": op_id,
                "method": method,
                "args": tuple(args),
                "kwargs": dict(kwargs or {}),
                "expected_profile_version": expected_profile_version,
                "done": False,
            }
        )

    def isRunning(self) -> bool:  # noqa: N802
        return True

    def request_shutdown(self) -> None:
        self.shutdown_requested = True

    def pending(self, method: str | None = None) -> list[dict[str, Any]]:
        return [
            call for call in self.calls
            if not call["done"] and (method is None or call["method"] == method)
        ]

    def take(self, method: str, index: int = 0) -> dict[str, Any]:
        matches = self.pending(method)
        assert matches, f"没有待处理的 {method} 调用：{[c['method'] for c in self.calls]}"
        return matches[index]

    def respond(self, call: dict[str, Any], *, ok: bool = True, value: Any = None, error: str = "boom") -> None:
        assert call["id"] not in {c["id"] for c in self.calls if c["done"]}, "同一调用不能重复应答"
        call["done"] = True
        payload: dict[str, Any] = {"id": call["id"], "ok": bool(ok)}
        if ok:
            payload["value"] = value
        else:
            payload["error"] = error
        self.result.emit(payload)


def make_message(mid: str, seq: int, *, role: str = "user", content: str = "你好", **extra: Any) -> dict[str, Any]:
    view = {
        "id": mid,
        "seq": seq,
        "role": role,
        "kind": extra.pop("kind", "text"),
        "content": content,
        "media": extra.pop("media", None),
        "media_id": extra.pop("media_id", None),
        "round_id": extra.pop("round_id", None),
        "segment_index": extra.pop("segment_index", None),
        "tone": extra.pop("tone", None),
        "expression": extra.pop("expression", None),
        "expression_id": extra.pop("expression_id", None),
        "status": extra.pop("status", "displayed"),
        "read_only": extra.pop("read_only", False),
        "meta": extra.pop("meta", {}),
        "created_at": extra.pop("created_at", "2026-12-21T10:00:00"),
        "local_time": extra.pop("local_time", "10:00"),
    }
    view.update(extra)
    return view


def make_models(overrides: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    purposes: dict[str, dict[str, Any]] = {}
    for purpose in PURPOSES:
        spec = purpose_spec(purpose)
        info: dict[str, Any] = {
            "label": spec.label,
            "usage": spec.usage,
            "base_url": spec.default_base_url,
            "model": spec.default_model,
            "provider": spec.providers[0].id,
            "providers": provider_descriptors(purpose),
            "requires_workspace_id": spec.requires_workspace_id,
            "base_url_editable": spec.base_url_editable,
            "has_key": True,
            "ready": True,
            "verified": False,
            "reason": "",
            "verification_message": "",
            "extra": {key: value for key, value in spec.extra_defaults},
        }
        if purpose == "tts":
            info["base_url"] = canonical_url("tts", "ws-demo")
        purposes[purpose] = info
    for purpose, patch in (overrides or {}).items():
        purposes[purpose].update(patch)
    return {"one_key": {"workspace_id": "ws-demo"}, "purposes": purposes}


def make_boot(
    messages: list[dict[str, Any]] | None = None,
    *,
    has_more: bool = False,
    models: dict[str, Any] | None = None,
    avatar: dict[str, Any] | None = None,
    profile_version: str = "v-test",
) -> dict[str, Any]:
    return {
        "version": "0.1.0",
        "profile": {"version": profile_version, "import_available": False},
        "paths": {"root": "", "data": "", "profile": "", "logs": ""},
        "history": {"messages": list(messages or []), "has_more": bool(has_more)},
        "models": models if models is not None else make_models(),
        "preferences": {
            "relationship": "", "address": "", "expression": "", "personality": "", "background": "",
        },
        "settings": {"volume": 0.8, "proactive_enabled": True, "auto_read": True, "tts_consent": False},
        "memory": {},
        "moments_unread": 0,
        "avatar": avatar if avatar is not None else {"configured": False, "path": "", "url": ""},
        "singing": {},
        "summary": {"summary": "", "profile": ""},
        "diary": {"recent": []},
        "tts": {"ready": False, "reason": "", "consent": False, "auto_read": True, "provider": "bailian_audio"},
    }


@pytest.fixture()
def window_factory(qt_app, monkeypatch, tmp_path):
    monkeypatch.setattr(main_window_module, "StageWidget", FakeStage)
    monkeypatch.setattr(main_window_module, "AudioController", FakeAudio)
    windows: list[MainWindow] = []

    def _make(
        boot: dict[str, Any] | None = None, *, show: bool = False, ui_state_path: Path | None = None,
    ) -> tuple[MainWindow, FakeEngine]:
        engine = FakeEngine()
        root = tmp_path / f"install-{len(windows)}"
        root.mkdir()
        resources = tmp_path / f"resources-{len(windows)}"
        resources.mkdir()
        win = MainWindow(
            engine,
            root,
            resources,
            ui_state_path=ui_state_path or tmp_path / f"ui-{len(windows)}.ini",
            smoke_mode=True,
        )
        windows.append(win)
        if show:
            win.show()
            win.resize(1100, 700)
            qt_app.processEvents()
        engine.ready.emit(boot if boot is not None else make_boot())
        _pump(qt_app, 4)
        return win, engine

    yield _make
    for win in windows:
        win._quitting = True
        win._playback_timer.stop()
        win.audio.shutdown()
        win.hide()
        win.deleteLater()
    qt_app.processEvents()


def _pump(app: QApplication, times: int = 3) -> None:
    for _ in range(times):
        app.processEvents()


def _open_settings(window: MainWindow, app: QApplication) -> SettingsDialog:
    window.open_settings()
    _pump(app)
    assert window.settings_dialog is not None
    return window.settings_dialog


def test_settings_history_refresh_only_history_page_and_merges_events(window_factory, qt_app) -> None:
    messages = [make_message(f"m{i}", i, content=f"旧消息{i}") for i in range(1, 13)]
    window, engine = window_factory(make_boot(messages, has_more=True), show=True)
    settings = _open_settings(window, qt_app)
    window.input.setPlainText("草稿不能丢")
    window.current_play_event = {"play_id": "play-1", "kind": "say"}
    stage_calls = list(window.stage.calls)
    audio_actions = list(window.audio.actions)
    reused = window.history._widgets["m1"]
    engine.calls.clear()

    settings.refresh_history_btn.click()
    _pump(qt_app)
    history_calls = [c for c in engine.calls if c["method"] == "history_page"]
    assert len(history_calls) == 1
    req = history_calls[0]
    assert req["args"] == (None, 60) and req["kwargs"] == {}
    assert all(c["method"] == "history_page" for c in engine.calls)
    assert not any(c["method"] == "bootstrap" for c in engine.calls)

    # 快照请求尚未返回期间：已有消息被事件更新，并且有新消息被接纳
    updated = make_message("m12", 12, content="事件更新后的新内容")
    fresh = make_message("m13", 13, content="刚接纳的新消息")
    engine.event_received.emit({"type": "message.updated", "message": updated})
    engine.event_received.emit({"type": "message.accepted", "message": fresh})
    stale_snapshot = [make_message(f"m{i}", i, content=f"旧消息{i}") for i in range(1, 13)]
    engine.respond(req, value={"messages": stale_snapshot, "has_more": True})
    _pump(qt_app, 5)

    assert window.history.view_of("m12")["content"] == "事件更新后的新内容"
    assert window.history.view_of("m13")["content"] == "刚接纳的新消息"
    assert [view["id"] for view in window.history.views()] == [f"m{i}" for i in range(1, 14)]
    assert window.history._widgets["m1"] is reused
    assert window.input.toPlainText() == "草稿不能丢"
    assert window.current_play_event == {"play_id": "play-1", "kind": "say"}
    assert window.stage.calls == stage_calls
    assert window.audio.actions == audio_actions
    assert "刷新历史失败" not in window.status_label.text()
    bar = window.history.verticalScrollBar()
    assert bar.value() == bar.maximum()


def test_history_refresh_preserves_offscreen_scroll_position(window_factory, qt_app) -> None:
    messages = [make_message(f"m{i}", i, content=f"较长的旧消息内容第 {i} 条，用来确保历史区域可以滚动查看。") for i in range(1, 28)]
    window, engine = window_factory(make_boot(messages, has_more=True), show=True)
    settings = _open_settings(window, qt_app)
    bar = window.history.verticalScrollBar()
    assert bar.maximum() > 150
    bar.setValue(90)
    _pump(qt_app)
    old_value = bar.value()
    engine.calls.clear()
    settings.refresh_history_btn.click()
    req = engine.take("history_page")
    engine.respond(req, value={"messages": messages, "has_more": True})
    _pump(qt_app, 5)
    assert bar.value() == old_value
    assert bar.value() < bar.maximum()


def test_history_refresh_stale_profile_and_superseded_request_are_fenced(window_factory, qt_app) -> None:
    window, engine = window_factory(make_boot([make_message("m1", 1, content="原档案")]), show=True)
    settings = _open_settings(window, qt_app)
    engine.calls.clear()

    settings.refresh_history_btn.click()
    old_req = engine.take("history_page")
    engine.event_received.emit({"type": "profile.changed", "version": "v2"})
    _pump(qt_app)
    bootstrap = engine.take("bootstrap")
    assert not hasattr(window.settings_dialog, "_refresh_models")
    # 旧档案的历史失败/旧快照都不得覆盖或弹出用户可见失败
    engine.respond(old_req, ok=False, error="旧档案错误不应显示")
    _pump(qt_app)
    assert "刷新历史失败" not in window.status_label.text()
    assert "旧档案错误不应显示" not in window.status_label.text()
    assert window.history.view_of("m1")["content"] == "原档案"
    # 重叠 bootstrap：旧档案回复迟到时不得覆盖最新档案
    stale_bootstrap = bootstrap
    engine.event_received.emit({"type": "profile.changed", "version": "v3"})
    _pump(qt_app)
    newer_boot = engine.take("bootstrap", 1)
    engine.respond(stale_bootstrap, value=make_boot([make_message("stale", 1, content="过期档案")]))
    _pump(qt_app)
    assert window.history.view_of("stale") is None
    assert window.history.view_of("m1")["content"] == "原档案"

    new_boot = make_boot([make_message("n1", 1, content="新档案消息")])
    engine.respond(newer_boot, value=new_boot)
    _pump(qt_app)
    assert window.history.view_of("n1")["content"] == "新档案消息"
    assert window.history.view_of("m1") is None

    # 同一档案内两次刷新：旧请求即使失败也不能覆盖较新的请求
    engine.calls.clear()
    settings.refresh_history_btn.click()
    first = engine.take("history_page")
    settings.refresh_history_btn.click()
    second = engine.take("history_page", 1)
    engine.respond(first, ok=False, error="第一次失败已过期")
    _pump(qt_app)
    assert "第一次失败已过期" not in window.status_label.text()
    engine.respond(second, value={"messages": [make_message("n1", 1, content="第二次快照")], "has_more": True})
    _pump(qt_app)
    assert window.history.view_of("n1")["content"] == "第二次快照"


def test_load_older_uses_before_seq_and_merges_without_reset(window_factory, qt_app) -> None:
    messages = [make_message(f"m{i}", i, content=f"消息{i}") for i in range(10, 13)]
    window, engine = window_factory(make_boot(messages, has_more=True), show=True)
    kept_bubble = window.history._widgets["m10"]
    engine.calls.clear()
    window.load_older()
    _pump(qt_app)
    req = engine.take("history_page")
    assert req["args"] == (10, 60)
    older = [make_message(f"m{i}", i, content=f"更早{i}") for i in range(8, 10)]
    engine.respond(req, value={"messages": older, "has_more": False})
    _pump(qt_app)
    assert [v["id"] for v in window.history.views()] == ["m8", "m9", "m10", "m11", "m12"]
    assert window.history._widgets["m10"] is kept_bubble
    assert window.history._older_btn.isHidden()

    # 切档后旧加载回调被丢弃
    window.load_older()
    pending = engine.calls[-1]
    engine.event_received.emit({"type": "profile.changed", "version": "v3"})
    _pump(qt_app)
    engine.respond(pending, ok=False, error="旧加载失败")
    _pump(qt_app)
    assert "旧加载失败" not in window.status_label.text()


def test_call_records_readonly_result_separate_and_fenced_pagination(window_factory, qt_app) -> None:
    window, engine = window_factory(show=True)
    settings = _open_settings(window, qt_app)
    settings.tabs.setCurrentIndex(3)
    engine.calls.clear()
    settings.calls_btn.click()
    _pump(qt_app)
    dialog = window.call_records_dialog
    assert dialog is not None
    first = engine.take("call_records")
    assert first["args"] == () and first["kwargs"] == {"offset": 0, "limit": 20}
    assert [c["method"] for c in engine.calls] == ["call_records"]
    records = [
        {
            "id": "call-1", "started_at": "2026-12-20T10:00:00", "ended_at": "2026-12-20T10:00:12",
            "duration_ms": 12500, "summary": "旧概要保留", "result": "", "read_only": 1,
            "created_at": "2026-12-20T10:00:13",
        },
        {
            "id": "call-2", "started_at": None, "ended_at": None,
            "duration_ms": None, "summary": "", "result": None, "read_only": 1,
            "created_at": "2026-12-20T10:01:00",
        },
    ]
    engine.respond(first, value={"items": records, "total": 3, "has_more": True, "read_only": True})
    _pump(qt_app)
    assert len(dialog.items) == 2 and len(dialog.cards) == 2
    first_labels = dialog.cards[0].labels
    assert "12.5 秒" in first_labels["duration"].text()
    assert "未记录（未知）" in first_labels["result"].text()
    assert "旧概要保留" in first_labels["summary"].text()
    assert "旧概要保留" not in first_labels["result"].text()
    second_labels = dialog.cards[1].labels
    assert "未记录" in second_labels["duration"].text()
    assert "未记录" in second_labels["summary"].text()
    assert dialog.load_more_btn.isVisible() and dialog.load_more_btn.isEnabled()

    dialog.load_more_btn.click()
    _pump(qt_app)
    more = engine.take("call_records")
    assert more["kwargs"] == {"offset": 2, "limit": 20}
    # 隐藏对话框后旧分页回调被隔离
    dialog.hide()
    _pump(qt_app)
    engine.respond(
        more,
        value={"items": [dict(records[0], id="call-late")], "total": 3, "has_more": False, "read_only": True},
    )
    _pump(qt_app)
    assert len(dialog.items) == 2 and all(card.record_id != "call-late" for card in dialog.cards)

    # 再次打开会重新加载；切档后旧请求回调被隔离并关闭对话框
    dialog.show()
    _pump(qt_app)
    reload_req = engine.take("call_records")
    assert reload_req["kwargs"] == {"offset": 0, "limit": 20}
    engine.event_received.emit({"type": "profile.changed", "version": "v2"})
    _pump(qt_app)
    assert dialog.isHidden()
    engine.respond(
        reload_req,
        value={"items": [dict(records[0], id="call-stale")], "total": 1, "has_more": False, "read_only": True},
    )
    _pump(qt_app)
    assert all(card.record_id != "call-stale" for card in dialog.cards)
    assert len(dialog.items) == 0
    assert all(call["method"] in {"call_records", "bootstrap"} for call in engine.calls)


def _wait_avatar_read(qt_app, settings):
    deadline = time.monotonic() + 5
    while not settings.choose_avatar_btn.isEnabled() and time.monotonic() < deadline:
        time.sleep(0.005)
        _pump(qt_app)
    assert settings.choose_avatar_btn.isEnabled()


@pytest.mark.parametrize("interrupt", ["switch", "close"])
def test_avatar_decode_off_ui_thread_drops_stale_result(
    window_factory, qt_app, monkeypatch, tmp_path, interrupt
):
    from PySide6.QtCore import QThreadPool

    source = tmp_path / "profile-a.png"
    Image.new("RGB", (64, 64), "pink").save(source)
    window, engine = window_factory(make_boot([], profile_version="A"))
    settings = _open_settings(window, qt_app)
    entered = threading.Event()
    release = threading.Event()
    threads = []
    opened = []

    def read(path):
        threads.append(threading.get_ident())
        entered.set()
        assert release.wait(5)
        return load_avatar_image(path)

    monkeypatch.setattr(settings_module.QFileDialog, "getOpenFileName", lambda *_: (str(source), "图片"))
    monkeypatch.setattr(settings_module, "load_avatar_image", read)
    monkeypatch.setattr(AvatarCropDialog, "exec", lambda *_: opened.append(True))
    try:
        settings.choose_avatar_btn.click()
        assert entered.wait(5)
        assert threads[0] != threading.get_ident()
        assert not settings.choose_avatar_btn.isEnabled()
        if interrupt == "switch":
            engine.event_received.emit({"type": "profile.changed", "version": "B"})
            engine.respond(engine.take("bootstrap"), value=make_boot([], profile_version="B"))
            assert window.applied_profile_version == "B"
        else:
            settings.close()
            settings.show()
    finally:
        release.set()
        assert QThreadPool.globalInstance().waitForDone(5000)
    _pump(qt_app)
    assert settings.choose_avatar_btn.isEnabled()
    assert not opened and not engine.pending("set_avatar")


def test_avatar_crop_controls_bounds_exif_and_cancel_vs_confirm(window_factory, qt_app, monkeypatch, tmp_path) -> None:
    source = tmp_path / "avatar.png"
    image = Image.new("RGB", (80, 40), (20, 20, 20))
    for x in range(80):
        for y in range(40):
            image.putpixel((x, y), (220, 40, 40) if x < 40 else (30, 40, 220))
    image.save(source, format="PNG")
    loaded = load_avatar_image(str(source))
    assert (loaded.width(), loaded.height()) == (80, 40)
    dialog = AvatarCropDialog(loaded, str(source))
    dialog.show()
    _pump(qt_app)
    base = dialog.crop_spec()
    assert set(base) == {"x", "y", "size"}
    assert all(type(value) is int for value in base.values())
    assert base["size"] >= 1
    assert 0 <= base["x"] and base["x"] + base["size"] <= 80
    assert 0 <= base["y"] and base["y"] + base["size"] <= 40
    assert dialog.preview_label.pixmap() is not None and not dialog.preview_label.pixmap().isNull()
    dialog.zoom_slider.setValue(250)
    _pump(qt_app)
    assert abs(dialog.canvas.zoom - 2.5) < 1e-6
    zoomed = dialog.crop_spec()
    assert zoomed["size"] < base["size"]
    canvas = dialog.canvas
    before_drag = dialog.crop_spec()
    QTest_mouse_drag(canvas, QPoint(170, 170), QPoint(135, 190))
    after_drag = dialog.crop_spec()
    assert after_drag != before_drag
    canvas.pan_by(100000, -100000)
    extreme = dialog.crop_spec()
    assert 0 <= extreme["x"] and extreme["x"] + extreme["size"] <= 80
    assert 0 <= extreme["y"] and extreme["y"] + extreme["size"] <= 40
    dialog.cancel_btn.click()
    assert dialog.result() == QDialog.DialogCode.Rejected

    # EXIF orientation=6：裁剪必须使用自动转置后的 20x40 源像素坐标
    exif_source = tmp_path / "exif.jpg"
    raw = Image.new("RGB", (40, 20), (0, 0, 0))
    for x in range(40):
        for y in range(20):
            raw.putpixel((x, y), (230, 30, 30) if x < 20 else (30, 30, 230))
    exif = Image.Exif()
    exif[0x0112] = 6
    raw.save(exif_source, format="JPEG", quality=98, exif=exif)
    transposed = load_avatar_image(str(exif_source))
    assert (transposed.width(), transposed.height()) == (20, 40)
    exif_dialog = AvatarCropDialog(transposed, str(exif_source))
    exif_dialog.show()
    _pump(qt_app)
    spec = exif_dialog.crop_spec()
    assert spec["size"] <= 20 and spec["x"] + spec["size"] <= 20 and spec["y"] + spec["size"] <= 40
    cropped = exif_dialog.canvas.cropped_image()
    assert cropped.width() == spec["size"] == cropped.height()
    with Image.open(exif_source) as handle:
        expected = ImageOps.exif_transpose(handle).convert("RGB")
    got_pixel = cropped.pixelColor(spec["size"] // 2, spec["size"] // 2)
    want_pixel = expected.getpixel((spec["x"] + spec["size"] // 2, spec["y"] + spec["size"] // 2))
    assert all(abs(g - w) <= 35 for g, w in zip((got_pixel.red(), got_pixel.green(), got_pixel.blue()), want_pixel))
    out_png, width, height = render_avatar_crop(exif_source.read_bytes(), spec)
    assert out_png.startswith(b"\x89PNG") and width == height == spec["size"]
    exif_dialog.cancel_btn.click()

    # 真实设置页：超限/无效文件在打开裁剪前拒绝；取消无 Core 调用；确认发送裁剪参数
    window, engine = window_factory(show=True)
    settings = _open_settings(window, qt_app)
    engine.calls.clear()
    monkeypatch.setattr(
        settings_module.QFileDialog,
        "getOpenFileName",
        staticmethod(lambda *args, **kwargs: (str(source), "图片")),
    )
    opened: list[Any] = []

    def fake_exec(self):
        opened.append(self)
        self.canvas.zoom_by(1.5)
        self.canvas.pan_by(-12, 8)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(AvatarCropDialog, "exec", fake_exec)
    settings.choose_avatar_btn.click()
    _wait_avatar_read(qt_app, settings)
    assert len(opened) == 1
    req = engine.take("set_avatar")
    assert req["args"] == (str(source),)
    assert set(req["kwargs"]) == {"crop"}
    crop = req["kwargs"]["crop"]
    assert set(crop) == {"x", "y", "size"} and all(type(v) is int for v in crop.values())
    new_avatar_path = tmp_path / "cropped.png"
    new_png, _, _ = render_avatar_crop(source.read_bytes(), crop)
    new_avatar_path.write_bytes(new_png)
    engine.respond(req, value={"configured": True, "path": str(new_avatar_path), "url": ""})
    _pump(qt_app)
    assert window.avatar["configured"] is True

    # 取消：不发出任何 Core 调用
    engine.calls.clear()
    monkeypatch.setattr(AvatarCropDialog, "exec", lambda self: QDialog.DialogCode.Rejected)
    settings.choose_avatar_btn.click()
    _wait_avatar_read(qt_app, settings)
    assert engine.calls == []

    # 超限文件和坏文件在打开对话框前拒绝，不调用 Core，也不构造裁剪对话框
    huge = tmp_path / "huge.png"
    with open(huge, "wb") as handle:
        handle.truncate(MAX_AVATAR_BYTES + 1)
    invalid = tmp_path / "bad.png"
    invalid.write_text("not an image", encoding="utf-8")
    constructed: list[Any] = []
    monkeypatch.setattr(settings_module, "AvatarCropDialog", lambda *a, **k: constructed.append((a, k)))
    warnings: list[str] = []
    monkeypatch.setattr(settings_module.QMessageBox, "warning", staticmethod(lambda *a, **k: warnings.append(str(a))))
    for bad_path in (huge, invalid):
        monkeypatch.setattr(
            settings_module.QFileDialog,
            "getOpenFileName",
            staticmethod(lambda *args, _p=bad_path, **kwargs: (str(_p), "图片")),
        )
        settings.choose_avatar_btn.click()
        _wait_avatar_read(qt_app, settings)
    assert constructed == []
    assert len(warnings) == 2
    assert engine.calls == []
    with pytest.raises(AvatarImageError):
        load_avatar_image(str(huge))
    with pytest.raises(AvatarImageError):
        load_avatar_image(str(invalid))


def QTest_mouse_drag(widget: QWidget, start: QPoint, end: QPoint) -> None:
    from PySide6.QtTest import QTest

    QTest.mousePress(widget, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
    QTest.mouseMove(widget, end)
    QTest.mouseRelease(widget, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, end)


def test_models_registry_controls_and_payload_rules(window_factory, qt_app, monkeypatch) -> None:
    window, engine = window_factory(show=True)
    old_embedding = {
        "base_url": "http://unsupported.example/v1",
        "provider": None,
        "ready": False,
        "reason": "文本向量化仅支持已适配的百炼服务地址，请重新保存配置",
    }
    boot = make_boot(models=make_models({"embedding": old_embedding}))
    window._apply_boot(boot)
    _pump(qt_app)
    settings = _open_settings(window, qt_app)
    settings.detail_mode.click()
    assert list(settings._model_rows) == list(PURPOSES)
    for purpose, row in settings._model_rows.items():
        spec = purpose_spec(purpose)
        assert row["base"].isReadOnly() is (not spec.base_url_editable)
        if not spec.base_url_editable:
            combo = row["provider"]
            providers = window.models["purposes"][purpose]["providers"]
            assert [(combo.itemData(i), combo.itemText(i)) for i in range(combo.count())] == [
                (item["id"], item["label"]) for item in providers
            ]
    engine.calls.clear()
    # 旧的不支持配置只显示未就绪，不静默保存
    assert "未就绪" in settings._model_rows["embedding"]["status"].text()
    assert "仅支持已适配" in settings._model_rows["embedding"]["status"].text()
    assert settings._model_rows["embedding"]["base"].text() == "http://unsupported.example/v1"
    assert engine.calls == []

    # 前三类允许自定义 HTTP(S) 地址并随保存提交
    chat = settings._model_rows["chat"]
    chat["base"].setText("http://127.0.0.1:18080/v1")
    chat["model"].setText("custom-chat-model")
    chat["key"].setText("sk-chat-new")
    settings._save_model("chat")
    _pump(qt_app)
    chat_call = engine.take("save_manual_model")
    assert chat_call["args"] == ("chat",)
    assert chat_call["kwargs"] == {
        "base_url": "http://127.0.0.1:18080/v1",
        "model": "custom-chat-model",
        "api_key": "sk-chat-new",
    }
    engine.respond(chat_call, value=None)
    _pump(qt_app)
    assert chat["key"].text() == ""

    # 后三类只用已适配服务商，绝不提交任意 base_url；TTS 同时提交业务空间编号
    settings.tts_workspace.setText("llm-ws-01")
    for purpose in ("tts", "embedding", "rerank"):
        row = settings._model_rows[purpose]
        row["model"].setText(f"m-{purpose}")
        row["key"].setText(f"sk-{purpose}")
        assert row["provider"].currentData() == "bailian"
        settings._save_model(purpose)
        _pump(qt_app)
        req = engine.take("save_manual_model")
        kwargs = req["kwargs"]
        assert "base_url" not in kwargs
        assert kwargs["provider"] == "bailian"
        assert kwargs["model"] == f"m-{purpose}"
        assert kwargs["api_key"] == f"sk-{purpose}"
        if purpose == "tts":
            assert kwargs["workspace_id"] == "llm-ws-01"
        else:
            assert "workspace_id" not in kwargs
        if purpose == "embedding":
            assert kwargs["extra"] == {"dimensions": 1024}
        engine.respond(req, value=None)
        _pump(qt_app)
        assert row["key"].text() == ""

    # 旧配置显式保存才重新配置
    emb = settings._model_rows["embedding"]
    emb["model"].setText("text-embedding-v4")
    settings._save_model("embedding")
    _pump(qt_app)
    explicit = engine.take("save_manual_model")
    assert explicit["kwargs"]["provider"] == "bailian"
    assert "base_url" not in explicit["kwargs"]
    assert "workspace_id" not in explicit["kwargs"]
    engine.respond(explicit, value=None)
    _pump(qt_app)

    # 一键配置同样清理密钥输入
    settings.one_mode.click()
    settings.one_key.setText("sk-one")
    monkeypatch.setattr(settings_module.QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.No))
    settings.save_one.click()
    assert not engine.pending("save_one_key")
    monkeypatch.setattr(settings_module.QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))
    settings._save_one_key()
    _pump(qt_app)
    one_call = engine.take("save_one_key")
    assert one_call["args"] == ("sk-one", "ws-demo")
    assert one_call["kwargs"] == {"activate": True}
    assert not settings.save_one.isEnabled()
    engine.respond(one_call, value=None)
    _pump(qt_app)
    assert settings.one_key.text() == ""

    # models.updated 通过与 info.providers 同步刷新控件
    changed = make_models(
        {"rerank": {"providers": [{"id": "bailian", "label": "已适配百炼（测试）"}], "provider": "bailian"}}
    )
    engine.event_received.emit({"type": "models.updated", "models": changed})
    _pump(qt_app)
    combo = settings._model_rows["rerank"]["provider"]
    assert [(combo.itemData(i), combo.itemText(i)) for i in range(combo.count())] == [
        ("bailian", "已适配百炼（测试）")
    ]


@pytest.mark.parametrize("result,notice", [("cancelled", "已取消"), ("error", "配置已变更")])
def test_rebuild_outcome_is_visible_alongside_usable_index(window_factory, qt_app, result, notice):
    window, engine = window_factory(show=True)
    settings = _open_settings(window, qt_app)
    engine.event_received.emit({
        "type": "memory.index_error" if result == "error" else "memory.index_updated",
        "state": "ready", "build_active": False, "enabled": True, "indexed_chunks": 1,
        "counts": {"items": 1, "chunks": 1}, "progress": {"status": result, "error": notice},
    })
    _pump(qt_app)
    assert "已向量化 1" in settings.memory_status.text()
    assert notice in settings.memory_progress.text() and "已完成" not in settings.memory_progress.text()
    assert settings.build_index_btn.isEnabled() and not settings.cancel_index_btn.isEnabled()


def test_memory_ui_uses_build_active_and_fences_stale_callbacks(window_factory, qt_app, monkeypatch) -> None:
    window, engine = window_factory(show=True)
    settings = _open_settings(window, qt_app)
    engine.calls.clear()

    # 进度事件不带 build_active：完整状态到达前仅以“临时活动”呈现
    engine.event_received.emit(
        {"type": "memory.index_progress", "status": "building", "processed": 0, "total": 4, "phase": "snapshot"}
    )
    _pump(qt_app)
    assert settings.cancel_index_btn.isEnabled() and not settings.build_index_btn.isEnabled()
    # 随后到达的完整状态是权威结果，可覆盖临时进度
    engine.calls.clear()
    window.refresh_memory()
    status_req = engine.take("memory_status")
    engine.respond(
        status_req,
        value={
            "state": "error", "build_active": False, "enabled": True,
            "counts": {"items": 4, "chunks": 9}, "reason": "上次失败",
            "progress": {"status": "error", "processed": 0, "total": 0, "error": "上次失败"},
        },
    )
    _pump(qt_app)
    assert settings.build_index_btn.isEnabled() and not settings.cancel_index_btn.isEnabled()

    # 无活动任务的 building 持久化状态归一为 error 并可重建；取消只在活动时可用
    engine.event_received.emit(
        {
            "type": "memory.index_updated",
            "state": "building",
            "build_active": False,
            "enabled": True,
            "counts": {"items": 4, "chunks": 9},
            "reason": "",
            "progress": {"status": "building", "processed": 3, "total": 9, "error": ""},
        }
    )
    _pump(qt_app)
    assert settings.build_index_btn.isEnabled()
    assert not settings.cancel_index_btn.isEnabled()
    assert "上次建立失败" in settings.memory_status.text() or "索引建立被中断" in settings.memory_progress.text()
    assert "正在建立索引" not in settings.memory_progress.text()
    assert "上次建立未完成" in settings.memory_progress.text()

    engine.calls.clear()
    settings._cancel_index()
    _pump(qt_app)
    assert all(call["method"] != "cancel_build_index" for call in engine.calls)

    # 活动状态使用权威 build_active：启用取消并禁用重建
    engine.event_received.emit(
        {
            "type": "memory.index_updated",
            "state": "building",
            "build_active": True,
            "enabled": True,
            "counts": {"items": 4, "chunks": 9},
            "reason": "索引正在建立中",
            "progress": {"status": "building", "processed": 2, "total": 9, "phase": "snapshot", "error": ""},
        }
    )
    _pump(qt_app)
    assert settings.cancel_index_btn.isEnabled() and not settings.build_index_btn.isEnabled()

    # 进度事件不带 build_active：活动期间作为临时活动更新
    engine.event_received.emit(
        {"type": "memory.index_progress", "status": "building", "processed": 5, "total": 9, "phase": "snapshot"}
    )
    _pump(qt_app)
    assert settings.cancel_index_btn.isEnabled()
    assert "5 / 9" in settings.memory_progress.text()

    # 用户明确开始重建：允许临时进度显示为活动；最终完整状态权威
    terminal = {
        "type": "memory.index_updated",
        "state": "error",
        "build_active": False,
        "enabled": True,
        "counts": {"items": 4, "chunks": 9},
        "reason": "上次失败",
        "progress": {"status": "error", "processed": 0, "total": 0, "error": "上次失败"},
    }
    engine.event_received.emit(terminal)
    _pump(qt_app)
    assert settings.build_index_btn.isEnabled() and not settings.cancel_index_btn.isEnabled()
    prompts: list[str] = []
    monkeypatch.setattr(
        settings_module.QMessageBox,
        "question",
        staticmethod(lambda *a, **k: prompts.append(str(a)) or QMessageBox.StandardButton.Yes),
    )
    settings.build_index_btn.click()
    _pump(qt_app)
    assert prompts and "可能产生费用" in prompts[-1] and "个人记忆正本" in prompts[-1] and "4 条" in prompts[-1]
    start_op = engine.take("start_build_index")
    engine.event_received.emit(
        {"type": "memory.index_progress", "status": "building", "processed": 1, "total": 9, "phase": "snapshot"}
    )
    _pump(qt_app)
    assert settings.cancel_index_btn.isEnabled() and not settings.build_index_btn.isEnabled()
    assert "1 / 9" in settings.memory_progress.text()
    engine.event_received.emit(
        {
            "type": "memory.index_updated",
            "state": "ready",
            "build_active": False,
            "enabled": True,
            "counts": {"items": 4, "chunks": 9},
            "reason": "",
            "indexed_chunks": 9,
            "progress": {"status": "ready", "processed": 9, "total": 9, "error": ""},
        }
    )
    _pump(qt_app)
    assert settings.build_index_btn.isEnabled() and not settings.cancel_index_btn.isEnabled()
    assert "上次建立已完成" in settings.memory_progress.text()
    # 最终状态之后迟到的旧进度不能把界面翻回建立中
    engine.event_received.emit(
        {"type": "memory.index_progress", "status": "building", "processed": 9, "total": 9, "phase": "snapshot"}
    )
    _pump(qt_app)
    assert not settings.cancel_index_btn.isEnabled() and settings.build_index_btn.isEnabled()
    assert "上次建立已完成" in settings.memory_progress.text()
    # 用户开始命令的旧回调不能覆盖最终状态
    engine.respond(start_op, value={"started": True})
    _pump(qt_app)
    assert settings.memory_progress.text() == "上次建立已完成。"

    # 刷新记忆状态的旧终端回调不能覆盖新一轮活动状态
    engine.calls.clear()
    window.refresh_memory()
    stale_status = engine.take("memory_status")
    engine.event_received.emit(
        {
            "type": "memory.index_updated",
            "state": "building",
            "build_active": True,
            "enabled": True,
            "counts": {"items": 4, "chunks": 9},
            "reason": "索引正在建立中",
            "progress": {"status": "building", "processed": 1, "total": 9, "error": ""},
        }
    )
    _pump(qt_app)
    engine.respond(
        stale_status,
        value={
            "state": "ready", "build_active": False, "enabled": True,
            "counts": {"items": 4, "chunks": 9}, "reason": "",
            "progress": {"status": "ready", "processed": 9, "total": 9, "error": ""},
        },
    )
    _pump(qt_app)
    assert settings.cancel_index_btn.isEnabled() and not settings.build_index_btn.isEnabled()
    assert "上次建立已完成" not in settings.memory_progress.text()

    # 取消请求仅在活动时发出；切档使旧动作回调失效
    settings.cancel_index_btn.click()
    _pump(qt_app)
    cancel_op = engine.take("cancel_build_index")
    engine.event_received.emit({"type": "profile.changed", "version": "v2"})
    _pump(qt_app)
    calls_before = len(engine.calls)
    engine.respond(cancel_op, value={"cancelled": True})
    _pump(qt_app)
    assert len(engine.calls) == calls_before


def test_public_settings_methods_events_and_no_private_cross_calls(window_factory, qt_app, monkeypatch) -> None:
    window, engine = window_factory(show=True)
    settings = _open_settings(window, qt_app)
    calls: list[str] = []
    for name in ("refresh_models", "refresh_avatar", "refresh_cache"):
        original = getattr(settings, name)
        monkeypatch.setattr(settings, name, lambda *a, _n=name, _o=original: (calls.append(_n), _o(*a))[1])
    engine.event_received.emit({"type": "models.updated", "models": make_models()})
    engine.event_received.emit({"type": "avatar.updated", "avatar": {"configured": False, "path": "", "url": ""}})
    engine.event_received.emit({"type": "cache.cleared", "freed": 0})
    _pump(qt_app)
    assert calls == ["refresh_models", "refresh_avatar", "refresh_cache"]
    source = Path(main_window_module.__file__).read_text(encoding="utf-8")
    assert "settings_dialog._" not in source
    engine_module = (main_window_module.__file__).replace("main_window.py", "engine.py")
    assert "_ready_event" not in Path(engine_module).read_text(encoding="utf-8")
    audio_path = main_window_module.__file__.replace("main_window.py", "audio.py")
    assert "started" not in Path(audio_path).read_text(encoding="utf-8").split("class AudioController", 1)[1]

    # 退出后不再发起新的界面命令，且在途回调被丢弃
    engine.calls.clear()
    window.refresh_local_history()
    pending = engine.take("history_page")
    window.request_quit()
    _pump(qt_app)
    engine.calls.clear()
    window.refresh_local_history()
    window.load_older()
    window.open_call_records()
    _pump(qt_app)
    assert engine.calls == []
    engine.respond(pending, ok=False, error="退出后迟到的失败")
    _pump(qt_app)
    assert "退出后迟到的失败" not in window.status_label.text()


def test_index_confirmation_cross_profile_is_cancelled(window_factory, qt_app, monkeypatch) -> None:
    state_a = {
        "state": "error", "build_active": False, "enabled": True,
        "counts": {"items": 5, "chunks": 5}, "reason": "孤儿状态",
        "progress": {"status": "error", "processed": 0, "total": 0, "error": "孤儿状态"},
    }
    state_b = {
        "state": "error", "build_active": False, "enabled": True,
        "counts": {"items": 3, "chunks": 3}, "reason": "B 档案",
        "progress": {"status": "error", "processed": 0, "total": 0, "error": "B 档案"},
    }
    window, engine = window_factory(make_boot([]), show=True)
    for call in list(engine.pending("memory_status")):
        engine.respond(call, value=state_a)
    _pump(qt_app)
    settings = _open_settings(window, qt_app)
    for call in list(engine.pending("memory_status")):
        engine.respond(call, value=state_a)
    _pump(qt_app)
    assert settings.build_index_btn.isEnabled()
    engine.calls.clear()

    def question(*args, **kwargs):
        engine.event_received.emit({"type": "profile.changed", "version": "v2"})
        bootstrap = engine.take("bootstrap")
        engine.respond(bootstrap, value=make_boot([make_message("b1", 1, content="B 消息")]))
        for call in list(engine.pending("memory_status")):
            engine.respond(call, value=state_b)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(settings_module.QMessageBox, "question", staticmethod(question))
    settings.build_index_btn.click()
    _pump(qt_app)
    assert not any(call["method"] == "start_build_index" for call in engine.calls)
    assert window.status_label.text() == "档案已切换，请重新确认"
    assert window.memory_state["counts"]["items"] == 3


def test_index_confirmation_state_change_same_profile_is_cancelled(window_factory, qt_app, monkeypatch) -> None:
    state_a = {
        "state": "error", "build_active": False, "enabled": True,
        "counts": {"items": 5, "chunks": 5}, "reason": "孤儿状态",
        "progress": {"status": "error", "processed": 0, "total": 0, "error": "孤儿状态"},
    }
    live_b = {
        "state": "building", "build_active": True, "enabled": True,
        "counts": {"items": 5, "chunks": 5}, "reason": "索引正在建立中",
        "progress": {"status": "building", "processed": 1, "total": 5, "phase": "snapshot", "error": ""},
    }
    window, engine = window_factory(make_boot([]), show=True)
    for call in list(engine.pending("memory_status")):
        engine.respond(call, value=state_a)
    _pump(qt_app)
    settings = _open_settings(window, qt_app)
    for call in list(engine.pending("memory_status")):
        engine.respond(call, value=state_a)
    _pump(qt_app)
    engine.calls.clear()

    def question(*args, **kwargs):
        engine.event_received.emit({"type": "memory.index_updated", **live_b})
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(settings_module.QMessageBox, "question", staticmethod(question))
    settings.build_index_btn.click()
    _pump(qt_app)
    assert not any(call["method"] == "start_build_index" for call in engine.calls)
    assert window.status_label.text() == "档案已切换，请重新确认"


def test_avatar_crop_confirmation_cross_profile_is_cancelled(window_factory, qt_app, monkeypatch, tmp_path) -> None:
    source = tmp_path / "avatar.png"
    Image.new("RGB", (40, 40), (190, 70, 90)).save(source)
    window, engine = window_factory(show=True)
    settings = _open_settings(window, qt_app)
    engine.calls.clear()
    monkeypatch.setattr(
        settings_module.QFileDialog,
        "getOpenFileName",
        staticmethod(lambda *args, **kwargs: (str(source), "图片")),
    )

    def fake_exec(self):
        engine.event_received.emit({"type": "profile.changed", "version": "v2"})
        bootstrap = engine.take("bootstrap")
        engine.respond(bootstrap, value=make_boot([]))
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(AvatarCropDialog, "exec", fake_exec)
    settings.choose_avatar_btn.click()
    _wait_avatar_read(qt_app, settings)
    assert not any(call["method"] == "set_avatar" for call in engine.calls)
    assert window.status_label.text() == "档案已切换，请重新确认"


def test_memory_delete_confirmation_cross_profile_is_cancelled(window_factory, qt_app, monkeypatch) -> None:
    from agentluo_lite.desktop import widgets as widgets_module

    window, engine = window_factory(show=True)
    settings = _open_settings(window, qt_app)
    engine.calls.clear()
    settings._open_memory_list()
    _pump(qt_app)
    dialog = settings.memory_dialog
    assert isinstance(dialog, widgets_module.MemoryListDialog)
    load_req = engine.take("memory_list")
    engine.respond(
        load_req,
        value={
            "items": [{"id": "mem-old", "kind": "chat", "local_time": "10:00", "content": "旧档案记忆"}],
            "status": {"state": "ready"},
        },
    )
    _pump(qt_app)
    dialog.list.setCurrentRow(0)
    engine.calls.clear()

    def question(*args, **kwargs):
        engine.event_received.emit({"type": "profile.changed", "version": "v2"})
        bootstrap = engine.take("bootstrap")
        engine.respond(bootstrap, value=make_boot([]))
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(widgets_module.QMessageBox, "question", staticmethod(question))
    dialog._delete()
    _pump(qt_app)
    assert not any(call["method"] == "delete_memory" for call in engine.calls)
    assert "档案已切换，请重新确认" in dialog.info.text()
    assert window.status_label.text() == "档案已切换，请重新确认"
    dialog.hide()
    dialog.deleteLater()


def test_queued_events_after_quit_do_not_play_or_mutate_ui(window_factory, qt_app) -> None:
    window, engine = window_factory(show=True)
    window.request_quit()
    _pump(qt_app)
    assert window._quitting and engine.shutdown_requested
    before_audio = list(window.audio.actions)
    before_stage = list(window.stage.calls)
    before_views = window.history.views()

    engine.event_received.emit(
        {"type": "play", "play_id": "late-play", "kind": "say", "audio_path": "late.wav", "message_id": "m1", "expression": "开心", "lines": []}
    )
    engine.event_received.emit(
        {"type": "present_segment", "message": make_message("late-msg", 20, role="assistant", content="迟到回复"), "expression_id": "happy"}
    )
    engine.event_received.emit(
        {"type": "message.accepted", "message": make_message("late-user", 21, role="user", content="迟到用户消息")}
    )
    engine.event_received.emit(
        {"type": "message.updated", "message": make_message("late-user", 21, role="user", content="迟到更新")}
    )
    engine.event_received.emit({"type": "chat.state", "state": "thinking"})
    engine.event_received.emit({"type": "avatar.expression", "expression": "开心"})
    engine.event_received.emit({"type": "play_stop", "play_id": "late-play"})
    _pump(qt_app)

    assert window.current_play_event is None
    assert window.audio.actions == before_audio
    assert window.stage.calls == before_stage
    assert window.history.views() == before_views


def test_chat_thumbnail_and_preview_apply_exif_without_changing_original(qt_app, tmp_path) -> None:
    from PySide6.QtWidgets import QScrollArea

    from agentluo_lite.desktop.widgets import ClickableImage, ImagePreviewDialog, MessageBubble

    source = tmp_path / "oriented.jpg"
    exif = Image.Exif()
    exif[274] = 6
    Image.new("RGB", (320, 180), "navy").save(source, format="JPEG", exif=exif)
    original = source.read_bytes()
    media = {"available": True, "path": str(source)}
    bubble = MessageBubble({"role": "user", "kind": "image", "media": media})
    preview = ImagePreviewDialog(str(source))
    try:
        thumbnail = bubble.findChild(ClickableImage).pixmap()
        full = preview.findChild(QScrollArea).widget().pixmap()
        assert thumbnail.height() == 250 and 139 <= thumbnail.width() <= 141
        assert full.height() > full.width() > 0
        assert source.read_bytes() == original
    finally:
        preview.close()
        bubble.close()


def test_uncropped_phone_avatar_keeps_camera_orientation_in_chat_and_settings(window_factory, qt_app, tmp_path):
    # 手机恢复的头像可能保留相机 EXIF，方向 6 将原图左红右蓝变成上红下蓝。
    path = tmp_path / "phone-avatar.jpg"
    raw = Image.new("RGB", (640, 360), "blue")
    raw.paste("red", (0, 0, 320, 360))
    exif = Image.Exif()
    exif[274] = 6
    raw.save(path, format="JPEG", exif=exif)
    original = path.read_bytes()
    avatar = {"configured": True, "path": str(path)}
    window, _ = window_factory(make_boot([make_message("m1", 1, role="user")], avatar=avatar), show=True)
    settings = _open_settings(window, qt_app)
    badge = window.history._widgets["m1"]._avatar
    for widget, side in ((badge, 34), (settings.avatar_preview, 80)):
        image = widget.pixmap().toImage()
        assert image.width() == image.height() == side
        assert image.pixelColor(side // 4, side // 4).red() > 200
        assert image.pixelColor(side // 4, 3 * side // 4).blue() > 200
    assert path.read_bytes() == original


def test_message_bubble_applies_user_avatar_on_construction_reset_and_new_message(window_factory, qt_app, tmp_path) -> None:
    avatar = tmp_path / "user_avatar.png"
    Image.new("RGB", (24, 24), (180, 90, 120)).save(avatar)
    avatar_info = {"configured": True, "path": str(avatar), "url": ""}
    window, engine = window_factory(make_boot([make_message("m1", 1, role="user", content="你好")], avatar=avatar_info), show=True)
    assert not window.history._widgets["m1"]._avatar.pixmap().isNull()

    engine.event_received.emit({"type": "message.accepted", "message": make_message("m2", 2, role="user", content="新消息")})
    _pump(qt_app)
    assert not window.history._widgets["m2"]._avatar.pixmap().isNull()

    window._apply_boot(make_boot([make_message("m3", 3, role="user", content="重置后")], avatar=avatar_info))
    _pump(qt_app)
    assert not window.history._widgets["m3"]._avatar.pixmap().isNull()


def test_failed_bootstrap_fences_profile_actions_and_old_callbacks(window_factory, qt_app, monkeypatch) -> None:
    from agentluo_lite.desktop import widgets as widgets_module

    window, engine = window_factory(make_boot([make_message("old1", 1, content="旧档案消息")]), show=True)
    settings = _open_settings(window, qt_app)

    # 旧档案打开记忆列表、动态、通话记录，并留有在途回调
    settings._open_memory_list()
    _pump(qt_app)
    memory_dialog = settings.memory_dialog
    assert isinstance(memory_dialog, widgets_module.MemoryListDialog)
    memory_load = engine.take("memory_list")
    engine.respond(
        memory_load,
        value={"items": [{"id": "oldmem", "kind": "chat", "local_time": "10:00", "content": "旧记忆"}], "status": {"state": "ready"}},
    )
    _pump(qt_app)
    assert memory_dialog.list.count() == 1
    memory_dialog.list.setCurrentRow(0)
    assert memory_dialog.list.currentItem() is not None
    assert memory_dialog._ready()
    monkeypatch.setattr(widgets_module.QMessageBox, "question", staticmethod(lambda *args, **kwargs: QMessageBox.StandardButton.Yes))
    engine.calls.clear()
    memory_dialog._delete()
    _pump(qt_app)
    pending_delete = engine.take("delete_memory")

    engine.calls.clear()
    window.refresh_moments_badge()
    badge_req = engine.take("moments_list")
    window.open_moments()
    _pump(qt_app)
    moments = window.moments_dialog
    assert moments is not None
    pending_moments = engine.pending("moments_list")
    assert len(pending_moments) >= 2
    moments_req = pending_moments[-1]
    settings.calls_btn.click()
    _pump(qt_app)
    call_dialog = window.call_records_dialog
    assert call_dialog is not None
    call_req = engine.take("call_records")

    # 档案切换后 bootstrap 失败：保持 profile_ready false，不销毁旧历史，但旧 UI 不可用
    engine.event_received.emit({"type": "profile.changed", "version": "v2"})
    _pump(qt_app)
    assert window.profile_ready is False
    bootstrap = engine.take("bootstrap")
    engine.respond(bootstrap, ok=False, error="bootstrap boom")
    _pump(qt_app)
    assert window.profile_ready is False
    assert "bootstrap boom" in window.status_label.text()
    assert window.history.view_of("old1")["content"] == "旧档案消息"
    assert memory_dialog.isHidden() and moments.isHidden() and call_dialog.isHidden()
    assert settings.memory_dialog is None

    # 旧档案在途回调全部丢弃：不删/不加载/不刷新未读/不填动态/不填通话记录
    engine.calls.clear()
    engine.respond(pending_delete, value={"deleted": True})
    engine.respond(badge_req, value={"unread": 9})
    engine.respond(
        moments_req,
        value={"posts": [{"id": "oldp", "content": "旧动态", "comment_count": 0, "created_at": "2026-12-21T10:00:00"}], "unread": 2},
    )
    engine.respond(
        call_req,
        value={"items": [{"id": "oldcall", "started_at": None, "ended_at": None, "duration_ms": 0, "summary": "", "result": "旧结果"}], "total": 1, "has_more": False, "read_only": True},
    )
    _pump(qt_app)
    assert engine.calls == []
    assert "9" not in window.moments_btn.accessibleName()
    assert moments._posts == []
    assert call_dialog.cards == []

    # 失败后旧/新消息事件不能混入旧历史
    engine.event_received.emit({"type": "message.accepted", "message": make_message("new-after-fail", 2, content="新消息")})
    engine.event_received.emit({"type": "present_segment", "message": make_message("newp", 3, role="assistant", content="迟到"), "expression_id": "normal"})
    _pump(qt_app)
    assert window.history.view_of("new-after-fail") is None
    assert window.history.view_of("old1")["content"] == "旧档案消息"

    # 失败后直接调用历史刷新/发送动作均拒绝；设置页“重试载入档案”仍可用
    engine.calls.clear()
    window.refresh_local_history()
    window.load_older()
    window.open_call_records()
    window.open_moments()
    window.input.setPlainText("失败期间草稿")
    window.send_text()
    _pump(qt_app)
    assert engine.calls == []
    assert window.input.toPlainText() == "失败期间草稿"
    assert not window.send_btn.isEnabled() and not window.input.isEnabled()
    window.memory_state = {
        "state": "error", "build_active": False, "enabled": True,
        "counts": {"items": 1, "chunks": 1}, "reason": "旧错误",
        "progress": {"status": "error", "processed": 0, "total": 0, "error": "旧错误"},
    }
    settings.update_memory_ui()
    settings.build_index_btn.click()
    _pump(qt_app)
    assert not any(call["method"] == "start_build_index" for call in engine.calls)
    memory_dialog.show()
    _pump(qt_app)
    assert memory_dialog.isHidden()
    memory_dialog._delete()
    _pump(qt_app)
    assert not any(call["method"] == "delete_memory" for call in engine.calls)
    settings.calls_btn.click()
    window.open_moments()
    _pump(qt_app)
    assert not any(call["method"] in {"call_records", "moments_list", "mark_read"} for call in engine.calls)
    assert settings.refresh_history_btn.isEnabled()
    assert settings.refresh_history_btn.text() == "重试载入档案"
    settings.refresh_history_btn.click()
    _pump(qt_app)
    retry_req = engine.take("bootstrap")
    assert retry_req["kwargs"] == {}
    engine.respond(retry_req, ok=False, error="retry still failing")
    _pump(qt_app)
    assert window.profile_ready is False
    memory_dialog.hide()
    memory_dialog.deleteLater()


def test_close_choice_persists_and_exits_without_entering_tray(window_factory, qt_app, tmp_path, monkeypatch):
    state = tmp_path / "ui_state.ini"
    window, engine = window_factory(show=True, ui_state_path=state)
    settings = _open_settings(window, qt_app)
    assert not settings.close_action.isVisible()
    tabs = settings.tabs
    assert [tabs.tabText(i) for i in (4, 5)] == ["程序运行", "使用说明"]
    tabs.setCurrentIndex(4)
    assert settings.close_action.isVisible() and settings.cache_label.isVisible()
    assert settings.close_action.currentText() == "驻留系统托盘"
    settings.close_action.setCurrentText("退出程序")
    settings.close()
    assert window.isVisible() and not engine.shutdown_requested
    window.hide()

    restored, worker = window_factory(make_boot(profile_version="another"), show=True, ui_state_path=state)
    assert _open_settings(restored, qt_app).close_action.currentText() == "退出程序"
    restored.settings_dialog.close()
    monkeypatch.setattr(QMessageBox, "question", lambda *args: pytest.fail("直接退出不应询问托盘状态"))
    restored.tray = None
    restored.close()
    _pump(qt_app)
    assert worker.shutdown_requested
    assert not restored.isVisible()
    assert ("shutdown", None) in restored.audio.actions
    assert not any(c["args"] == ("tray",) for c in worker.pending("set_window_state"))


def test_tray_unavailable_can_cancel_close(window_factory, qt_app, monkeypatch):
    window, engine = window_factory(show=True)
    window.tray = None
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No)
    window.close()
    _pump(qt_app)
    assert window.isVisible() and not engine.shutdown_requested


def test_close_choice_can_switch_back_to_tray(window_factory, qt_app):
    window, engine = window_factory(show=True)
    settings = _open_settings(window, qt_app)
    settings.tabs.setCurrentIndex(4)
    settings.close_action.setCurrentText("退出程序")
    settings.close_action.setCurrentText("驻留系统托盘")
    settings.close()
    window.tray = object()
    window._tray_hint_shown = True
    engine.calls.clear()
    window.close()
    _pump(qt_app)
    assert not window.isVisible() and not engine.shutdown_requested
    assert engine.take("set_window_state")["args"] == ("tray",)
    window.show_main()
    assert window.isVisible()


def test_tray_and_background_updates_do_not_overwrite_toolbar(window_factory, qt_app):
    from unittest.mock import Mock

    window, engine = window_factory(show=True)
    window.tray = Mock()
    window._tray_hint_shown = True
    window.close()
    _pump(qt_app)
    assert not window.status_label.text()
    engine.event_received.emit({"type": "tray_notify", "title": "洛天依", "body": "你好呀"})
    _pump(qt_app)
    window.tray.showMessage.assert_called_once()
    window.show_main()
    assert not window.status_label.text() and not window.status_label.toolTip()
    engine.event_received.emit({"type": "dynamics.checked", "failed": 1})
    _pump(qt_app)
    error = window.status_label.text()
    assert "失败" in error
    engine.event_received.emit({"type": "maintenance.updated"})
    engine.event_received.emit({"type": "dynamics.checked", "replied": 1})
    window._on_touch("head")
    engine.respond(engine.take("touch"), value={"sound": False})
    _pump(qt_app)
    assert window.status_label.text() == error


def test_hidden_tray_profile_switch_mutes_new_core_and_foreground_resets(window_factory, qt_app) -> None:
    from PySide6.QtGui import QCloseEvent

    window, engine = window_factory(show=True)
    window.tray = object()  # 模拟系统托盘可用；仅走显式关闭入托盘路径
    window._tray_hint_shown = True
    close_event = QCloseEvent()
    window.closeEvent(close_event)
    _pump(qt_app)
    assert not window.isVisible()
    assert window._tray_intent is True
    engine.calls.clear()

    engine.event_received.emit({"type": "profile.changed", "version": "v2"})
    _pump(qt_app)
    assert engine.calls and engine.calls[0]["method"] == "set_window_state"
    assert engine.calls[0]["args"] == ("tray",)
    assert engine.calls[1]["method"] == "bootstrap"
    tray_call = engine.take("set_window_state")
    engine.respond(tray_call, value={"ok": True})
    bootstrap = engine.take("bootstrap")
    engine.respond(bootstrap, value=make_boot([make_message("b1", 1, content="B 消息")], profile_version="v-B"))
    _pump(qt_app)
    assert window.profile_ready is True
    assert not window.isVisible()
    state_calls = [call for call in engine.calls if call["method"] == "set_window_state"]
    assert len(state_calls) == 1 and state_calls[0]["args"] == ("tray",)

    # 成功切档后仍隐藏：即使有迟到播放事件也不出声、不设置当前播放
    before_audio = list(window.audio.actions)
    engine.event_received.emit(
        {"type": "play", "play_id": "hidden-play", "kind": "say", "message_id": "b1", "audio_path": "hidden.wav", "lines": []}
    )
    _pump(qt_app)
    assert window.current_play_event is None
    assert not any(action[0] == "play_event" for action in window.audio.actions[len(before_audio):])

    # 显式前台恢复才发 foreground 并清除托盘意图
    engine.calls.clear()
    window.show_main()
    _pump(qt_app)
    foreground = engine.take("set_window_state")
    assert foreground["args"] == ("foreground",)
    engine.respond(foreground, value={"ok": True})
    _pump(qt_app)
    assert window.isVisible()
    assert window._tray_intent is False
    after_audio = list(window.audio.actions)
    engine.event_received.emit(
        {"type": "play", "play_id": "shown-play", "kind": "say", "message_id": "b1", "audio_path": "shown.wav", "lines": []}
    )
    _pump(qt_app)
    assert any(action[0] == "play_event" for action in window.audio.actions[len(after_audio):])


def test_call_records_plain_text_and_bounded_strings(window_factory, qt_app) -> None:
    window, engine = window_factory(show=True)
    _open_settings(window, qt_app).calls_btn.click()
    _pump(qt_app)
    dialog = window.call_records_dialog
    assert dialog is not None
    req = engine.take("call_records")
    huge_id = "I" * 100000
    huge_result = "<b>坏结果</b>" + "R" * 100000
    huge_summary = "<script>alert(1)</script>" + "S" * 100000
    engine.respond(
        req,
        value={
            "items": [
                {
                    "id": huge_id,
                    "started_at": "<i>T</i>" * 2000,
                    "ended_at": None,
                    "duration_ms": 12,
                    "summary": huge_summary,
                    "result": huge_result,
                    "read_only": 1,
                    "created_at": "2026-12-21T10:00:00",
                }
            ],
            "total": 1,
            "has_more": False,
            "read_only": True,
        },
    )
    _pump(qt_app)
    labels = dialog.cards[0].labels
    for key in ("duration", "result", "summary"):
        assert labels[key].textFormat() == Qt.TextFormat.PlainText
        assert len(labels[key].text()) < 1000
    assert "<b>坏结果</b>" in labels["result"].text()
    assert len(dialog.cards[0].record_id) <= 256
    for label in dialog.findChildren(QLabel):
        assert label.textFormat() == Qt.TextFormat.PlainText


def test_memory_disabled_with_active_build_still_can_cancel(window_factory, qt_app) -> None:
    window, engine = window_factory(show=True)
    settings = _open_settings(window, qt_app)
    engine.calls.clear()
    engine.event_received.emit(
        {
            "type": "memory.index_updated",
            "state": "disabled",
            "build_active": True,
            "enabled": False,
            "counts": {"items": 2, "chunks": 3},
            "reason": "长期回忆未启用",
            "progress": {"status": "building", "processed": 1, "total": 3, "phase": "snapshot", "error": ""},
        }
    )
    _pump(qt_app)
    assert settings.cancel_index_btn.isEnabled()
    assert not settings.build_index_btn.isEnabled()
    settings.cancel_index_btn.click()
    _pump(qt_app)
    cancel = engine.take("cancel_build_index")
    assert cancel["args"] == ()


def test_avatar_crop_dialog_releases_children_and_images_after_cancel(window_factory, qt_app, monkeypatch, tmp_path) -> None:
    import gc
    import weakref

    source = tmp_path / "avatar.png"
    Image.new("RGB", (40, 40), (190, 70, 90)).save(source)
    window, engine = window_factory(show=True)
    settings = _open_settings(window, qt_app)
    engine.calls.clear()
    monkeypatch.setattr(
        settings_module.QFileDialog,
        "getOpenFileName",
        staticmethod(lambda *args, **kwargs: (str(source), "图片")),
    )
    refs: list[weakref.ReferenceType] = []

    def fake_exec(self):
        refs.append(weakref.ref(self))
        self.canvas.release_image() if hasattr(self.canvas, "release_image") else None
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(AvatarCropDialog, "exec", fake_exec)
    for _ in range(4):
        settings.choose_avatar_btn.click()
        _wait_avatar_read(qt_app, settings)
    gc.collect()
    _pump(qt_app)
    gc.collect()
    assert len(refs) == 4
    assert all(ref() is None for ref in refs)
    assert settings.findChildren(AvatarCropDialog) == []
    assert not any(call["method"] == "set_avatar" for call in engine.calls)


def test_queued_ready_after_quit_does_not_apply_boot(window_factory, qt_app) -> None:
    window, engine = window_factory(make_boot([make_message("old", 1, content="原消息")]), show=True)
    old_boot = window.boot
    old_title = window.windowTitle()
    window.request_quit()
    _pump(qt_app)
    engine.ready.emit(make_boot([make_message("late-ready", 1, content="迟到启动")]))
    _pump(qt_app)
    assert window.boot is old_boot
    assert window.windowTitle() == old_title
    assert window.history.view_of("late-ready") is None


_NATIVE_ACTIVATION_CHILD = r"""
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
from agentluo_lite.runtime.single_instance import Win32Windows, install_identity
from tests.agentluochat.conftest import FakeBackend

tmp = Path(os.environ["LITE_PROBE_TMP"])
root = tmp / "install"
root.mkdir(parents=True, exist_ok=True)
shutil.copytree(ROOT / "resources", root / "resources", ignore=shutil.ignore_patterns("song_pack"))
paths = InstallPaths(root)
backend = FakeBackend()
core = Core(paths, transport=httpx.MockTransport(backend.handler))


class CoreEngine(dui.FakeEngine):
    def __init__(self, core):
        super().__init__()
        self.core = core
        self.foreground_commands = 0

    def invoke(self, op_id, method, args=(), kwargs=None, *, expected_profile_version=None):
        super().invoke(op_id, method, args, kwargs, expected_profile_version=expected_profile_version)
        if method == "set_window_state":
            state = str(args[0])
            asyncio.run(self.core.set_window_state(state))
            if state == "foreground":
                self.foreground_commands += 1
            self.respond(self.calls[-1], value={"ok": True})


engine = CoreEngine(core)
mw.StageWidget = dui.FakeStage
mw.AudioController = dui.FakeAudio
app = dui.QApplication([])
win = mw.MainWindow(engine, root, root / "resources", ui_state_path=tmp / "ui.ini", smoke_mode=True)
win.show()
app.processEvents()
engine.ready.emit(dui.make_boot([]))
for _ in range(4):
    app.processEvents()

# 入托盘：隐藏窗口并让真实 Core 的聊天服务进入静音托盘态
asyncio.run(core.set_window_state("tray"))
win.hide()
app.processEvents()
assert core.chat._tray is True
assert not win.isVisible()
identity = install_identity(root)
api = Win32Windows()
hwnd = int(win.winId())
assert hwnd and api._is_window(hwnd)
assert api.set_property(hwnd, identity.window_property, 0x1)
found = api.find_window_with_property(identity.window_property)
assert found == hwnd, (found, hwnd)
before_actions = list(win.audio.actions)
before_foreground = engine.foreground_commands

# 模拟重复启动实例的原生唤醒：只调用 Win32 ShowWindow(SW_RESTORE)+SetForegroundWindow
api.activate_window(found)
for _ in range(12):
    app.processEvents()
    time.sleep(0.02)

assert win.isVisible(), "native ShowWindow 后 Qt 窗口仍不可见"
assert engine.foreground_commands - before_foreground == 1, engine.foreground_commands
assert core.chat._tray is False, "重复实例原生唤醒后 Core 仍处于托盘静音态"
assert win.current_play_event is None
new_actions = win.audio.actions[len(before_actions):]
assert not any(action[0] in {"play_event", "play_local"} for action in new_actions), new_actions

# 窗口已可见后重复原生 ShowWindow 不应重复发送前台状态命令
api.activate_window(found)
for _ in range(4):
    app.processEvents()
    time.sleep(0.02)
assert engine.foreground_commands - before_foreground == 1, engine.foreground_commands

api.remove_property(hwnd, identity.window_property)
win._quitting = True
win.audio.shutdown()
win.hide()
app.processEvents()
print("NATIVE_ACTIVATION_OK", engine.foreground_commands, core.chat._tray)
"""


@pytest.mark.skipif(os.name != "nt", reason="需要真实 Windows HWND 与 Win32 ShowWindow")
def test_native_show_window_restores_hidden_tray_window_with_core_tray_reset(tmp_path: Path) -> None:
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[2]
    import PySide6

    plugins = Path(PySide6.__file__).resolve().parent / "plugins"
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "windows"
    env["QT_QPA_PLATFORM_PLUGIN_PATH"] = str(plugins / "platforms")
    env["QT_PLUGIN_PATH"] = str(plugins)
    env["PYTHONIOENCODING"] = "utf-8"
    env["LITE_ROOT"] = str(root)
    env["LITE_PROBE_TMP"] = str(tmp_path)
    result = subprocess.run(
        [sys.executable, "-u", "-c", _NATIVE_ACTIVATION_CHILD],
        cwd=str(root),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    assert "NATIVE_ACTIVATION_OK" in result.stdout


def test_reply_replay_button_and_priority(window_factory, tmp_path):
    from PySide6.QtWidgets import QPushButton

    path = tmp_path / "reply.wav"
    path.write_bytes(b"audio")
    message = make_message("reply", 1, role="assistant")
    window, _ = window_factory(make_boot([message]), show=True)

    def buttons():
        return [b for b in window.history.findChildren(QPushButton) if b.accessibleName() in ("回放语音", "停止回放") and not b.isHidden()]

    assert not buttons()
    window._on_event({"type": "message.updated", "message": {**message, "replay_path": str(path)}})
    buttons()[0].click()
    assert window.audio.actions[-1] == ("play_local", (str(path), "reply"))
    window._on_event({"type": "play", "play_id": "now", "kind": "say", "audio_path": str(path)})
    buttons()[0].click()
    assert window.audio.actions[-1][0] == "play_event"
    window._on_event({"type": "cache.cleared"})
    assert not buttons()


def test_v050_preference_presets_and_free_input(window_factory, qt_app):
    window, engine = window_factory(show=True)
    settings = _open_settings(window, qt_app)
    style = settings.pref_expression
    assert [style.itemText(i) for i in range(style.count()) if style.itemText(i)] == [
        "活泼可爱", "温柔可人", "文静恬淡"
    ]
    settings.pref_relationship.setCurrentText("星舰副舰长")
    style.setCurrentText("简洁明快")
    settings.pref_personality.setText("耐心，沉着")
    settings.pref_background.setPlainText("探索宇宙\n一起学习")
    settings._save_preferences()
    patch = engine.take("save_preferences")["args"][0]
    assert patch["relationship"] == "星舰副舰长"
    assert patch["expression"] == "简洁明快"
    assert patch["personality"] == "耐心，沉着"
    assert patch["background"] == "探索宇宙\n一起学习"


def test_voice_verification_requires_explicit_upload_permission(window_factory, qt_app, monkeypatch):
    window, engine = window_factory(show=True)
    settings = _open_settings(window, qt_app)
    alerts = []
    monkeypatch.setattr(QMessageBox, "information", lambda _, title, text: alerts.append(text))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    settings.tts_consent.setChecked(False)
    settings._verify_model("tts")
    assert "参考音频" in alerts[0] and not engine.pending("verify_model")
    settings.tts_consent.setChecked(True)
    settings._verify_model("tts")
    assert engine.take("verify_model")["args"] == ("tts",)


def test_toolbar_preserves_draft_and_controls_volume_and_settings(window_factory, qt_app):
    window, engine = window_factory(show=True)
    assert not window.send_btn.isEnabled()
    window.input.setPlainText("  ")
    assert not window.send_btn.isEnabled()
    window.input.setPlainText("这条消息还没发")
    assert window.send_btn.isEnabled()
    window.volume_btn.click()
    window.volume_slider.setSliderDown(True)
    window.volume_slider.setValue(42)
    assert window.audio.volume == 0.42
    assert not engine.pending("set_volume")
    window.volume_slider.setSliderDown(False)
    assert engine.take("set_volume")["args"] == (0.42,)
    window.volume_popup.hide()
    window.settings_btn.click()
    _pump(qt_app)
    assert window.settings_dialog.isVisible()
    assert qt_app.activePopupWidget() is None
    window.settings_dialog.tabs.setCurrentIndex(1)
    _pump(qt_app)
    assert window.settings_dialog.pref_relationship.isVisible()
    window.settings_dialog.close()
    window.send_btn.click()
    assert engine.take("send_text")["args"] == ("这条消息还没发",)
    assert not window.send_btn.isEnabled()


def test_moment_editor_keeps_multiline_draft_until_published(window_factory, qt_app):
    from PySide6.QtWidgets import QPushButton

    window, engine = window_factory(show=True)
    window.moments_btn.click()
    _pump(qt_app)
    moments = window.moments_dialog
    compose = next(b for b in moments.findChildren(QPushButton) if b.text() == "发布动态")
    compose.click()
    assert moments.editor.isVisible()
    moments.new_post.setPlainText("今天练了琴\n明天再继续")
    moments.editor.reject()
    compose.click()
    moments.publish_btn.click()
    post = engine.take("publish_post")
    assert post["args"] == ("今天练了琴\n明天再继续",)
    assert not moments.publish_btn.isEnabled()
    engine.respond(post, value={"id": "new-post"})
    _pump(qt_app)
    assert not moments.editor.isVisible()
    assert not moments.new_post.toPlainText()


def test_comment_drafts_follow_post_and_diary_is_read_only(window_factory, qt_app):
    from PySide6.QtTest import QTest

    window, engine = window_factory(show=True)
    window.moments_btn.click()
    _pump(qt_app)
    dialog = window.moments_dialog
    posts = [
        dict(id=key, content=key, source_type=kind, author_type="agent", status="published", allow_comment=True)
        for key, kind in [("晚霞", "citywalk"), ("练琴", "song_learned"), ("日记", "diary")]
    ]
    engine.respond(engine.take("moments_list", -1), value={"posts": posts})
    _pump(qt_app)

    def select(row):
        dialog.post_list.setCurrentRow(row)
        request = engine.take("moment_detail")
        assert request["args"] == (posts[row]["id"],)
        engine.respond(request, value=posts[row])
        _pump(qt_app)

    select(0)
    dialog.comment_input.setPlainText("好漂亮")
    select(1)
    assert not dialog.comment_input.toPlainText()
    dialog.comment_input.setPlainText("好听")
    select(2)
    assert not dialog.comment_btn.isEnabled()
    assert not dialog.comment_input.isEnabled()
    select(0)
    assert dialog.comment_input.toPlainText() == "好漂亮"
    dialog.comment_input.moveCursor(dialog.comment_input.textCursor().MoveOperation.End)
    QTest.keyClick(dialog.comment_input, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    dialog.comment_input.insertPlainText("在哪儿拍的？")
    assert not engine.pending("comment")
    QTest.keyClick(dialog.comment_input, Qt.Key.Key_Return)
    sent = engine.take("comment")
    assert sent["args"] == ("晚霞", "好漂亮\n在哪儿拍的？")
    select(1)
    engine.respond(sent, value={"id": "reply"})
    _pump(qt_app)
    assert dialog.comment_input.toPlainText() == "好听"


def test_settings_modes_help_and_separate_cache_tab(window_factory, qt_app):
    from PySide6.QtWidgets import QPushButton, QToolButton

    window, engine = window_factory(show=True)
    window.settings_btn.click()
    _pump(qt_app)
    dialog = window.settings_dialog
    engine.calls.clear()
    assert dialog.one_mode.isChecked() and dialog.one_key.isVisible()
    assert not dialog.tts_workspace.isVisible()
    dialog.one_workspace.setText("ws-draft")
    dialog.detail_mode.click()
    _pump(qt_app)
    assert not dialog.one_key.isVisible() and not dialog.one_workspace.isVisible()
    assert all(row["key"].isVisible() for row in dialog._model_rows.values())
    assert dialog.tts_workspace.isVisible() and dialog.tts_consent.isVisible()
    dialog.tts_workspace.setText("ws-manual")
    dialog.one_mode.click()
    _pump(qt_app)
    assert dialog.one_workspace.text() == "ws-draft"
    assert dialog.one_key.isVisible() and not dialog.tts_workspace.isVisible()
    assert dialog.auto_read.isVisible() and dialog.volume.isVisible()
    assert not engine.calls
    tabs = dialog.tabs
    assert [tabs.tabText(i) for i in (4, 5)] == ["程序运行", "使用说明"]
    tabs.setCurrentIndex(4)
    assert dialog.cache_label.isVisible()
    tabs.setCurrentIndex(5)
    assert not dialog.cache_label.isVisible()
    button = next(b for b in tabs.currentWidget().findChildren(QToolButton) if b.accessibleName() == "首次使用的说明")
    assert not button.icon().isNull()
    button.click()
    _pump(qt_app)
    popup = qt_app.activeModalWidget()
    assert isinstance(popup, QDialog) and not isinstance(popup, QMessageBox)
    assert "空白档案" in popup.findChild(QLabel).text()
    buttons = popup.findChildren(QPushButton)
    assert [b.text() for b in buttons] == ["确定"]
    buttons[0].click()
    _pump(qt_app)
    assert qt_app.activeModalWidget() is None

    for title, topics in (
        ("动态、日记与托盘", ("退出程序", "程序运行")),
        ("数据发送范围", ("聊天", "功能", "图片", "语音合成", "向量化", "重排", "计费")),
    ):
        button = next(b for b in tabs.currentWidget().findChildren(QToolButton)
                      if b.accessibleName() == title + "的说明")
        button.click()
        _pump(qt_app)
        popup = qt_app.activeModalWidget()
        text = popup.findChild(QLabel).text()
        popup.accept()
        _pump(qt_app)
        for topic in topics:
            assert topic in text


def test_replay_button_keeps_wrapped_reply_visible(qt_app):
    from agentluo_lite.desktop.widgets import HistoryList

    history = HistoryList()
    history.resize(500, 400)
    history.show()
    view = dict(id="reply", role="assistant", kind="text", content="说到吃什么，天依第一个想到的就是小笼包！")
    try:
        for path in ("", "speech.wav", ""):
            history.upsert(dict(view, replay_path=path))
            for _ in range(4):
                qt_app.processEvents()
            bubble = history._widgets["reply"]
            label = bubble._bubble.findChild(QLabel)
            assert bubble.play.isVisible() == bool(path)
            assert label.text() == view["content"]
            assert label.heightForWidth(label.width()) > label.fontMetrics().height()
            assert label.height() >= label.heightForWidth(label.width())
    finally:
        history.close()
        history.deleteLater()
