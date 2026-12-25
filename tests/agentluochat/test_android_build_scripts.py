"""Android 构建在进入签名前须区分正式包、试签包和技术验证包。"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell 构建入口")


def run_build(root, variant, *args):
    scripts = root / "scripts"
    scripts.mkdir(exist_ok=True)
    target = scripts / f"build_android_{variant}.ps1"
    shutil.copyfile(Path(__file__).resolve().parents[2] / "scripts" / target.name, target)
    python = root / "python.cmd"
    python.write_text("@exit /b 0\n", encoding="ascii")
    env = {
        **os.environ, "TMP": str(root), "TEMP": str(root), "PATH": str(root) + os.pathsep + os.environ["PATH"],
        "JAVA_HOME": str(root), "ANDROID_HOME": str(root) if (root / "build-tools").is_dir() else "",
        "LITE_TEST_SIGNING": "", "LITE_SIGNING_STORE": "unused", "LITE_SIGNING_PASSWORD": "unused",
    }
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned",
         "-File", str(target), "-Python", str(python), *args],
        cwd=root, env=env, capture_output=True, timeout=30,
    )


@pytest.mark.parametrize("variant", ["lite", "probe"])
def test_windows_powershell_reaches_android_sdk_check(tmp_path, variant):
    # Windows PowerShell 5.1 会以本地代码页解释缺少 BOM 的脚本。
    result = run_build(tmp_path, variant)
    assert result.returncode and b"ANDROID_HOME" in result.stderr
    assert b"ParserError" not in result.stderr


def test_misspelled_test_signing_never_falls_through_to_release(tmp_path):
    result = run_build(tmp_path, "lite", "-TestSignign")
    assert result.returncode and b"NamedParameterNotFound" in result.stderr


def test_local_test_signing_rejects_incomplete_pair_without_fallback(tmp_path):
    tools = tmp_path / "build-tools" / "36.0.0"
    tools.mkdir(parents=True)
    for name in ("apksigner.bat", "zipalign.exe", "aapt2.exe"):
        (tools / name).touch()
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/keytool.exe").touch()
    (tmp_path / "mobile/android").mkdir(parents=True)
    (tmp_path / "mobile/node_modules/.bin").mkdir(parents=True)
    (tmp_path / "mobile/node_modules/.bin/expo.cmd").touch()
    (tmp_path / "npm.cmd").write_text(
        '@if not "%LITE_TEST_SIGNING%"=="1" exit /b 1\n'
        '@if not "%LITE_VARIANT%"=="main" exit /b 1\n'
        '@if defined LITE_SIGNING_STORE exit /b 1\n'
        '@if defined LITE_SIGNING_PASSWORD exit /b 1\n'
        '@exit /b 0\n',
        encoding="ascii",
    )
    pair = tmp_path / "agentluo-lite-test-signing"
    pair.mkdir()
    (pair / "test.p12").write_bytes(b"preserve")
    result = run_build(tmp_path, "lite", "-TestSigning")
    assert result.returncode and b"agentluo-lite-test-signing" in result.stderr.replace(b"\r\n", b"")
    assert (pair / "test.p12").read_bytes() == b"preserve"
    assert not (pair / "password.dpapi").exists()
    assert not (tmp_path / "dist").exists()
