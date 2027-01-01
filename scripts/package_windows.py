"""在临时安装根生成并自检 Windows 候选包，拒绝夹带本机运行数据。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
APP = "AgentluoChat-Lite"
LICENSES = ("LICENSE", "LICENSE.upstream", "NOTICE.md")


def _tracked_paths(root: Path, directory: str) -> list[Path]:
    output = subprocess.check_output(["git", "ls-files", "-z", "--", directory], cwd=root)
    return [Path(name) for name in output.decode("utf-8").split("\0") if name]


def _stage(root: Path, work: Path) -> None:
    # 从受版本管理的资源清单复制，避免把工作区里额外的录音、图片和源码打进包。
    names = _tracked_paths(root, "resources")
    if Path("resources/song_pack/catalog.json") not in names:
        raise RuntimeError("未找到完整的随包资源清单")
    for name in names:
        source = root / name
        if not source.is_file() or source.resolve() != source:
            raise RuntimeError(f"发布资源缺失或指向其他位置：{name}")
        dest = work / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
    (work / "scripts").mkdir()
    for script in ("build_agentluochat_windows.ps1", "launch_agentluochat_lite.py"):
        shutil.copyfile(root / "scripts" / script, work / "scripts" / script)
    for name in _tracked_paths(root, "src/agentluo_lite"):
        source = root / name
        if not source.is_file() or source.resolve() != source:
            raise RuntimeError(f"发布源码缺失或指向其他位置：{name}")
        dest = work / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)


def _check_package(bundle: Path, work: Path) -> None:
    report = work / "runtime.json"
    result = subprocess.run(
        [str(bundle / f"{APP}.exe"), "--check-runtime", str(report)],
        cwd=bundle, timeout=120,
    )
    data = json.loads(report.read_text(encoding="utf-8"))
    print(json.dumps(data, ensure_ascii=False))
    if result.returncode or data.get("ok") is not True or data.get("frozen") is not True:
        raise RuntimeError("发布包运行依赖自检失败")
    expected = {f"{APP}.exe", "_internal"}
    if {path.name for path in bundle.iterdir()} != expected:
        raise RuntimeError("输出目录含运行数据或其他额外文件")
    resources = bundle / "_internal" / "resources"
    original = work / "resources"
    source_names = {path.relative_to(original) for path in original.rglob("*") if path.is_file()}
    packed_names = {path.relative_to(resources) for path in resources.rglob("*") if path.is_file()}
    if source_names != packed_names:
        raise RuntimeError("打包前后的资源清单不一致")
    for name in source_names:
        if (resources / name).read_bytes() != (original / name).read_bytes():
            raise RuntimeError(f"打包前后的资源内容不一致：{name}")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def package(output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    dest = output / f"{APP}-Windows-x64.zip"
    with tempfile.TemporaryDirectory(prefix="agentluo-win-") as tmp:
        work = Path(tmp).resolve()
        _stage(ROOT, work)
        env = os.environ.copy()
        env["PYINSTALLER_CONFIG_DIR"] = str(work / "pyinstaller-cache")
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned",
             "-File", str(work / "scripts" / "build_agentluochat_windows.ps1"), "-Python", sys.executable],
            cwd=work, env=env, check=True,
        )
        bundle = work / "dist" / APP
        _check_package(bundle, work)
        with tempfile.TemporaryDirectory(dir=output) as staging:
            archive = Path(staging) / dest.name
            with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_DEFLATED) as package_file:
                for path in sorted(bundle.rglob("*")):
                    if path.is_file():
                        package_file.write(path, path.relative_to(bundle.parent))
                for name in LICENSES:
                    package_file.write(ROOT / name, f"{APP}/{name}")
            with zipfile.ZipFile(archive) as package_file:
                if package_file.testzip() is not None:
                    raise RuntimeError("候选包 ZIP 校验失败")
            checksum = _sha256(archive)
            digest_file = archive.with_suffix(".zip.sha256")
            digest_file.write_text(f"{checksum}  {dest.name}\n", encoding="ascii")
            archive.replace(dest)
            digest_file.replace(output / digest_file.name)
    print(dest, checksum)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    package(parser.parse_args().output.resolve())
