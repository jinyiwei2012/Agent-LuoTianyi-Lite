from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agentluo_lite import __main__ as cli  # noqa: E402
from agentluo_lite.runtime.single_instance import (  # noqa: E402
    ERROR_ALREADY_EXISTS,
    AcquireStatus,
    SingleInstanceError,
    SingleInstanceGuard,
    Win32Kernel,
    Win32Windows,
    canonical_install_root,
    install_identity,
)

WINDOWS_ONLY = pytest.mark.skipif(os.name != "nt", reason="需要真实 Windows 内核/窗口 API")


class FakeKernel:
    """记录名称与句柄的互斥量替身；句柄刻意大于 2**32 以暴露 x64 截断。"""

    def __init__(
        self,
        *,
        create_exc: Exception | None = None,
        create_result: tuple[int | None, int] | None = None,
        order: list[tuple[str, int]] | None = None,
    ) -> None:
        self.create_exc = create_exc
        self.create_result = create_result
        self.names: list[str] = []
        self.open_handles: set[int] = set()
        self.by_name: dict[str, set[int]] = {}
        self.close_calls: list[int] = []
        self.order = order if order is not None else []
        self._next = 0x1_0000_0040

    def create_mutex(self, name: str) -> tuple[int | None, int]:
        self.names.append(name)
        if self.create_exc is not None:
            raise self.create_exc
        if self.create_result is not None:
            return self.create_result
        handle = self._next
        self._next += 0x1_0000_0000
        self.open_handles.add(handle)
        bucket = self.by_name.setdefault(name, set())
        if bucket:
            bucket.add(handle)
            return handle, ERROR_ALREADY_EXISTS
        bucket.add(handle)
        return handle, 0

    def close_handle(self, handle: int) -> bool:
        value = int(handle)
        self.close_calls.append(value)
        self.order.append(("close", value))
        self.open_handles.discard(value)
        for bucket in self.by_name.values():
            bucket.discard(value)
        return True


class FakeWindows:
    """只为精确命名属性路由的窗口替身，不提供任何按标题匹配的方法。"""

    def __init__(self, *, order: list[tuple[str, int]] | None = None) -> None:
        self.properties: dict[int, dict[str, int]] = {}
        self.removed: list[tuple[int, str]] = []
        self.activated: list[int] = []
        self.order = order if order is not None else []
        self.titles: dict[int, str] = {}
        self.fail_set = False
        self.fail_activate = False
        self.raise_on_set: Exception | None = None
        self.raise_on_find: Exception | None = None

    def register(self, hwnd: int, prop: str, value: int = 1, *, title: str = "") -> None:
        self.properties.setdefault(int(hwnd), {})[prop] = int(value)
        if title:
            self.titles[int(hwnd)] = title

    def set_property(self, hwnd: int, name: str, value: int) -> bool:
        if self.raise_on_set is not None:
            raise self.raise_on_set
        if self.fail_set:
            return False
        self.properties.setdefault(int(hwnd), {})[name] = int(value)
        return True

    def get_property(self, hwnd: int, name: str) -> int | None:
        return self.properties.get(int(hwnd), {}).get(name)

    def remove_property(self, hwnd: int, name: str) -> int | None:
        self.removed.append((int(hwnd), name))
        self.order.append(("remove", int(hwnd)))
        return self.properties.get(int(hwnd), {}).pop(name, None)

    def find_window_with_property(self, name: str) -> int | None:
        if self.raise_on_find is not None:
            raise self.raise_on_find
        for hwnd, props in self.properties.items():
            if name in props:
                return hwnd
        return None

    def activate_window(self, hwnd: int) -> bool:
        if self.fail_activate:
            return False
        self.activated.append(int(hwnd))
        return True


def _mkdir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _make_junction(link: Path, target: Path) -> bool:
    if os.name != "nt":
        return False
    try:
        import _winapi

        create = getattr(_winapi, "CreateJunction", None)
        if create is not None:
            create(str(target), str(link))
            return True
    except (OSError, AttributeError):
        pass
    try:
        link.symlink_to(target, target_is_directory=True)
        return True
    except OSError:
        return False


