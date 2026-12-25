"""本地持久化失败不能变成成功回执，Windows 打包脚本同样如此。"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agentluo_lite.infrastructure.platform.secrets import SecretError, SecretStore
from tests.agentluochat.conftest import make_core

URL = "https://example.test"


@pytest.mark.parametrize("operation", ["save", "delete", "clear"])
def test_secret_replace_failure_cannot_leak_into_later_save(paths, monkeypatch, operation):
    store = SecretStore(paths.secrets_dir)
    store.save("chat", "original", URL)
    with monkeypatch.context() as patch:
        def denied(*args):
            raise PermissionError

        patch.setattr(os, "replace", denied)
        with pytest.raises(PermissionError):
            if operation == "save":
                store.save("chat", "uncommitted", URL)
            elif operation == "delete":
                store.delete("chat")
            else:
                store.clear()
    assert store.load("chat", URL) == "original"
    store.save("image", "another", URL)
    reopened = SecretStore(paths.secrets_dir)
    assert reopened.load("chat", URL) == "original"
    assert reopened.load("image", URL) == "another"


def test_reappearing_secret_file_is_not_overwritten(paths):
    first = SecretStore(paths.secrets_dir)
    restored = SecretStore(paths.secrets_dir)
    restored.save("chat", "original", URL)
    with pytest.raises(SecretError, match="重启"):
        first.save("image", "another", URL)
    assert SecretStore(paths.secrets_dir).load("chat", URL) == "original"


def test_unreadable_secrets_cannot_be_overwritten(paths, monkeypatch):
    old = SecretStore(paths.secrets_dir)
    old.save("chat", "original", URL)
    before = old.path.read_bytes()

    def denied(*args, **kwargs):
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", denied)
        store = SecretStore(paths.secrets_dir)
    with pytest.raises(SecretError, match="禁止覆盖"):
        store.save("image", "another", URL)
    with pytest.raises(SecretError):
        store.clear()
    assert before == old.path.read_bytes()
    assert SecretStore(paths.secrets_dir).load("chat", URL) == "original"


async def test_cache_freed_excludes_failed_files(paths, backend, monkeypatch):
    core = make_core(paths, backend)
    try:
        root = core.chat.tts_cache_dir
        held = root / "held.wav"
        held.write_bytes(b"held")
        (root / "free.wav").write_bytes(b"abc")
        unlink = Path.unlink

        def locked(path, *args, **kwargs):
            if path == held:
                raise PermissionError
            unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", locked)
        events = []
        core.events.subscribe(events.append)
        assert await core.clear_cache() == {"freed": 3, "failed": 1}
        assert events[-1]["retained_ids"] == ["held"]
        assert core.cache_size() == 4
    finally:
        await core.shutdown()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 打包脚本")
@pytest.mark.parametrize("case", ["failure", "missing", "stale", "installed", "success"])
def test_windows_build_reports_only_new_executable(tmp_path, case):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    source = Path(__file__).resolve().parents[2] / "scripts" / "build_agentluochat_windows.ps1"
    script = Path(shutil.copyfile(source, scripts / source.name))
    exe = tmp_path / "dist/AgentluoChat-Lite/AgentluoChat-Lite.exe"
    exe.parent.mkdir(parents=True)
    if case == "stale":
        exe.write_bytes(b"previous")
    if case == "installed":
        (exe.parent / "data").mkdir()
        (exe.parent / "data/current").write_bytes(b"preserve")
    # 用安装根内的替身模拟 PyInstaller，禁止接触真实构建目录。
    (tmp_path / "PyInstaller.py").write_text({
        "failure": "raise SystemExit(9)",
        "missing": "pass",
        "stale": "pass",
        "installed": "from pathlib import Path\nPath('called').touch()",
        # 全量枚举 PyOpenGL 会把运行时生成的模块错当成缺失的文件。
        "success": (
            "import sys\nfrom pathlib import Path\n"
            "if '--collect-all OpenGL' in ' '.join(sys.argv).replace('=', ' '):\n"
            "    raise SystemExit('Hidden import OpenGL.raw not found')\n"
            f"Path({str(exe)!r}).write_bytes(b'build')"
        ),
    }[case], encoding="utf-8")
    env = {**os.environ, "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]}
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned", "-File", str(script)],
        cwd=tmp_path, env=env, capture_output=True, timeout=40,
    )
    assert (result.returncode == 0) == (case == "success")
    assert (b"Output: " in result.stdout) == (case == "success")
    if case == "failure":
        assert result.returncode == 9
    if case == "installed":
        assert not (tmp_path / "called").exists()
        assert (exe.parent / "data/current").read_bytes() == b"preserve"
