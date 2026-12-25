"""Windows 候选包须能离线读写临时数据，发布内容与安装数据分开。"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agentluo_lite import __main__ as cli
from agentluo_lite.desktop import runtime_check
from scripts import package_windows


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 发布运行时")
def test_offline_check_exercises_real_dependencies_without_initializing_a_profile(tmp_path):
    report = tmp_path / "运行检查 #1.json"
    root = tmp_path / "installation"
    env = {**os.environ, "ANONYMIZED_TELEMETRY": "FALSE"}
    subprocess.run(
        [sys.executable, "-m", "agentluo_lite", "--check-runtime", str(report), "--root", str(root)],
        env=env, check=True, timeout=90,
    )
    result = json.loads(report.read_text(encoding="utf-8"))
    assert result["ok"] and not result["frozen"]
    assert result["checks"] == {name: {"ok": True} for name in ("audio", "sqlite", "chroma")}
    assert not root.exists()


def test_failed_check_does_not_disclose_paths_or_overwrite_existing_output(tmp_path, monkeypatch):
    def missing(_path):
        raise ModuleNotFoundError("private-folder", name="absent")

    monkeypatch.setattr(runtime_check, "_check_sqlite", lambda path: None)
    monkeypatch.setattr(runtime_check, "_check_audio", missing)
    monkeypatch.setattr(runtime_check, "_check_index", lambda path: None)
    output = tmp_path / "runtime.json"
    assert cli.main(["--check-runtime", str(output)]) == 1
    report = output.read_text(encoding="utf-8")
    assert "private-folder" not in report
    data = json.loads(report)
    assert not data["ok"] and data["checks"]["audio"]["module"] == "absent"
    assert data["checks"]["chroma"]["ok"]
    output.write_bytes(b"old report")
    assert cli.main(["--check-runtime", str(output)]) == 2
    assert output.read_bytes() == b"old report"


def test_candidate_omits_untracked_files_and_installed_data(tmp_path, monkeypatch):
    source = tmp_path / "repo"
    work = tmp_path / "work"
    for name in ("resources/song_pack/catalog.json", "resources/private.wav", "data/current",
                 "scripts/build_agentluochat_windows.ps1", "scripts/launch_agentluochat_lite.py",
                 "src/agentluo_lite/__main__.py"):
        file = source / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"temporary")
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: b"resources/song_pack/catalog.json\0")
    package_windows._stage(source, work)
    assert (work / "resources/song_pack/catalog.json").read_bytes() == b"temporary"
    assert not (work / "resources/private.wav").exists()
    assert not (work / "data").exists()


@pytest.mark.parametrize("case", ["data", "corrupt", "missing", "extra", "not_frozen", "failure", "ok"])
def test_zip_requires_self_check_and_matching_resources(tmp_path, monkeypatch, case):
    bundle = tmp_path / "dist" / package_windows.APP
    (tmp_path / "resources").mkdir()
    (tmp_path / "resources/logo").write_bytes(b"logo")
    (bundle / "_internal/resources").mkdir(parents=True)
    (bundle / f"{package_windows.APP}.exe").touch()
    if case != "missing":
        (bundle / "_internal/resources/logo").write_bytes(b"bad" if case == "corrupt" else b"logo")
    if case == "extra":
        (bundle / "_internal/resources/local").touch()
    if case == "data":
        (bundle / "data").mkdir()

    def launch(command, **kwargs):
        Path(command[-1]).write_text(json.dumps({"ok": True, "frozen": case != "not_frozen"}), encoding="utf-8")
        return subprocess.CompletedProcess(command, 1 if case == "failure" else 0)

    monkeypatch.setattr(subprocess, "run", launch)
    if case == "ok":
        package_windows._check_package(bundle, tmp_path)
    else:
        with pytest.raises(RuntimeError):
            package_windows._check_package(bundle, tmp_path)