def test_canonical_root_normalizes_case_separators_and_relative_parts(tmp_path: Path) -> None:
    root = _mkdir(tmp_path / "Install Root")
    variant = str(root).upper() + os.sep + "." + os.sep
    canonical = canonical_install_root(root)
    assert canonical == canonical_install_root(variant)
    assert canonical == canonical_install_root(str(root / "sub" / ".."))

    identity = install_identity(root)
    assert identity == install_identity(variant)
    assert identity.canonical_path == canonical
    assert identity.mutex_name == "Local\\AgentluoChat-Lite-" + identity.digest
    assert identity.window_property == "AgentluoChatLite.InstallRoot." + identity.digest
    assert len(identity.digest) == 64
    assert identity.window_property != identity.mutex_name

    other = install_identity(_mkdir(tmp_path / "Other Root"))
    assert other.digest != identity.digest
    assert other.mutex_name != identity.mutex_name
    assert other.window_property != identity.window_property


@WINDOWS_ONLY
def test_canonical_root_resolves_symlink_or_junction_identity(tmp_path: Path) -> None:
    target = _mkdir(tmp_path / "target")
    link = tmp_path / "link"
    assert _make_junction(link, target)
    try:
        assert canonical_install_root(link) == canonical_install_root(target)
        assert install_identity(link) == install_identity(target)
    finally:
        try:
            os.rmdir(link)
        except OSError:
            pass
    assert install_identity(tmp_path / "different") != install_identity(target)


def test_same_root_second_guard_is_duplicate_different_root_independent_and_handles_are_x64_safe(tmp_path: Path) -> None:
    kernel = FakeKernel()
    windows = FakeWindows()
    root_a = _mkdir(tmp_path / "a")
    root_b = _mkdir(tmp_path / "b")

    first = SingleInstanceGuard(root_a, kernel=kernel, windows_api=windows, platform="nt")
    assert first.acquire() is AcquireStatus.ACQUIRED
    assert first.handle is not None and first.handle > 2**32
    first_handle = first.handle
    assert kernel.names == [first.identity.mutex_name]

    second = SingleInstanceGuard(root_a, kernel=kernel, windows_api=windows, platform="nt")
    assert second.acquire() is AcquireStatus.DUPLICATE
    assert second.handle is None
    assert second.activation_attempted is True
    assert second.activation_succeeded is False
    assert second.error
    assert len(kernel.close_calls) == 1 and kernel.close_calls[0] > 2**32
    assert first.handle == first_handle and first_handle in kernel.open_handles

    other = SingleInstanceGuard(root_b, kernel=kernel, windows_api=windows, platform="nt")
    assert other.acquire() is AcquireStatus.ACQUIRED
    assert other.handle is not None and other.handle > 2**32 and other.handle != first_handle
    assert other.identity.mutex_name != first.identity.mutex_name

    first.close()
    assert first.handle is None
    assert kernel.close_calls.count(first_handle) == 1
    first.close()
    assert kernel.close_calls.count(first_handle) == 1

    again = SingleInstanceGuard(root_a, kernel=kernel, windows_api=windows, platform="nt")
    assert again.acquire() is AcquireStatus.ACQUIRED
    assert again.handle is not None
    again.close()
    other.close()


