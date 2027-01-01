from __future__ import annotations

import asyncio
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from PySide6.QtCore import Qt

from agentluo_lite import __main__ as cli
from agentluo_lite.runtime.core import Core
from agentluo_lite.desktop import engine as engine_module
from agentluo_lite.desktop.engine import EngineThread
from agentluo_lite.infrastructure.platform.paths import InstallPaths
from agentluo_lite.runtime.single_instance import AcquireStatus
from tests.agentluochat.conftest import configure_one_key

BEIJING_TZ = timezone(timedelta(hours=8))


def _wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("等待条件超时")


def _start_run(engine: EngineThread) -> tuple[threading.Thread, list[BaseException]]:
    errors: list[BaseException] = []
    thread = threading.Thread(target=lambda: _run_captured(engine, errors), daemon=True)
    thread.start()
    return thread, errors


def _run_captured(engine: EngineThread, errors: list[BaseException]) -> None:
    try:
        engine.run()
    except BaseException as exc:  # noqa: BLE001
        errors.append(exc)


def _join(thread: threading.Thread, errors: list[BaseException], timeout: float = 5.0) -> None:
    thread.join(timeout=timeout)
    assert not thread.is_alive(), "EngineThread.run 未在期限内退出"
    assert errors == []


class FakeEvents:
    def __init__(self) -> None:
        self.callbacks: list[Any] = []

    def subscribe(self, callback) -> None:  # noqa: ANN001
        self.callbacks.append(callback)


class FakeCore:
    def __init__(
        self,
        paths,
        transport=None,
        *,
        start_gate: threading.Event | None = None,
        allow_shutdown: threading.Event | None = None,
        start_error: Exception | None = None,
    ) -> None:
        self.paths = paths
        self.transport = transport
        self.events = FakeEvents()
        self.start_gate = start_gate
        self.allow_shutdown = allow_shutdown
        self.start_error = start_error
        self.start_entered = threading.Event()
        self.start_cancelled = threading.Event()
        self.shutdown_started = threading.Event()
        self.shutdown_finished = threading.Event()
        self.shutdown_calls = 0
        self._lock = threading.Lock()

    async def start(self) -> None:
        self.start_entered.set()
        try:
            while self.start_gate is not None and not self.start_gate.is_set():
                await asyncio.sleep(0.002)
        except asyncio.CancelledError:
            self.start_cancelled.set()
            raise
        if self.start_error is not None:
            raise self.start_error

    async def bootstrap(self) -> dict[str, Any]:
        return {"ok": True}

    async def shutdown(self) -> None:
        with self._lock:
            self.shutdown_calls += 1
        self.shutdown_started.set()
        while self.allow_shutdown is not None and not self.allow_shutdown.is_set():
            await asyncio.sleep(0.002)
        self.shutdown_finished.set()


def test_request_shutdown_during_startup_starts_quiescence_and_cancels_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start_gate = threading.Event()
    allow_shutdown = threading.Event()
    created: list[FakeCore] = []

    def factory(paths, transport=None):  # noqa: ANN001
        core = FakeCore(paths, transport, start_gate=start_gate, allow_shutdown=allow_shutdown)
        created.append(core)
        return core

    monkeypatch.setattr(engine_module, "Core", factory)
    engine = EngineThread(tmp_path)
    thread, errors = _start_run(engine)
    try:
        _wait_until(lambda: bool(created))
        core = created[0]
        assert core.start_entered.wait(3)

        engine.request_shutdown()
        engine.request_shutdown()
        assert engine.shutdown_requested is True
        assert core.shutdown_started.wait(3)
        assert core.shutdown_calls == 1
        assert core.start_cancelled.wait(3)

        engine.request_shutdown()
        time.sleep(0.05)
        assert core.shutdown_calls == 1

        allow_shutdown.set()
        _join(thread, errors)
        assert core.shutdown_finished.is_set()
        assert core.shutdown_calls == 1
        assert engine.loop is None
    finally:
        start_gate.set()
        allow_shutdown.set()
        thread.join(timeout=5)


