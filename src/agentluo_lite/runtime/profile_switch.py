from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from agentluo_lite.infrastructure.lifecycle import (
    CoreError,
    settle_future_ignoring_cancel,
)
from agentluo_lite.infrastructure.platform.paths import PathError, ProfilePaths
from agentluo_lite.infrastructure.timeutil import beijing_date_str
from agentluo_lite.runtime.profile_services import ProfileServices

if TYPE_CHECKING:
    from .core import Core

log = logging.getLogger(__name__)


def _seal_gate(runtime: Core, reason: str) -> None:
    message = (
        f"{reason}；当前进程已锁定写入，请重启程序或手动恢复档案标记：{runtime.paths.current_file}"
    )
    runtime._lifecycle.seal(message)
    log.error("核心进入密封状态：%s", message)

async def _discard_candidate(runtime: Core, candidate: ProfileServices | None) -> None:
    if candidate is None:
        return
    try:
        await settle_future_ignoring_cancel(
            asyncio.ensure_future(candidate.chat.shutdown())
        )
    except BaseException:  # noqa: BLE001
        pass
    try:
        await runtime._close_services(candidate)
    except asyncio.CancelledError:
        pass
    except Exception as exc:  # noqa: BLE001
        log.warning("清理候选档案服务失败：%s", type(exc).__name__)

async def _recover_old_profile(
    runtime: Core, old_profile: ProfilePaths, old_services: ProfileServices | None
) -> None:
    if old_services is not None:
        try:
            await runtime._close_services(old_services)
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            pass
    try:
        fresh = runtime._build_services(old_profile)
    except BaseException as exc:
        _seal_gate(runtime, f"回滚旧档案服务装配失败（{type(exc).__name__}）")
        raise CoreError(runtime._lifecycle.sealed_message) from exc
    runtime._install_services(fresh)
    runtime._last_date = beijing_date_str()
    try:
        await runtime._apply_chat_window_state(fresh.chat, runtime._window_state)
        await fresh.chat.start()
    except BaseException as exc:
        _seal_gate(runtime, f"回滚旧档案聊天启动失败（{type(exc).__name__}）")
        raise CoreError(runtime._lifecycle.sealed_message) from exc

async def _post_commit_finish(
    runtime: Core, old_services: ProfileServices | None, new_services: ProfileServices, new_version: str
) -> None:
    if old_services is not None and old_services is not new_services:
        try:
            await runtime._close_services(old_services)
        except asyncio.CancelledError:
            pass
        except BaseException as exc:  # noqa: BLE001
            log.warning("关闭旧档案资源失败：%s", type(exc).__name__)
    try:
        await runtime._apply_chat_window_state(new_services.chat, runtime._window_state)
        await new_services.chat.start()
    except BaseException as exc:  # noqa: BLE001
        log.warning("启动新档案聊天失败：%s", type(exc).__name__)
    for event_type, payload in (
        ("profile.changed", {"version": new_version}),
        ("moments.updated", {"reason": "profile_changed"}),
    ):
        try:
            await runtime.events.emit(event_type, **payload)
        except BaseException as exc:  # noqa: BLE001
            log.warning("档案切换通知失败（%s）：%s", event_type, type(exc).__name__)

async def switch_profile(runtime: Core, new_version: str) -> None:
    if runtime._lifecycle.sealed:
        raise CoreError(runtime._lifecycle.sealed_message)
    old_services = runtime._services
    old_profile = runtime.profile
    old_version = old_profile.version
    old_chat = old_services.chat if old_services is not None else runtime.chat
    # 1) 先独立装配候选；失败时旧图原样保留
    try:
        candidate = runtime._build_services(runtime.paths.profile(new_version))
    except BaseException:
        raise
    old_stopped = False
    try:
        # 2) 排空旧工作，不关闭旧资源以便标记失败时恢复
        await runtime._cancel_live_index()
        old_stopped = True
        await runtime._await_task_settled(old_chat.shutdown())
        await runtime._await_task_settled(old_chat.settle_background_writes())
        if old_services is not None:
            await runtime._await_task_settled(old_services.memory.settle_workers())
    except BaseException:
        await _discard_candidate(runtime, candidate)
        if old_stopped:
            await _recover_old_profile(runtime, old_profile, old_services)
        raise
    # 3) 短非等待提交：标记 + 安装候选图
    try:
        runtime.paths.switch_current(new_version)
    except BaseException as switch_exc:
        try:
            marker = runtime.paths.active_version()
        except PathError:
            marker = None
        if marker != old_version:
            try:
                runtime.paths.switch_current(old_version)
            except BaseException as restore_exc:
                await _discard_candidate(runtime, candidate)
                _seal_gate(runtime,
                    f"档案标记已切到新版本但恢复旧标记失败（{type(restore_exc).__name__}）"
                )
                raise CoreError(runtime._lifecycle.sealed_message) from switch_exc
        await _discard_candidate(runtime, candidate)
        if old_stopped:
            await _recover_old_profile(runtime, old_profile, old_services)
        raise
    runtime._install_services(candidate)
    runtime._invalidate_previews()
    runtime._last_date = beijing_date_str()
    # 4) 提交后清理与通知独立结算，取消/异常都不回滚已提交身份
    post_task = asyncio.create_task(
        _post_commit_finish(runtime, old_services, candidate, new_version),
        name="core-profile-post-commit",
    )
    runtime._post_commit_tasks.add(post_task)
    post_task.add_done_callback(runtime._post_commit_tasks.discard)
    try:
        await asyncio.shield(post_task)
    except BaseException:  # noqa: BLE001
        pass