def test_duplicate_routes_by_exact_root_property_not_title(tmp_path: Path) -> None:
    root_a = _mkdir(tmp_path / "same-title-a")
    root_b = _mkdir(tmp_path / "same-title-b")
    ident_a = install_identity(root_a)
    ident_b = install_identity(root_b)
    kernel = FakeKernel()
    windows = FakeWindows()
    hwnd_a = 0x2_0000_1111
    hwnd_b = 0x2_0000_2222
    hwnd_decoy = 0x2_0000_3333
    title = "洛天依 · AgentluoChat Lite"
    windows.register(hwnd_a, ident_a.window_property, title=title)
    windows.register(hwnd_b, ident_b.window_property, title=title)
    windows.register(hwnd_decoy, "Other.App.Window", title=title)

    owner_a = SingleInstanceGuard(root_a, kernel=kernel, windows_api=windows, platform="nt")
    assert owner_a.acquire() is AcquireStatus.ACQUIRED
    dup_a = SingleInstanceGuard(root_a, kernel=kernel, windows_api=windows, platform="nt")
    assert dup_a.acquire() is AcquireStatus.DUPLICATE
    assert windows.activated == [hwnd_a]
    assert dup_a.activation_succeeded is True
    assert dup_a.error == ""

    owner_b = SingleInstanceGuard(root_b, kernel=kernel, windows_api=windows, platform="nt")
    assert owner_b.acquire() is AcquireStatus.ACQUIRED
    dup_b = SingleInstanceGuard(root_b, kernel=kernel, windows_api=windows, platform="nt")
    assert dup_b.acquire() is AcquireStatus.DUPLICATE
    assert windows.activated == [hwnd_a, hwnd_b]
    assert hwnd_decoy not in windows.activated
    owner_a.close()
    owner_b.close()


def test_duplicate_activation_failure_keeps_duplicate_status_and_no_owned_handle(tmp_path: Path) -> None:
    kernel = FakeKernel()
    windows = FakeWindows()
    root = _mkdir(tmp_path / "root")
    owner = SingleInstanceGuard(root, kernel=kernel, windows_api=windows, platform="nt")
    assert owner.acquire() is AcquireStatus.ACQUIRED
    dup = SingleInstanceGuard(root, kernel=kernel, windows_api=windows, platform="nt")
    try:
        hwnd = 0x1_0000_0001
        windows.register(hwnd, dup.identity.window_property)
        windows.fail_activate = True
        assert dup.acquire() is AcquireStatus.DUPLICATE
        assert dup.handle is None
        assert dup.activation_attempted is True
        assert dup.activation_succeeded is False
        assert dup.error
        assert "实例" in dup.error
        assert windows.activated == []
    finally:
        dup.close()
        owner.close()


def test_mutex_failures_fail_closed_with_actionable_error(tmp_path: Path) -> None:
    root = _mkdir(tmp_path / "root")
    windows = FakeWindows()

    raising = SingleInstanceGuard(root, kernel=FakeKernel(create_exc=OSError("kernel exploded")), windows_api=windows, platform="nt")
    assert raising.acquire() is AcquireStatus.ERROR
    assert raising.handle is None
    assert "kernel exploded" in raising.error
    with pytest.raises(SingleInstanceError):
        raising.attach_window(123)
    raising.close()

    null_handle = SingleInstanceGuard(root, kernel=FakeKernel(create_result=(None, 5)), windows_api=windows, platform="nt")
    assert null_handle.acquire() is AcquireStatus.ERROR
    assert null_handle.handle is None
    assert "5" in null_handle.error
    null_handle.close()


def test_attach_failure_and_exception_unregister_property_before_close(tmp_path: Path) -> None:
    kernel = FakeKernel()
    windows = FakeWindows()
    root = _mkdir(tmp_path / "root")
    guard = SingleInstanceGuard(root, kernel=kernel, windows_api=windows, platform="nt")
    assert guard.acquire() is AcquireStatus.ACQUIRED
    handle = guard.handle

    windows.fail_set = True
    with pytest.raises(SingleInstanceError):
        guard.attach_window(0x1_0000_0001)
    with pytest.raises(SingleInstanceError):
        guard.attach_window(0)
    assert windows.removed == []
    guard.close()
    assert guard.handle is None
    assert kernel.close_calls == [handle]
    guard.close()
    assert kernel.close_calls == [handle]

    second_windows = FakeWindows()
    second = SingleInstanceGuard(root, kernel=FakeKernel(), windows_api=second_windows, platform="nt")
    assert second.acquire() is AcquireStatus.ACQUIRED
    hwnd = 0x2_1234_5678
    with pytest.raises(RuntimeError, match="boom"):
        with second.registered_window(hwnd):
            assert second_windows.get_property(hwnd, second.identity.window_property) is not None
            raise RuntimeError("boom")
    assert second_windows.removed == [(hwnd, second.identity.window_property)]
    assert second_windows.get_property(hwnd, second.identity.window_property) is None
    assert second.handle is not None
    second.close()
    assert second.handle is None
    assert second_windows.removed == [(hwnd, second.identity.window_property)]

    order: list[tuple[str, int]] = []
    third_windows = FakeWindows(order=order)
    third_kernel = FakeKernel(order=order)
    third = SingleInstanceGuard(root, kernel=third_kernel, windows_api=third_windows, platform="nt")
    assert third.acquire() is AcquireStatus.ACQUIRED
    third_handle = third.handle
    third.attach_window(hwnd)
    assert order == []
    third.close()
    assert order == [("remove", hwnd), ("close", third_handle)]
    assert third_windows.removed == [(hwnd, third.identity.window_property)]
    assert third.identity.window_property not in third_windows.properties.get(hwnd, {})