def test_request_shutdown_after_ready_runs_once_and_repeat_requests_are_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allow_shutdown = threading.Event()
    created: list[FakeCore] = []

    def factory(paths, transport=None):  # noqa: ANN001
        core = FakeCore(paths, transport, allow_shutdown=allow_shutdown)
        created.append(core)
        return core

    monkeypatch.setattr(engine_module, "Core", factory)
    engine = EngineThread(tmp_path)
    thread, errors = _start_run(engine)
    try:
        _wait_until(lambda: bool(created))
        core = created[0]
        _wait_until(lambda: engine.loop is not None and engine._startup_complete and engine.loop.is_running())

        engine.request_shutdown()
        engine.request_shutdown()
        assert core.shutdown_started.wait(3)
        assert core.shutdown_calls == 1
        engine.request_shutdown()
        time.sleep(0.05)
        assert core.shutdown_calls == 1

        allow_shutdown.set()
        _join(thread, errors)
        assert core.shutdown_finished.is_set()
        assert core.shutdown_calls == 1
        assert engine.loop is None
    finally:
        allow_shutdown.set()
        thread.join(timeout=5)


def test_request_shutdown_before_run_cleans_core_once_and_repeat_after_finish_is_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[FakeCore] = []

    def factory(paths, transport=None):  # noqa: ANN001
        core = FakeCore(paths, transport)
        created.append(core)
        return core

    monkeypatch.setattr(engine_module, "Core", factory)
    engine = EngineThread(tmp_path)
    engine.request_shutdown()
    engine.request_shutdown()
    assert engine.shutdown_requested is True

    thread, errors = _start_run(engine)
    _join(thread, errors)
    assert len(created) == 1
    assert created[0].shutdown_calls == 1
    assert created[0].shutdown_finished.is_set()
    assert engine.loop is None

    engine.request_shutdown()
    assert created[0].shutdown_calls == 1


def test_startup_failure_calls_shutdown_once_and_emits_failed_after_cleanup_without_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[FakeCore] = []

    def factory(paths, transport=None):  # noqa: ANN001
        core = FakeCore(paths, transport, start_error=RuntimeError("start failed"))
        created.append(core)
        return core

    monkeypatch.setattr(engine_module, "Core", factory)
    engine = EngineThread(tmp_path)
    ready_boots: list[dict[str, Any]] = []
    failures: list[str] = []
    engine.ready.connect(lambda boot: ready_boots.append(boot), Qt.ConnectionType.DirectConnection)
    engine.failed.connect(lambda message: failures.append(message), Qt.ConnectionType.DirectConnection)
    thread, errors = _start_run(engine)
    _join(thread, errors)
    core = created[0]
    assert core.shutdown_calls == 1
    assert core.shutdown_finished.is_set()
    assert ready_boots == []
    assert len(failures) == 1 and "start failed" in failures[0]
    assert engine.loop is None


def test_failure_before_core_with_pending_shutdown_finishes_without_hang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = threading.Event()
    release = threading.Event()

    class RaisingCore:
        def __init__(self, paths, transport=None) -> None:  # noqa: ANN001
            entered.set()
            release.wait(3)
            raise RuntimeError("core init failed")

    monkeypatch.setattr(engine_module, "Core", RaisingCore)
    engine = EngineThread(tmp_path)
    thread, errors = _start_run(engine)
    try:
        assert entered.wait(3)
        engine.request_shutdown()
        engine.request_shutdown()
        assert engine.shutdown_requested is True
        release.set()
        _join(thread, errors)
        assert engine.loop is None
        engine.request_shutdown()
    finally:
        release.set()
        thread.join(timeout=5)


def test_failure_during_start_after_pending_shutdown_still_calls_shutdown_once_and_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start_gate = threading.Event()
    created: list[FakeCore] = []

    def factory(paths, transport=None):  # noqa: ANN001
        core = FakeCore(paths, transport, start_gate=start_gate, start_error=RuntimeError("start failed"))
        created.append(core)
        return core

    monkeypatch.setattr(engine_module, "Core", factory)
    engine = EngineThread(tmp_path)
    thread, errors = _start_run(engine)
    try:
        _wait_until(lambda: bool(created))
        core = created[0]
        assert core.start_entered.wait(3)
        engine.request_shutdown()
        assert core.shutdown_started.wait(3)
        start_gate.set()
        _join(thread, errors)
        assert core.shutdown_calls == 1
        assert core.shutdown_finished.is_set()
        assert engine.loop is None
    finally:
        start_gate.set()
        thread.join(timeout=5)


