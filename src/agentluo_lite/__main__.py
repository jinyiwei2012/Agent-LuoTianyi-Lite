"""AgentluoChat-Lite 入口：独立 Windows 桌面程序（PySide6 Widgets + 原生 Live2D）。"""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import sys
from pathlib import Path

from agentluo_lite.infrastructure.platform.paths import InstallPaths, PathError, default_install_root
from agentluo_lite.runtime.single_instance import AcquireStatus, SingleInstanceError, SingleInstanceGuard

log = logging.getLogger(__name__)
WINDOW_TITLE = "洛天依 · AgentluoChat Lite"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="agentluo-lite", description="AgentluoChat Lite 本地桌面程序")
    parser.add_argument("--root", type=Path, default=None, help="安装根目录（默认可执行文件所在目录）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--smoke", action="store_true", help="内存/界面冒烟模式：启动后截图并退出")
    mode.add_argument("--check-runtime", type=Path, metavar="JSON", help="在临时目录离线验证运行依赖，写入新报告并退出")
    parser.add_argument("--smoke-out", type=Path, default=None, help="冒烟报告 JSON（截图保存在同名 .png）")
    parser.add_argument("--smoke-delay", type=float, default=2500.0, help="冒烟截图前等待毫秒")
    parser.add_argument("--allow-multiple", action="store_true", help="跳过单实例互斥（测试用）")
    return parser.parse_args(argv)


def _resolve_resources(root: Path) -> Path:
    resources = root / "resources"
    if not resources.is_dir():
        bundled = Path(getattr(sys, "_MEIPASS", root)) / "resources"
        if bundled.is_dir():
            resources = bundled
    return resources


def _create_application():  # noqa: ANN202
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv[:1])
    app.setApplicationName("AgentluoChat Lite")
    app.setOrganizationName("Agentluo")
    app.setQuitOnLastWindowClosed(False)
    return app


def _smoke_paths(args: argparse.Namespace, paths: InstallPaths) -> tuple[Path, Path]:
    report_path = args.smoke_out or (paths.data / "logs" / "smoke-report.json")
    if report_path.suffix.lower() == ".png":
        return report_path.with_suffix(".json"), report_path
    return report_path, report_path.with_suffix(".png")


def _write_smoke_report(report_path: Path, payload: dict) -> None:
    try:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def _smoke_payload(window, root: Path, native_ready: bool, shot_path: Path, shot_ok: bool) -> dict:  # noqa: ANN001
    ready = bool(window.ready)
    return {
        "ok": ready and shot_ok and native_ready and bool(window.stage.live.ready),
        "ready": ready,
        "screenshot": str(shot_path),
        "screenshot_ok": shot_ok,
        "native_live2d": bool(native_ready),
        "live2d_ready": bool(window.stage.live.ready),
        "live2d_error": window.stage.live.error,
        "expression_ids": window.stage.live.expression_ids(),
        "window_size": [window.width(), window.height()],
        "events_seen": window.events_count,
        "tray_available": window.tray is not None,
        "models_ready": {k: bool(v.get("ready")) for k, v in ((window.models.get("purposes") or {}).items())},
        "packaged_songs": bool((window.boot.get("singing") or {}).get("packaged", False)),
        "root": str(root),
        "smoke": True,
    }


def _background_samples(image, area, scale: float = 1.0) -> list[int]:
    """取舞台上沿三个点的亮度。整窗用逻辑坐标，帧缓冲直接使用物理像素。"""
    y = round((area.y() + area.height() * 0.1) * scale)
    samples = []
    for ratio in (0.1, 0.4, 0.7):
        x = round((area.x() + area.width() * ratio) * scale)
        if not image.valid(x, y):
            return []
        samples.append(image.pixelColor(x, y).value())
    return samples


def _background_visible(samples: list[int]) -> bool:
    return bool(samples) and min(samples) > 30


def _framebuffer_diagnostics(live) -> dict:
    result = {
        "framebuffer_size": None,
        "framebuffer_background_samples": [],
        "framebuffer_background_visible": None,
        "framebuffer_error": "",
    }
    if not live.ready:
        result["framebuffer_error"] = "live2d_not_ready"
        return result
    try:
        frame = live.grabFramebuffer()
        result["framebuffer_size"] = [frame.width(), frame.height()]
        samples = _background_samples(frame, frame.rect())
        if samples:
            result["framebuffer_background_samples"] = samples
            result["framebuffer_background_visible"] = _background_visible(samples)
        else:
            result["framebuffer_error"] = "framebuffer_empty"
    except Exception as exc:  # noqa: BLE001
        result["framebuffer_error"] = type(exc).__name__
        log.warning("读取 Live2D 帧缓冲失败：%s", result["framebuffer_error"])
    return result