def test_non_windows_and_allow_multiple_bypass_without_touching_kernel(tmp_path: Path) -> None:
    root = _mkdir(tmp_path / "root")
    kernel = FakeKernel(create_exc=AssertionError("must not create mutex"))
    windows = FakeWindows()
    windows.fail_set = True

    posix_guard = SingleInstanceGuard(root, kernel=kernel, windows_api=windows, platform="posix")
    assert posix_guard.acquire() is AcquireStatus.BYPASSED
    posix_guard.attach_window(0x1_0000_0001)
    posix_guard.detach_window()
    posix_guard.close()
    assert kernel.names == [] and kernel.close_calls == []
    assert windows.properties == {} and windows.removed == []

    bypass = SingleInstanceGuard(root, kernel=kernel, windows_api=windows, platform="nt")
    assert bypass.acquire(allow_multiple=True) is AcquireStatus.BYPASSED
    bypass.attach_window(0x1_0000_0001)
    bypass.close()
    assert kernel.names == [] and kernel.close_calls == []
    assert windows.properties == {}


def test_main_fails_closed_before_touching_install_paths_or_loading_desktop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    root = _mkdir(tmp_path / "cli-root")
    calls: list[str] = []

    class FakeGuard:
        def __init__(self, value: Path) -> None:
            self.identity = install_identity(value)
            self.error = "模拟互斥失败"
            self.handle = None

        def acquire(self, *, allow_multiple: bool = False) -> AcquireStatus:
            calls.append(f"acquire:{allow_multiple}")
            return AcquireStatus.ERROR

        def close(self) -> None:
            calls.append("close")

    def fail_install_paths(_root):  # noqa: ANN001
        raise AssertionError("ERROR 状态不得创建安装目录")

    monkeypatch.setattr(cli, "SingleInstanceGuard", FakeGuard)
    monkeypatch.setattr(cli, "InstallPaths", fail_install_paths)
    before = set(sys.modules)
    assert cli.main(["--root", str(root)]) == 1
    assert "模拟互斥失败" in capsys.readouterr().err
    assert calls == ["acquire:False", "close"]
    assert not any(name.startswith("agentluo_lite.desktop") for name in set(sys.modules) - before)


def test_main_duplicate_exits_zero_without_creating_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    root = _mkdir(tmp_path / "cli-root")
    calls: list[str] = []

    class FakeGuard:
        def __init__(self, value: Path) -> None:
            self.identity = install_identity(value)
            self.error = "同一安装目录已有实例运行"
            self.handle = None

        def acquire(self, *, allow_multiple: bool = False) -> AcquireStatus:
            calls.append(f"acquire:{allow_multiple}")
            return AcquireStatus.DUPLICATE

        def close(self) -> None:
            calls.append("close")

    def fail_install_paths(_root):  # noqa: ANN001
        raise AssertionError("DUPLICATE 状态不得创建安装目录")

    monkeypatch.setattr(cli, "SingleInstanceGuard", FakeGuard)
    monkeypatch.setattr(cli, "InstallPaths", fail_install_paths)
    assert cli.main(["--root", str(root)]) == 0
    assert "同一安装目录已有实例运行" in capsys.readouterr().err
    assert calls == ["acquire:False", "close"]