def test_real_engine_pending_shutdown_before_run_finishes_cleanly(install_root: Path) -> None:
    engine = EngineThread(install_root)
    engine.request_shutdown()
    thread, errors = _start_run(engine)
    _join(thread, errors)
    assert engine.loop is None
    assert engine.core is not None
    assert engine.core.chat_db._closed is True
    assert engine.core.memory_db._closed is True
    engine.request_shutdown()


def _seed_two_day_diary(install_root: Path, clock_now: datetime) -> None:
    seed_core = Core(InstallPaths(install_root), clock=lambda: clock_now)
    try:
        asyncio.run(configure_one_key(seed_core))
        for index in range(50):
            for prefix, day in (("y", "2026-02-28T12:00:00+08:00"), ("t", "2026-03-01T12:00:00+08:00")):
                seed_core.chat_db.add_message(
                    id=f"{prefix}-{index}",
                    role="user" if index % 2 == 0 else "assistant",
                    kind="text",
                    content=f"{prefix}消息{index}",
                    model_content=f"{prefix}消息{index}",
                    status="displayed",
                    created_at=day,
                )
    finally:
        asyncio.run(seed_core.shutdown())


def test_real_engine_exit_during_diary_startup_cancels_before_second_model_request(
    install_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed_now = datetime(2026, 3, 1, 22, 30, 0, tzinfo=BEIJING_TZ)
    _seed_two_day_diary(install_root, fixed_now)

    class ClockedCore(Core):
        def __init__(self, paths, *, transport=None):  # noqa: ANN001
            super().__init__(paths, transport=transport, clock=lambda: fixed_now, dynamic_interval=999, diary_interval=999)

    first_entered = threading.Event()
    release = threading.Event()
    first_cancelled = threading.Event()
    request_count = {"value": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            request_count["value"] += 1
            if request_count["value"] == 1:
                first_entered.set()
                try:
                    while not release.is_set():
                        await asyncio.sleep(0.005)
                except asyncio.CancelledError:
                    first_cancelled.set()
                    raise
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": "心情：温柔\n正文：离线测试日记正文。"}}]},
            )
        return httpx.Response(404)

    monkeypatch.setattr(engine_module, "Core", ClockedCore)
    engine = EngineThread(install_root, transport=httpx.MockTransport(handler))
    ready_boots: list[dict[str, Any]] = []
    failures: list[str] = []
    engine.ready.connect(lambda boot: ready_boots.append(boot), Qt.ConnectionType.DirectConnection)
    engine.failed.connect(lambda message: failures.append(message), Qt.ConnectionType.DirectConnection)
    engine.start()
    try:
        assert first_entered.wait(5), "启动日记模型请求未开始"
        engine.request_shutdown()
        engine.request_shutdown()
        assert first_cancelled.wait(2), "退出请求未在启动期间取消/静默在途日记请求"
        release.set()
        assert engine.wait(5000), "引擎线程未在期限内完成本地结算退出"
        assert request_count["value"] == 1
        assert ready_boots == []
        assert failures == []
        core = engine.core
        assert core is not None
        assert core.chat_db._closed is True
        assert core.memory_db._closed is True
    finally:
        release.set()
        if engine.isRunning():
            engine.request_shutdown()
            engine.wait(5000)


def test_real_engine_bootstrap_failure_closes_databases_and_never_emits_ready(
    install_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[Core] = []

    class FailingBootstrapCore(Core):
        def __init__(self, paths, *, transport=None):  # noqa: ANN001
            super().__init__(paths, transport=transport)
            created.append(self)

        async def bootstrap(self) -> dict[str, Any]:
            raise RuntimeError("bootstrap failed")

    monkeypatch.setattr(engine_module, "Core", FailingBootstrapCore)
    engine = EngineThread(install_root, transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    ready_boots: list[dict[str, Any]] = []
    failures: list[str] = []
    engine.ready.connect(lambda boot: ready_boots.append(boot), Qt.ConnectionType.DirectConnection)
    engine.failed.connect(lambda message: failures.append(message), Qt.ConnectionType.DirectConnection)
    engine.start()
    try:
        assert engine.wait(5000), "启动失败后引擎线程未完成清理退出"
        assert len(created) == 1
        core = created[0]
        assert core.chat_db._closed is True
        assert core.memory_db._closed is True
        assert ready_boots == []
        assert len(failures) == 1 and "bootstrap failed" in failures[0]
    finally:
        if engine.isRunning():
            engine.request_shutdown()
            engine.wait(5000)


def test_real_engine_bootstrap_failure_with_pending_exit_closes_databases_without_ready(
    install_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = threading.Event()
    release = threading.Event()
    created: list[Core] = []

    class GatedFailBootstrapCore(Core):
        def __init__(self, paths, *, transport=None):  # noqa: ANN001
            super().__init__(paths, transport=transport)
            created.append(self)

        async def bootstrap(self) -> dict[str, Any]:
            entered.set()
            release.wait(5)
            raise RuntimeError("bootstrap failed after pending exit")

    monkeypatch.setattr(engine_module, "Core", GatedFailBootstrapCore)
    engine = EngineThread(install_root, transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    ready_boots: list[dict[str, Any]] = []
    engine.ready.connect(lambda boot: ready_boots.append(boot), Qt.ConnectionType.DirectConnection)
    engine.start()
    try:
        assert entered.wait(5), "bootstrap 未开始"
        engine.request_shutdown()
        engine.request_shutdown()
        release.set()
        assert engine.wait(5000), "挂起退出遇到 bootstrap 失败时引擎线程未完成清理退出"
        assert len(created) == 1
        core = created[0]
        assert core.chat_db._closed is True
        assert core.memory_db._closed is True
        assert ready_boots == []
    finally:
        release.set()
        if engine.isRunning():
            engine.request_shutdown()
            engine.wait(5000)


def test_engine_invoke_rejects_stale_profile_version_before_target_and_keeps_positional_callers(
    install_root: Path,
) -> None:
    engine = EngineThread(install_root)
    ready = threading.Event()
    outcomes: list[dict[str, Any]] = []
    engine.ready.connect(lambda boot: ready.set(), Qt.ConnectionType.DirectConnection)
    engine.result.connect(lambda payload: outcomes.append(payload), Qt.ConnectionType.DirectConnection)
    engine.start()
    try:
        assert ready.wait(5), "真实 Core 未就绪"
        core = engine.core
        assert core is not None
        version = core.profile.version

        engine.invoke("stale", "history_page", (), {"limit": 1}, expected_profile_version=version + "-stale")
        _wait_until(lambda: any(item.get("id") == "stale" for item in outcomes), timeout=5)
        stale = next(item for item in outcomes if item.get("id") == "stale")
        assert stale["ok"] is False
        assert stale["error_type"] == "ProfileChanged"
        assert stale["profile_version"] == version + "-stale"
        assert "档案已切换" in stale["error"]

        engine.invoke("match", "history_page", (), {"limit": 1}, expected_profile_version=version)
        _wait_until(lambda: any(item.get("id") == "match" for item in outcomes), timeout=5)
        matched = next(item for item in outcomes if item.get("id") == "match")
        assert matched["ok"] is True
        assert matched["profile_version"] == version

        engine.invoke("legacy", "history_page", (), {"limit": 1})
        _wait_until(lambda: any(item.get("id") == "legacy" for item in outcomes), timeout=5)
        legacy = next(item for item in outcomes if item.get("id") == "legacy")
        assert legacy["ok"] is True
        assert legacy["profile_version"] == version
    finally:
        if engine.isRunning():
            engine.request_shutdown()
            assert engine.wait(5000)


def test_engine_repeated_send_joins_pending_command_and_replays_receipt(install_root, monkeypatch):
    engine = EngineThread(install_root, transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    started = threading.Event()
    ready = threading.Event()
    release = threading.Event()
    outcomes = []
    original = engine_module.COMMANDS["send_text"]

    async def paused(core, text):
        started.set()
        assert await asyncio.to_thread(release.wait, 8)
        return await original(core, text)

    monkeypatch.setitem(engine_module.COMMANDS, "send_text", paused)
    engine.ready.connect(lambda boot: ready.set(), Qt.ConnectionType.DirectConnection)
    engine.result.connect(outcomes.append, Qt.ConnectionType.DirectConnection)
    engine.start()
    try:
        assert ready.wait(8)
        version = engine.core.profile.version

        def send(text):
            engine.invoke("repeat", "send_text", (text,), expected_profile_version=version)

        send("一次")
        assert started.wait(5)
        send("一次")
        send("冲突")
        _wait_until(lambda: len(outcomes) == 1)
        assert outcomes[0]["error_type"] == "Conflict"
        release.set()
        _wait_until(lambda: len(outcomes) == 3)
        send("一次")
        _wait_until(lambda: len(outcomes) == 4)
        assert outcomes[1] == outcomes[2] == outcomes[3]
        assert outcomes[1]["value"]["seq"] == 1
        assert all(item["profile_version"] == version and item["id"] == "repeat" for item in outcomes)
        for i in range(97):
            engine.invoke(f"query-{i}", "cache_size", expected_profile_version=version)
        _wait_until(lambda: len(outcomes) == 101)
        send("一次")
        _wait_until(lambda: len(outcomes) == 102)
        assert outcomes[-1]["error_type"] == "Expired"
        engine.invoke("history", "history_page", expected_profile_version=version)
        _wait_until(lambda: len(outcomes) == 103)
        assert [m["content"] for m in outcomes[-1]["value"]["messages"] if m["role"] == "user"] == ["一次"]
    finally:
        release.set()
        engine.request_shutdown()
        assert engine.wait(8000)


def test_engine_ui_sequence_survives_eviction_and_legacy_limit(install_root, monkeypatch):
    engine = EngineThread(install_root, transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    ready = threading.Event()
    release = threading.Event()
    outcomes = []
    calls = 0

    async def counted(core, state):
        nonlocal calls
        calls += 1
        number = calls
        if state == "picker_open":
            assert await asyncio.to_thread(release.wait, 10)
        return number

    monkeypatch.setitem(engine_module.COMMANDS, "input_state", counted)
    monkeypatch.setattr(engine_module, "_LEGACY_ID_LIMIT", 1)
    engine.ready.connect(lambda boot: ready.set(), Qt.ConnectionType.DirectConnection)
    engine.result.connect(outcomes.append, Qt.ConnectionType.DirectConnection)
    engine.start()
    try:
        assert ready.wait(8)
        version = engine.core.profile.version

        def send(op, state="typing"):
            engine.invoke(op, "input_state", (state,), expected_profile_version=version)

        send("legacy")
        send("another")
        send("legacy")
        _wait_until(lambda: len(outcomes) == 3)
        assert outcomes[0] == outcomes[2] and outcomes[0]["value"] == 1
        assert not outcomes[1]["ok"] and "ui-N" in outcomes[1]["error"]

        # 用户操作仍可持续投递。最早的选图迟迟未结束，其重投仍应加入原操作。
        outcomes.clear()
        last = 2049
        send("ui-1", "picker_open")
        for n in range(2, last + 1):
            send(f"ui-{n}")
        _wait_until(lambda: len(outcomes) == last - 1, timeout=8)
        assert all(item["ok"] for item in outcomes)
        oldest = outcomes[-96]
        expired = outcomes[-97]
        outcomes.clear()
        send("ui-1", "picker_open")
        send(oldest["id"])
        send(expired["id"])
        send("ui-2")
        send("legacy")
        _wait_until(lambda: len(outcomes) == 4)
        assert outcomes[0] == oldest
        assert [item["error_type"] for item in outcomes[-3:]] == ["Expired"] * 3
        outcomes.clear()
        release.set()
        _wait_until(lambda: len(outcomes) == 2)
        send("ui-1", "picker_open")
        _wait_until(lambda: len(outcomes) == 3)
        assert [item["value"] for item in outcomes] == [2, 2, 2]
        assert calls == last + 1
    finally:
        release.set()
        engine.request_shutdown()
        assert engine.wait(8000)


def test_engine_rejects_malformed_ui_ids_without_consuming_legacy_quota(install_root, monkeypatch):
    engine = EngineThread(install_root, transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    ready = threading.Event()
    outcomes: list[dict[str, Any]] = []
    calls = 0

    async def counted(core, state):
        nonlocal calls
        calls += 1
        return calls

    monkeypatch.setitem(engine_module.COMMANDS, "input_state", counted)
    monkeypatch.setattr(engine_module, "_LEGACY_ID_LIMIT", 1)
    engine.ready.connect(lambda boot: ready.set(), Qt.ConnectionType.DirectConnection)
    engine.result.connect(outcomes.append, Qt.ConnectionType.DirectConnection)
    engine.start()
    try:
        assert ready.wait(8)
        version = engine.core.profile.version

        def send(op, state="typing"):
            engine.invoke(op, "input_state", (state,), expected_profile_version=version)

        malformed = ("ui-01", "ui-0", "ui-", "ui-1.5", "ui-12345678901234567890")
        for op in malformed:
            send(op)
        _wait_until(lambda: len(outcomes) == len(malformed))
        assert all(item["ok"] is False and item["error_type"] == "InvalidId" for item in outcomes)
        assert all("ui-N" in item["error"] for item in outcomes)
        assert calls == 0

        outcomes.clear()
        send("ui-5")
        _wait_until(lambda: len(outcomes) == 1)
        assert outcomes[0]["ok"] is True and outcomes[0]["value"] == 1
        send("ui-06")
        _wait_until(lambda: len(outcomes) == 2)
        assert outcomes[1]["error_type"] == "InvalidId"
        send("ui-6")
        send("ui-5")
        send("ui-4")
        _wait_until(lambda: len(outcomes) == 5)
        assert outcomes[2]["ok"] is True and outcomes[2]["value"] == 2
        assert outcomes[3] == outcomes[0]
        assert outcomes[4]["error_type"] == "Expired"
        assert calls == 2

        outcomes.clear()
        send("legacy")
        _wait_until(lambda: len(outcomes) == 1)
        assert outcomes[0]["ok"] is True and outcomes[0]["value"] == 3
        send("legacy")
        send("another")
        _wait_until(lambda: len(outcomes) == 3)
        assert outcomes[1] == outcomes[0]
        assert outcomes[2]["error_type"] == "InvalidId" and "ui-N" in outcomes[2]["error"]
        assert calls == 3
    finally:
        engine.request_shutdown()
        assert engine.wait(8000)


def test_main_shutdown_never_terminates_and_waits_for_local_settlement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    calls: list[tuple[str, Any]] = []

    class FakeEngine:
        def __init__(self) -> None:
            self.running = True
            self.wait_results = [False, True]

        def isRunning(self) -> bool:  # noqa: N802
            calls.append(("isRunning", None))
            return self.running

        def request_shutdown(self) -> None:
            calls.append(("request_shutdown", None))

        def wait(self, timeout: int | None = None) -> bool:
            calls.append(("wait", timeout))
            return self.wait_results.pop(0)

        def terminate(self) -> None:
            calls.append(("terminate", None))

    engine = FakeEngine()
    cli._shutdown_engine(engine)
    assert calls == [
        ("isRunning", None),
        ("request_shutdown", None),
        ("wait", cli.ENGINE_SHUTDOWN_WAIT_MS),
        ("wait", None),
    ]
    assert ("terminate", None) not in calls
    assert "继续等待" in capsys.readouterr().err


def _fake_desktop_for_main(monkeypatch: pytest.MonkeyPatch, events: list[tuple[str, Any]], *, exec_error: Exception | None) -> None:
    class FakeSignal:
        def __init__(self) -> None:
            self.callback = None

        def connect(self, callback) -> None:  # noqa: ANN001
            self.callback = callback

    class FakeApp:
        def __init__(self) -> None:
            self.aboutToQuit = FakeSignal()

        def exec(self) -> int:
            events.append(("app.exec", None))
            callback = self.aboutToQuit.callback
            if exec_error is not None:
                raise exec_error
            if callback is not None:
                callback()
            return 0

    class FakeWindow:
        def __init__(self, engine, root, resources, *, ui_state_path=None, smoke_mode=False) -> None:  # noqa: ANN001
            self.engine = engine
            self.root = root

        def show(self) -> None:
            events.append(("window.show", None))

        def winId(self) -> int:  # noqa: N802
            return 0x2_0000_1111

    class FakeEngineThread:
        def __init__(self, root: Path) -> None:
            self.root = root
            self.running = True

        def start(self) -> None:
            events.append(("engine.start", None))

        def isRunning(self) -> bool:  # noqa: N802
            events.append(("engine.isRunning", None))
            return self.running

        def request_shutdown(self) -> None:
            events.append(("engine.request_shutdown", None))

        def wait(self, timeout: int | None = None) -> bool:
            events.append(("engine.wait", timeout))
            self.running = False
            return True

        def terminate(self) -> None:
            events.append(("engine.terminate", None))

    class FakeGuard:
        def __init__(self, root: Path) -> None:
            self.root = root
            self.error = ""
            self.handle = 123

        def acquire(self, *, allow_multiple: bool = False) -> AcquireStatus:
            events.append(("guard.acquire", allow_multiple))
            return AcquireStatus.ACQUIRED

        def attach_window(self, hwnd: int) -> None:
            events.append(("guard.attach_window", hwnd))

        def detach_window(self) -> None:
            events.append(("guard.detach_window", None))

        def close(self) -> None:
            events.append(("guard.close", None))

    def module(name: str, **attrs: Any) -> ModuleType:
        mod = ModuleType(name)
        for key, value in attrs.items():
            setattr(mod, key, value)
        return mod

    app = FakeApp()
    monkeypatch.setattr(cli, "SingleInstanceGuard", FakeGuard)
    monkeypatch.setattr(cli, "_create_application", lambda: app)
    monkeypatch.setattr(cli, "_resolve_resources", lambda root: root)
    monkeypatch.setitem(sys.modules, "agentluo_lite.desktop.logging_setup", module("agentluo_lite.desktop.logging_setup", setup_logging=lambda logs: None))
    monkeypatch.setitem(sys.modules, "agentluo_lite.desktop.live2d", module("agentluo_lite.desktop.live2d", prepare_live2d=lambda: True))
    monkeypatch.setitem(sys.modules, "agentluo_lite.desktop.engine", module("agentluo_lite.desktop.engine", EngineThread=FakeEngineThread))
    monkeypatch.setitem(sys.modules, "agentluo_lite.desktop.main_window", module("agentluo_lite.desktop.main_window", MainWindow=FakeWindow))


def test_main_releases_single_instance_after_engine_shutdown_and_on_exec_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, Any]] = []
    _fake_desktop_for_main(monkeypatch, events, exec_error=None)
    assert cli.main(["--root", str(tmp_path / "install")]) == 0
    names = [name for name, _value in events]
    assert names.count("guard.close") == 1
    assert names.index("guard.attach_window") < names.index("engine.start") < names.index("app.exec")
    assert names.index("app.exec") < names.index("engine.request_shutdown") < names.index("engine.wait")
    assert names.index("engine.wait") < names.index("guard.close")
    assert names.index("guard.detach_window") < names.index("engine.wait")
    assert "engine.terminate" not in names

    events.clear()
    _fake_desktop_for_main(monkeypatch, events, exec_error=RuntimeError("exec failed"))
    with pytest.raises(RuntimeError, match="exec failed"):
        cli.main(["--root", str(tmp_path / "install")])
    names = [name for name, _value in events]
    assert names.count("guard.close") == 1
    assert names.index("guard.detach_window") < names.index("engine.wait") < names.index("guard.close")
    assert "engine.terminate" not in names
