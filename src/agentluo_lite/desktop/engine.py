"""后台事件循环线程：在独立线程里装配/驱动 Core，界面只通过排队信号通信。"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import re
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any

from PySide6.QtCore import QThread, Signal

from agentluo_lite.infrastructure.platform.paths import InstallPaths
from agentluo_lite.runtime.commands import COMMANDS, Command
from agentluo_lite.runtime.core import Core

log = logging.getLogger(__name__)
_UI_ID = re.compile(r"ui-([1-9][0-9]{0,18})")
_LEGACY_ID_LIMIT = 1024


class EngineThread(QThread):
    event_received = Signal(dict)
    ready = Signal(dict)
    failed = Signal(str)
    result = Signal(dict)

    def __init__(self, root: Path, *, transport=None, parent: Any = None) -> None:
        super().__init__(parent)
        self.root = Path(root)
        self._transport = transport
        self.loop: asyncio.AbstractEventLoop | None = None
        self.core: Core | None = None
        self._state_lock = threading.Lock()
        self._shutdown_requested = False
        self._startup_complete = False
        self._finished = False
        self._shutdown_event: asyncio.Event | None = None
        self._startup_task: asyncio.Task[dict[str, Any]] | None = None
        self._core_shutdown_task: asyncio.Task[None] | None = None
        self._startup_cancel_sent = False
        # 以下状态只在后台事件循环内读写。成功和失败都重放，淘汰后拒绝重复执行。
        self._operation_profile: str | None = None
        self._pending: dict[str, tuple[bytes, asyncio.Future]] = {}
        self._completed: OrderedDict[str, tuple[bytes, dict]] = OrderedDict()
        self._last_ui_sequence = 0
        self._legacy_ids: set[bytes] = set()

    @property
    def shutdown_requested(self) -> bool:
        with self._state_lock:
            return self._shutdown_requested

    # ------------------------------------------------------------------ 线程入口
    def run(self) -> None:  # noqa: D401
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.loop = loop
        try:
            shutdown_event = asyncio.Event()
            with self._state_lock:
                self._shutdown_event = shutdown_event
                if self._shutdown_requested:
                    shutdown_event.set()
            core = Core(InstallPaths(self.root), transport=self._transport)
            self.core = core
            core.events.subscribe(self._on_event)
            loop.run_until_complete(self._run_engine(core))
        except Exception as exc:  # noqa: BLE001
            log.exception("后台线程启动失败")
            self.failed.emit(f"{type(exc).__name__}: {exc}")
        finally:
            with self._state_lock:
                self._startup_complete = False
                self._finished = True
                self._shutdown_event = None
                self._startup_task = None
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:  # noqa: BLE001
                pass
            self._core_shutdown_task = None
            self._startup_cancel_sent = False
            try:
                loop.close()
            except Exception:  # noqa: BLE001
                pass
            self.loop = None

    async def _run_engine(self, core: Core) -> None:
        shutdown_event = self._shutdown_event
        if shutdown_event is None:  # pragma: no cover - run() 在任何调用前创建
            raise RuntimeError("引擎退出信号未初始化")
        startup_task = asyncio.create_task(self._start_core(core), name="engine-startup")
        self._startup_task = startup_task
        failure: BaseException | None = None
        try:
            if not (self.shutdown_requested or shutdown_event.is_set()):
                shutdown_waiter = asyncio.create_task(shutdown_event.wait(), name="engine-shutdown-wait")
                try:
                    await asyncio.wait({startup_task, shutdown_waiter}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    if not shutdown_waiter.done():
                        shutdown_waiter.cancel()
                    await asyncio.gather(shutdown_waiter, return_exceptions=True)
                if not (self.shutdown_requested or shutdown_event.is_set()):
                    if not startup_task.cancelled():
                        exc = startup_task.exception()
                        if exc is not None:
                            failure = exc
                        else:
                            boot = startup_task.result()
                            with self._state_lock:
                                should_ready = not self._shutdown_requested
                                if should_ready:
                                    self._startup_complete = True
                            if should_ready:
                                self.ready.emit(boot)
                                await shutdown_event.wait()
        except Exception as exc:  # noqa: BLE001
            failure = exc
        finally:
            await self._finish_engine(core, startup_task)
        if failure is not None and not isinstance(failure, asyncio.CancelledError):
            log.error("后台线程启动失败", exc_info=(type(failure), failure, failure.__traceback__))
            self.failed.emit(f"{type(failure).__name__}: {failure}")

    def _ensure_shutdown_task(self, core: Core) -> asyncio.Task[None]:
        if self._core_shutdown_task is None:
            self._core_shutdown_task = asyncio.create_task(self._core_shutdown(core), name="engine-core-shutdown")
        return self._core_shutdown_task

    def _cancel_startup_once(self, startup_task: asyncio.Task[dict[str, Any]]) -> None:
        if self._startup_cancel_sent or startup_task.done() or startup_task.cancelled():
            return
        self._startup_cancel_sent = True
        startup_task.cancel()

    def _on_shutdown_request(self) -> None:
        """在事件循环线程内尽快启动 Core 退出静默并取消启动任务，只执行一次。"""
        event = self._shutdown_event
        if event is not None:
            event.set()
        core = self.core
        startup_task = self._startup_task
        if startup_task is not None and core is not None:
            self._ensure_shutdown_task(core)
        if startup_task is not None:
            self._cancel_startup_once(startup_task)

    async def _finish_engine(self, core: Core, startup_task: asyncio.Task[dict[str, Any]]) -> None:
        """单次持有 Core.shutdown 与 startup 取消/排空；启动失败、挂起退出和正常运行都走这里。"""
        shutdown_task = self._ensure_shutdown_task(core)
        self._cancel_startup_once(startup_task)
        startup_result, shutdown_result = await asyncio.gather(startup_task, shutdown_task, return_exceptions=True)
        if isinstance(startup_result, BaseException) and not isinstance(startup_result, asyncio.CancelledError):
            log.warning("启动任务在退出时异常结束：%s", type(startup_result).__name__)
        if isinstance(shutdown_result, BaseException) and not isinstance(shutdown_result, asyncio.CancelledError):
            log.error("核心退出时异常：%s", type(shutdown_result).__name__)

    async def _core_shutdown(self, core: Core) -> None:
        try:
            await core.shutdown()
        except Exception:  # noqa: BLE001
            log.exception("核心退出时异常")

    async def _start_core(self, core: Core) -> dict[str, Any]:
        await core.start()
        return await core.bootstrap()

    async def _on_event(self, event: dict[str, Any]) -> None:
        try:
            self.event_received.emit(event)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ 命令投递
    def invoke(
        self,
        op_id: str,
        method: Command,
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] | None = None,
        *,
        expected_profile_version: str | None = None,
    ) -> None:
        loop = self.loop
        core = self.core
        request = {"id": op_id, "profile_version": expected_profile_version}
        if loop is None or core is None or not loop.is_running():
            self.result.emit({**request, "ok": False, "error": "后台服务尚未就绪", "error_type": "NotReady"})
            return
        kwargs = kwargs or {}

        async def call() -> None:
            version = core.profile.version
            if expected_profile_version is not None and expected_profile_version != version:
                self.result.emit({**request, "ok": False, "error": "档案已切换，操作已取消", "error_type": "ProfileChanged"})
                return
            request["profile_version"] = version
            if version != self._operation_profile:
                self._operation_profile = version
                self._pending.clear()
                self._completed.clear()
                self._last_ui_sequence = 0
                self._legacy_ids.clear()
            if not isinstance(op_id, str) or not op_id:
                self.result.emit({**request, "ok": False, "error": "操作编号无效或已过期", "error_type": "Expired"})
                return
            # 仅保留摘要，避免把密钥和请求正文留在去重记录中。
            digest = hashlib.sha256(json.dumps([method, args, kwargs], sort_keys=True, default=repr).encode()).digest()
            entry = self._pending.get(op_id) or self._completed.get(op_id)
            if entry:
                previous, result = entry
                if digest != previous:
                    self.result.emit({**request, "ok": False, "error": "同一操作编号的参数不一致", "error_type": "Conflict"})
                else:
                    self.result.emit(await asyncio.shield(result) if isinstance(result, asyncio.Future) else result)
                return
            # 主窗口顺序投递 ui-N，但耗时命令可以乱序完成。先查在途和回执，再判断过期。
            match = _UI_ID.fullmatch(op_id)
            if match:
                sequence = int(match[1])
                expired = sequence <= self._last_ui_sequence
                if not expired:
                    self._last_ui_sequence = sequence
            elif op_id.startswith("ui-"):
                # 畸形 ui- 编号不是规范序号，也不能占用旧式编号兼容配额。
                self.result.emit({
                    **request, "ok": False, "error": "操作编号格式无效，请使用递增的 ui-N 编号",
                    "error_type": "InvalidId",
                })
                return
            else:
                # 兼容旧调用方的任意字符串。达到上限后不能丢弃旧编号，否则可能重复执行。
                key = hashlib.sha256(op_id.encode()).digest()
                expired = key in self._legacy_ids
                if not expired and len(self._legacy_ids) >= _LEGACY_ID_LIMIT:
                    self.result.emit({
                        **request, "ok": False, "error": "旧式操作编号已用完，请使用递增的 ui-N 编号",
                        "error_type": "InvalidId",
                    })
                    return
                self._legacy_ids.add(key)
            if expired:
                self.result.emit({**request, "ok": False, "error": "操作编号无效或已过期", "error_type": "Expired"})
                return
            future = loop.create_future()
            self._pending[op_id] = digest, future
            try:
                target = COMMANDS[method]
                value = target(core, *args, **kwargs)
                if inspect.isawaitable(value):
                    value = await value
                response = {**request, "ok": True, "value": value}
            except asyncio.CancelledError:
                response = {**request, "ok": False, "error": "操作已取消", "error_type": "Cancelled"}
            except Exception as exc:  # noqa: BLE001
                message = str(exc).strip() or type(exc).__name__
                log.info("命令 %s 失败：%s", method, message)
                response = {**request, "ok": False, "error": message, "error_type": type(exc).__name__}
            future.set_result(response)
            if self._operation_profile == version:
                self._pending.pop(op_id, None)
                self._completed[op_id] = digest, response
                if len(self._completed) > 96:
                    self._completed.popitem(last=False)
            self.result.emit(response)

        operation = call()
        try:
            asyncio.run_coroutine_threadsafe(operation, loop)
        except RuntimeError as exc:
            operation.close()
            self.result.emit({**request, "ok": False, "error": f"后台循环不可用：{exc}", "error_type": type(exc).__name__})

    def request_shutdown(self) -> None:
        """请求核心有序退出；启动期间也立即唤醒退出处理并取消/排空启动，重复请求幂等。"""
        with self._state_lock:
            if self._shutdown_requested:
                return
            self._shutdown_requested = True
            if self._finished:
                return
            loop = self.loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._on_shutdown_request)
        except RuntimeError:
            pass