@pytest.mark.parametrize(
    "flag_values, expected_bypass",
    [([], False), (["--allow-multiple"], True), (["--smoke"], True), (["--allow-multiple", "--smoke"], True)],
)
def test_main_passes_existing_test_bypass_flags_to_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flag_values: list[str],
    expected_bypass: bool,
) -> None:
    root = _mkdir(tmp_path / "cli-root")
    calls: list[str] = []

    class FakeGuard:
        def __init__(self, value: Path) -> None:
            self.identity = install_identity(value)
            self.error = ""
            self.handle = None

        def acquire(self, *, allow_multiple: bool = False) -> AcquireStatus:
            calls.append(f"acquire:{allow_multiple}")
            return AcquireStatus.BYPASSED if allow_multiple else AcquireStatus.ERROR

        def close(self) -> None:
            calls.append("close")

    class StopAfterPaths:
        def __init__(self, _root):  # noqa: ANN001
            pass

        def ensure(self):
            raise cli.PathError("停止于安装目录检查")

    monkeypatch.setattr(cli, "SingleInstanceGuard", FakeGuard)
    monkeypatch.setattr(cli, "InstallPaths", StopAfterPaths)
    errors = []
    monkeypatch.setattr(cli, "_show_directory_error", lambda path, exc: errors.append((path, str(exc))))
    result = cli.main(["--root", str(root), *flag_values])
    assert result == 1
    assert calls == [f"acquire:{expected_bypass}", "close"]
    err = capsys.readouterr().err
    if expected_bypass:
        assert errors == [(root.resolve(), "停止于安装目录检查")]
    else:
        assert "无法初始化单实例保护" in err


@WINDOWS_ONLY
def test_startup_shows_directory_error_without_console(tmp_path, monkeypatch):
    # 同名文件阻止创建数据目录，复现早于日志和主窗口的启动失败。
    root = tmp_path / "安装位置"
    root.mkdir()
    data = root / "data"
    data.write_bytes(b"original")
    dialogs = []
    monkeypatch.setattr(cli.sys, "stderr", None)
    monkeypatch.setattr(cli.ctypes.windll.user32, "MessageBoxW", lambda _, text, title, flags: dialogs.append(text))
    assert cli.main(["--root", str(root)]) == 1
    assert len(dialogs) == 1
    assert str(data) in dialogs[0] and "可写位置" in dialogs[0] and "保留" in dialogs[0]
    assert data.read_bytes() == b"original"


@WINDOWS_ONLY
def test_real_windows_mutex_guards_same_root_duplicate_different_root_and_reacquire(tmp_path: Path) -> None:
    root_a = _mkdir(tmp_path / "real-a")
    root_b = _mkdir(tmp_path / "real-b")

    first = SingleInstanceGuard(root_a)
    second = SingleInstanceGuard(root_a)
    other = SingleInstanceGuard(root_b)
    try:
        assert first.acquire() is AcquireStatus.ACQUIRED
        assert isinstance(first.handle, int) and first.handle > 0
        assert second.acquire() is AcquireStatus.DUPLICATE
        assert second.handle is None
        assert second.activation_attempted is True
        assert other.acquire() is AcquireStatus.ACQUIRED
        assert other.handle is not None and other.handle != first.handle
    finally:
        second.close()
        other.close()
        first.close()

    reacquired = SingleInstanceGuard(root_a)
    try:
        assert reacquired.acquire() is AcquireStatus.ACQUIRED
        assert reacquired.handle is not None
    finally:
        reacquired.close()

    after_release = SingleInstanceGuard(root_a)
    try:
        assert after_release.acquire() is AcquireStatus.ACQUIRED
    finally:
        after_release.close()