def _capture_smoke_report(window, root: Path, native_ready: bool, shot_path: Path) -> dict:
    visible = window.isVisible()
    handle = window.windowHandle()
    exposed = handle is not None and handle.isExposed()
    failures = []
    if not visible:
        failures.append("window_hidden")
    if not exposed:
        failures.append("window_not_exposed")
    shot_ok = False
    samples = []
    try:
        # 只用实际整窗截图验收。QWidget.grab() 重绘父控件可能掩盖舞台黑底。
        shot = window.screen().grabWindow(int(window.winId()))
        if shot.isNull():
            failures.append("screenshot_empty")
        else:
            shot_ok = shot.save(str(shot_path))
            if not shot_ok:
                failures.append("screenshot_save_failed")
            samples = _background_samples(shot.toImage(), window.stage.geometry(), shot.devicePixelRatio())
            if not samples:
                failures.append("stage_out_of_bounds")
    except Exception:  # noqa: BLE001
        log.exception("读取窗口画面失败")
        failures.append("screenshot_capture_failed")

    payload = _smoke_payload(window, root, native_ready, shot_path, shot_ok)
    background_visible = shot_ok and _background_visible(samples)
    if visible and exposed and shot_ok and samples and not background_visible:
        failures.append("background_dark")
    for key in ("ready", "native_live2d", "live2d_ready"):
        if not payload[key]:
            failures.append(key + "_failed")
    payload.update(
        window_visible=visible,
        window_exposed=exposed,
        window_background_samples=samples,
        background_visible=background_visible,
        smoke_failures=failures,
        ok=payload["ok"] and visible and exposed and background_visible,
    )
    # grabFramebuffer 可能触发重绘，必须在整窗截图和判定完成后单独读取。
    payload.update(_framebuffer_diagnostics(window.stage.live))
    return payload


def _install_smoke_hooks(app, window, engine, args: argparse.Namespace, paths: InstallPaths, root: Path, native_ready: bool) -> None:  # noqa: ANN001
    from PySide6.QtCore import QTimer

    report_path, shot_path = _smoke_paths(args, paths)
    finished = {"done": False}

    def capture() -> None:
        if finished["done"]:
            return
        finished["done"] = True
        payload = _capture_smoke_report(window, root, native_ready, shot_path)
        _write_smoke_report(report_path, payload)
        window.request_quit()

    def on_failed(message: str) -> None:
        if finished["done"]:
            return
        finished["done"] = True
        _write_smoke_report(report_path, {"ok": False, "error": message, "smoke": True})
        window.request_quit()

    engine.ready.connect(lambda _boot: QTimer.singleShot(int(max(300.0, args.smoke_delay)), capture))
    engine.failed.connect(on_failed)
    QTimer.singleShot(int(max(8000.0, args.smoke_delay + 9000.0)), lambda: (on_failed("冒烟超时"), app.quit()))


ENGINE_SHUTDOWN_WAIT_MS = 6000


def _shutdown_engine(engine) -> None:  # noqa: ANN001
    """请求后台引擎有序退出并等待其完成本地写入结算。

    Core.shutdown() 持有不可取消的本地写入所有权，QThread.terminate() 会粗暴中断结算，
    因此超过首次等待窗口后仅提示并继续等待引擎线程自然结束，不再调用 terminate()。
    """
    if not engine.isRunning():
        return
    engine.request_shutdown()
    if engine.wait(ENGINE_SHUTDOWN_WAIT_MS):
        return
    print("后台服务仍在完成本地写入结算，继续等待其正常退出…", file=sys.stderr)
    engine.wait()


def _show_directory_error(root: Path, error: PathError) -> None:
    # 此时日志和 Qt 均未初始化，Windows 无控制台发行包也必须能显示错误。
    message = (
        f"无法创建或写入数据目录：\n{root / 'data'}\n\n"
        "请将整个程序文件夹复制到桌面等可写位置，再从新位置启动。"
        "如果已有 data 文件夹，请一并保留，以免丢失聊天记录。\n\n"
        f"系统提示：{error.__cause__ or error}"
    )
    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(None, message, "AgentluoChat Lite 无法启动", 0x00000030)
    elif sys.stderr is not None:
        print(message, file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.check_runtime is not None:
        from agentluo_lite.desktop.runtime_check import check_runtime

        return check_runtime(args.check_runtime)
    root = (args.root or default_install_root()).expanduser().resolve()
    guard = SingleInstanceGuard(root)
    engine = None
    try:
        status = guard.acquire(allow_multiple=bool(args.allow_multiple or args.smoke))
        if status is AcquireStatus.ERROR:
            print(f"无法初始化单实例保护，程序未启动：{guard.error}", file=sys.stderr)
            return 1
        if status is AcquireStatus.DUPLICATE:
            if guard.error:
                print(guard.error, file=sys.stderr)
            return 0
        try:
            paths = InstallPaths(root).ensure()
        except PathError as exc:
            _show_directory_error(root, exc)
            return 1
        from agentluo_lite.desktop.logging_setup import setup_logging

        setup_logging(paths.logs)
        # 原生 Live2D 初始化必须在创建 QApplication 之前
        from agentluo_lite.desktop.live2d import prepare_live2d

        native_ready = prepare_live2d()
        from agentluo_lite.desktop.engine import EngineThread
        from agentluo_lite.desktop.main_window import MainWindow

        app = _create_application()
        resources = _resolve_resources(root)
        engine = EngineThread(root)
        window = MainWindow(engine, root, resources, ui_state_path=paths.data / "ui_state.ini", smoke_mode=bool(args.smoke))
        window.show()
        app.aboutToQuit.connect(guard.detach_window)
        try:
            try:
                guard.attach_window(int(window.winId()))
            except SingleInstanceError as exc:
                print(f"无法登记单实例窗口标识，程序未启动：{exc}", file=sys.stderr)
                return 1
            engine.start()
            if args.smoke:
                _install_smoke_hooks(app, window, engine, args, paths, root, native_ready)
            code = app.exec()
        finally:
            guard.detach_window()
        return int(code)
    finally:
        try:
            if engine is not None:
                _shutdown_engine(engine)
        finally:
            guard.close()


if __name__ == "__main__":
    raise SystemExit(main())
