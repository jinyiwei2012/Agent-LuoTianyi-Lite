from __future__ import annotations

import os
import re
import secrets
import stat
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


class PathError(RuntimeError):
    pass


_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def default_install_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    env = os.environ.get("AGENTLUO_CHAT_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    # src/agentluo_lite/infrastructure/platform/paths.py → 仓库根目录（开发运行）
    return Path(__file__).resolve().parents[4]


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp-" + secrets.token_hex(4))
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


@dataclass(frozen=True)
class ProfilePaths:
    version: str
    directory: Path

    @property
    def chat_db(self) -> Path:
        return self.directory / "chat.sqlite"

    @property
    def memory_db(self) -> Path:
        return self.directory / "memory.sqlite"

    @property
    def media_dir(self) -> Path:
        return self.directory / "media"

    @property
    def settings_file(self) -> Path:
        return self.directory / "settings.json"

    def ensure(self) -> "ProfilePaths":
        self.directory.mkdir(parents=True, exist_ok=True)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        # 档案布局自带正本数据库文件；首次打开时由存储层建表
        for database in (self.chat_db, self.memory_db):
            if not database.exists():
                database.touch()
        return self


class InstallPaths:
    """安装根目录与本地档案布局（与当前工作目录无关）。"""

    def __init__(self, root: Path | None = None, *, resources: Path | None = None) -> None:
        self.root = Path(root).resolve() if root else default_install_root()
        resources = resources or self.root / "resources"
        # PyInstaller onedir 默认把只读数据放在 _internal；冻结运行时允许从 _MEIPASS 读取随包资源
        if not resources.is_dir() and getattr(sys, "frozen", False):
            bundled = Path(getattr(sys, "_MEIPASS", self.root)) / "resources"
            if bundled.is_dir():
                resources = bundled
        self.resources = resources
        self.data = self.root / "data"
        self.current_file = self.data / "current"
        self.profiles = self.data / "profiles"
        self.secrets_dir = self.data / "secrets"
        self.indexes = self.data / "indexes"
        self.cache = self.data / "cache"
        self.logs = self.data / "logs"
        self._active: ProfilePaths | None = None

    def ensure(self) -> "InstallPaths":
        try:
            for directory in (self.data, self.profiles, self.secrets_dir, self.indexes, self.cache, self.logs):
                directory.mkdir(parents=True, exist_ok=True)
            probe = self.data / (".write-test-" + secrets.token_hex(4))
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except OSError as exc:
            raise PathError(f"安装目录不可写：{self.root}（请移动到可写目录后重试）") from exc
        return self

    def validate_version(self, version: str) -> str:
        if not isinstance(version, str) or not _VERSION_RE.match(version):
            raise PathError("档案版本标识非法")
        return version

    def new_version(self) -> str:
        return "p" + datetime.now().strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(2)

    def profile(self, version: str | None = None) -> ProfilePaths:
        if version is None:
            active = self.active_version()
            if active is None:
                raise PathError("尚未建立本地档案")
            version = active
        version = self.validate_version(version)
        return ProfilePaths(version=version, directory=self.profiles / version).ensure()

    def _unfinished_first_version(self) -> str | None:
        """仅在首次创建目录后、写入 current 前中断时复用空目录。"""
        try:
            try:
                entries = self.profiles.iterdir()
                entry = next(entries, None)
            except FileNotFoundError:
                return None
            if entry is None:
                return None
            if next(entries, None) is None and re.fullmatch(r"p[0-9]{14}-[0-9a-f]{4}", entry.name):
                info = entry.lstat()
                reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                if stat.S_ISDIR(info.st_mode) and not reparse and not any(entry.iterdir()):
                    return entry.name
        except OSError as exc:
            raise PathError("无法检查已有档案，请检查 data/profiles 的读取权限") from exc
        raise PathError("已有档案但 data/current 缺失，请核对 data/profiles 并恢复原档案标记") from None

    def active_version(self, *, resume_first: bool = False) -> str | None:
        try:
            value = self.current_file.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            version = self._unfinished_first_version()
            if version is not None and resume_first:
                self.switch_current(version)
                return version
            return None
        except (OSError, UnicodeError) as exc:
            raise PathError("无法读取 data/current，请检查权限或恢复原档案标记") from exc
        if not _VERSION_RE.fullmatch(value):
            raise PathError("data/current 内容无效，请核对 data/profiles 并恢复原档案标记")
        if not (self.profiles / value).is_dir():
            raise PathError("data/current 指向的档案目录不可用，请检查 data/profiles 并恢复原目录")
        return value

    def active_profile(self) -> ProfilePaths:
        version = self.active_version()
        if version is None:
            raise PathError("尚未建立本地档案")
        profile = ProfilePaths(version=version, directory=self.profiles / version)
        return profile

    def switch_current(self, version: str) -> None:
        self.validate_version(version)
        if not (self.profiles / version).is_dir():
            raise PathError(f"档案目录不存在：{version}")
        _write_atomic(self.current_file, version + "\n")
        self._active = ProfilePaths(version=version, directory=self.profiles / version)

    def create_profile(self, version: str | None = None, *, activate: bool = True) -> ProfilePaths:
        version = self.validate_version(version or self.new_version())
        profile = ProfilePaths(version=version, directory=self.profiles / version)
        # 只清理本次独占创建的空目录。指针写成功后即使初始化中断，下次仍可继续。
        profile.directory.mkdir(parents=True, exist_ok=False)
        if activate:
            try:
                self.switch_current(version)
            except OSError:
                try:
                    self.current_file.lstat()
                except FileNotFoundError:
                    profile.directory.rmdir()
                raise
        return profile.ensure()

    def cache_dir(self, version: str, kind: str) -> Path:
        path = self.cache / self.validate_version(version) / kind
        path.mkdir(parents=True, exist_ok=True)
        return path

    def index_dir(self, version: str) -> Path:
        path = self.indexes / self.validate_version(version)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def ensure_active_profile(self) -> ProfilePaths:
        self.ensure()
        version = self.active_version(resume_first=True)
        if version is None:
            return self.create_profile()
        return self.profile(version)


def write_json_atomic(path: Path, payload: object) -> None:
    import json

    _write_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2))