@WINDOWS_ONLY
def test_real_windows_mutex_is_held_across_local_processes(tmp_path: Path) -> None:
    root = _mkdir(tmp_path / "multiprocess")
    script = (
        "import sys\n"
        "from agentluo_lite.runtime.single_instance import SingleInstanceGuard\n"
        "guard = SingleInstanceGuard(sys.argv[1])\n"
        "status = guard.acquire()\n"
        "print(status.value, flush=True)\n"
        "if status.value != 'acquired':\n"
        "    raise SystemExit(2)\n"
        "try:\n"
        "    sys.stdin.readline()\n"
        "finally:\n"
        "    guard.close()\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(root)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
        cwd=str(ROOT),
    )
    contender = SingleInstanceGuard(root)
    other_root = SingleInstanceGuard(_mkdir(tmp_path / "multiprocess-other"))
    try:
        line = proc.stdout.readline().strip() if proc.stdout is not None else ""
        assert line == "acquired", proc.stderr.read() if proc.stderr is not None and proc.poll() is not None else line
        assert contender.acquire() is AcquireStatus.DUPLICATE
        assert other_root.acquire() is AcquireStatus.ACQUIRED
    finally:
        contender.close()
        other_root.close()
        if proc.poll() is None and proc.stdin is not None:
            proc.stdin.write("release\n")
            proc.stdin.flush()
        proc.communicate(timeout=15)
    assert proc.returncode == 0

    reacquired = SingleInstanceGuard(root)
    try:
        assert reacquired.acquire() is AcquireStatus.ACQUIRED
    finally:
        reacquired.close()


@WINDOWS_ONLY
def test_real_win32_property_enum_routes_exact_root_not_title(tmp_path: Path) -> None:
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL

    root_a = _mkdir(tmp_path / "win-a")
    root_b = _mkdir(tmp_path / "win-b")
    ident_a = install_identity(root_a)
    ident_b = install_identity(root_b)
    title = "洛天依 · AgentluoChat Lite"
    hwnd_a = user32.CreateWindowExW(0, "STATIC", title, 0, 0, 0, 120, 40, None, None, None, None)
    hwnd_b = user32.CreateWindowExW(0, "STATIC", title, 0, 0, 0, 120, 40, None, None, None, None)
    assert hwnd_a and hwnd_b
    api = Win32Windows()
    try:
        assert api.set_property(int(hwnd_a), ident_a.window_property, 0x1_0000_0001)
        assert api.set_property(int(hwnd_b), ident_b.window_property, 0x1_0000_0002)
        assert api.find_window_with_property(ident_a.window_property) == int(hwnd_a)
        assert api.find_window_with_property(ident_b.window_property) == int(hwnd_b)
        assert api.remove_property(int(hwnd_a), ident_a.window_property) == 0x1_0000_0001
        assert api.find_window_with_property(ident_a.window_property) is None
        assert api.find_window_with_property(ident_b.window_property) == int(hwnd_b)
    finally:
        api.remove_property(int(hwnd_a), ident_a.window_property)
        api.remove_property(int(hwnd_b), ident_b.window_property)
        user32.DestroyWindow(hwnd_a)
        user32.DestroyWindow(hwnd_b)


@pytest.mark.parametrize(
    "exposed, window_pixels, frame_pixels, failure",
    [
        (False, [0, 0, 0], [221, 224, 224], "window_not_exposed"),
        (False, [221, 224, 224], [221, 224, 224], "window_not_exposed"),
        (True, [221, 30, 224], [221, 224, 224], "background_dark"),
        (True, [0, 0, 0], [0, 0, 0], "background_dark"),
        (True, [221, 31, 224], [221, 224, 224], None),
        (True, [221, 224, 224], None, None),
        (True, None, [221, 224, 224], "screenshot_empty"),
    ],
)
def test_smoke_report_distinguishes_window_capture_from_live2d_rendering(
    tmp_path, monkeypatch, exposed, window_pixels, frame_pixels, failure
):
    """发布验收看已暴露的整窗截图，单独读取 OpenGL 不能替代或改变这张截图。"""
    from PySide6.QtCore import QRect, QTimer
    from PySide6.QtGui import QColor, QImage

    # 模拟带偏移的舞台和 150% 缩放，只有指定三个采样点非黑。
    def image(width, height, left, top, pixels):
        result = QImage(width, height, QImage.Format.Format_RGB32)
        result.fill(0)
        for dx, v in zip([15, 60, 105], pixels):
            result.setPixelColor(left + dx, top + 15, QColor(v, v, v))
        return result

    screenshot = QImage() if window_pixels is None else image(360, 210, 30, 15, window_pixels)
    shot = SimpleNamespace(
        isNull=screenshot.isNull, save=screenshot.save, toImage=lambda: screenshot, devicePixelRatio=lambda: 1.5,
    )

    def framebuffer():
        if frame_pixels is None:
            raise RuntimeError("OpenGL readback failed")
        return image(150, 150, 0, 0, frame_pixels)

    live = SimpleNamespace(ready=True, error="", expression_ids=lambda: [], grabFramebuffer=framebuffer)
    quit_requests = []
    window = SimpleNamespace(
        ready=True, events_count=0, tray=None, models={}, boot={}, width=lambda: 240, height=lambda: 140,
        stage=SimpleNamespace(live=live, geometry=lambda: QRect(20, 10, 100, 100)),
        screen=lambda: SimpleNamespace(grabWindow=lambda _wid: shot), winId=lambda: 1,
        isVisible=lambda: True, windowHandle=lambda: SimpleNamespace(isExposed=lambda: exposed),
        request_quit=lambda: quit_requests.append(True),
    )
    engine = SimpleNamespace(
        ready=SimpleNamespace(connect=lambda cb: cb({})), failed=SimpleNamespace(connect=lambda cb: None)
    )
    monkeypatch.setattr(QTimer, "singleShot", lambda delay, cb: cb() if delay == 2500 else None)
    report = tmp_path / "report.json"
    args = cli.parse_args(["--smoke", "--smoke-out", str(report)])
    cli._install_smoke_hooks(None, window, engine, args, None, tmp_path, True)
    result = json.loads(report.read_text(encoding="utf-8"))
    assert quit_requests == [True]
    assert result["ok"] is (failure is None)
    assert result["screenshot_ok"] is (window_pixels is not None)
    if window_pixels is not None:
        assert QImage(result["screenshot"]) == screenshot
    assert result["background_visible"] is bool(window_pixels and min(window_pixels) > 30)
    assert result["window_visible"] is True
    assert result["window_exposed"] is exposed
    assert result["window_background_samples"] == (window_pixels or [])
    if failure:
        assert failure in result["smoke_failures"]
    else:
        assert result["smoke_failures"] == []
    assert result["framebuffer_background_samples"] == (frame_pixels or [])
    if frame_pixels is None:
        assert result["framebuffer_background_visible"] is None
        assert result["framebuffer_error"]
    else:
        assert result["framebuffer_size"] == [150, 150]
        assert result["framebuffer_background_visible"] is (min(frame_pixels) > 30)
        assert not result["framebuffer_error"]


def test_smoke_report_does_not_mistake_a_bright_fallback_for_a_working_model(tmp_path):
    from PySide6.QtGui import QImage

    fallback = QImage(80, 60, QImage.Format.Format_RGB32)
    fallback.fill(0xFFFFFF)
    shot = SimpleNamespace(
        isNull=fallback.isNull, save=fallback.save, toImage=lambda: fallback, devicePixelRatio=lambda: 1,
    )
    live = SimpleNamespace(ready=False, error="model load failed", expression_ids=lambda: [])
    window = SimpleNamespace(
        ready=True, events_count=0, tray=None, models={}, boot={}, width=fallback.width, height=fallback.height,
        stage=SimpleNamespace(live=live, geometry=fallback.rect),
        screen=lambda: SimpleNamespace(grabWindow=lambda _wid: shot), winId=lambda: 1,
        isVisible=lambda: True, windowHandle=lambda: SimpleNamespace(isExposed=lambda: True),
    )
    report = cli._capture_smoke_report(window, tmp_path, True, tmp_path / "shot.png")
    assert report["ok"] is False and report["background_visible"] is True
    assert report["smoke_failures"] == ["live2d_ready_failed"]
    assert report["framebuffer_background_visible"] is None
    assert report["framebuffer_error"] == "live2d_not_ready"

    # 无法保存截图时仍记录采样值和具体失败原因，不能将其误报为黑底。
    report = cli._capture_smoke_report(window, tmp_path, True, tmp_path / "missing" / "shot.png")
    assert report["ok"] is False and report["screenshot_ok"] is False
    assert report["window_background_samples"] == [255, 255, 255]
    assert set(report["smoke_failures"]) == {"screenshot_save_failed", "live2d_ready_failed"}


def test_smoke_report_paths_payload_fields_and_shutdown_sequence_are_preserved(tmp_path: Path) -> None:
    data = tmp_path / "data"
    args = cli.parse_args(["--smoke", "--smoke-out", str(tmp_path / "shot.png")])
    report_path, shot_path = cli._smoke_paths(args, SimpleNamespace(data=data))
    assert report_path == tmp_path / "shot.json"
    assert shot_path == tmp_path / "shot.png"
    default_args = cli.parse_args(["--smoke"])
    default_report, default_shot = cli._smoke_paths(default_args, SimpleNamespace(data=data))
    assert default_report == data / "logs" / "smoke-report.json"
    assert default_shot == data / "logs" / "smoke-report.png"

    class FakeLive:
        ready = True
        error = None

        def expression_ids(self) -> list[str]:
            return ["sing", "moemoe"]

    class FakeWindow:
        ready = True
        stage = SimpleNamespace(live=FakeLive())
        events_count = 9
        tray = object()
        models = {"purposes": {"chat": {"ready": True}, "tts": {"ready": False}}}
        boot = {"singing": {"packaged": True}}

        def width(self) -> int:
            return 1180

        def height(self) -> int:
            return 760

    root = tmp_path / "root"
    payload = cli._smoke_payload(FakeWindow(), root, True, shot_path, True)
    assert list(payload) == [
        "ok",
        "ready",
        "screenshot",
        "screenshot_ok",
        "native_live2d",
        "live2d_ready",
        "live2d_error",
        "expression_ids",
        "window_size",
        "events_seen",
        "tray_available",
        "models_ready",
        "packaged_songs",
        "root",
        "smoke",
    ]
    assert payload == {
        "ok": True,
        "ready": True,
        "screenshot": str(shot_path),
        "screenshot_ok": True,
        "native_live2d": True,
        "live2d_ready": True,
        "live2d_error": None,
        "expression_ids": ["sing", "moemoe"],
        "window_size": [1180, 760],
        "events_seen": 9,
        "tray_available": True,
        "models_ready": {"chat": True, "tts": False},
        "packaged_songs": True,
        "root": str(root),
        "smoke": True,
    }
    cli._write_smoke_report(report_path, payload)
    assert '"smoke": true' in report_path.read_text(encoding="utf-8")

    class FakeEngine:
        def __init__(self) -> None:
            self.running = True
            self.calls: list[tuple[str, int | None]] = []
            self.wait_results = [False, True]

        def isRunning(self) -> bool:  # noqa: N802
            self.calls.append(("isRunning", None))
            return self.running

        def request_shutdown(self) -> None:
            self.calls.append(("request_shutdown", None))

        def wait(self, timeout: int | None = None) -> bool:
            self.calls.append(("wait", timeout))
            return self.wait_results.pop(0)

        def terminate(self) -> None:
            self.calls.append(("terminate", None))

    engine = FakeEngine()
    cli._shutdown_engine(engine)
    assert engine.calls == [
        ("isRunning", None),
        ("request_shutdown", None),
        ("wait", cli.ENGINE_SHUTDOWN_WAIT_MS),
        ("wait", None),
    ]
    assert ("terminate", None) not in engine.calls
    stopped = FakeEngine()
    stopped.running = False
    cli._shutdown_engine(stopped)
    assert stopped.calls == [("isRunning", None)]


@WINDOWS_ONLY
def test_win32_bindings_declare_pointer_sized_prototypes() -> None:
    kernel = Win32Kernel()
    assert kernel._create_mutex.restype is not None
    assert kernel._close_handle.argtypes is not None
    windows = Win32Windows()
    assert len(windows._set_prop.argtypes or ()) == 3
    assert len(windows._remove_prop.argtypes or ()) == 2
    assert windows._get_prop.restype is not None
    assert len(windows._enum_windows.argtypes or ()) == 2
