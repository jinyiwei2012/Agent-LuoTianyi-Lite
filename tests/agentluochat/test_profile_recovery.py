"""档案指针失败时保留现场，整档恢复后不得自动沿用来源授权。"""

import json
import os
import zipfile
from pathlib import Path

import pytest

from agentluo_lite.infrastructure.lifecycle import CoreError
from agentluo_lite.infrastructure.platform.paths import InstallPaths, PathError
from agentluo_lite.infrastructure.storage.archive import ArchiveError
from tests.agentluochat.conftest import make_core
from tests.agentluochat.test_mobile_migration import _call, _phone


def test_first_pointer_write_can_retry_after_permission_error(paths, monkeypatch):
    def denied(*args):
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", denied)
        with pytest.raises(PermissionError):
            paths.ensure_active_profile()
    assert not paths.current_file.exists()
    assert not list(paths.profiles.iterdir())
    assert paths.ensure_active_profile().version == paths.active_version()


def test_first_creation_resumes_after_interruption_before_switch(paths, monkeypatch):
    def interrupted(version):
        raise SystemExit

    monkeypatch.setattr(paths, "switch_current", interrupted)
    with pytest.raises(SystemExit):
        paths.ensure_active_profile()
    candidate, = paths.profiles.iterdir()
    assert not list(candidate.iterdir()) and not paths.current_file.exists()
    restarted = InstallPaths(paths.root)
    profile = restarted.ensure_active_profile()
    assert profile.directory == candidate and profile.version == restarted.active_version()
    assert profile.chat_db.exists() and profile.memory_db.exists()
    assert list(paths.profiles.iterdir()) == [candidate]


@pytest.mark.parametrize("other", ["unknown", "second"])
def test_missing_pointer_never_claims_an_unidentified_empty_directory(paths, other):
    paths.ensure()
    (paths.profiles / ("unknown" if other == "unknown" else paths.new_version())).mkdir()
    if other == "second":
        (paths.profiles / "another").mkdir()
    entries = set(paths.profiles.iterdir())
    with pytest.raises(PathError, match="data/current"):
        paths.ensure_active_profile()
    assert not paths.current_file.exists() and set(paths.profiles.iterdir()) == entries


def test_transient_pointer_read_error_cannot_replace_profile(paths, monkeypatch):
    original = paths.ensure_active_profile()
    marker = paths.current_file.read_bytes()
    read = Path.read_text

    def denied(path, *args, **kwargs):
        if path == paths.current_file:
            raise PermissionError
        return read(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", denied)
        with pytest.raises(PathError, match="data/current"):
            paths.ensure_active_profile()
    assert paths.current_file.read_bytes() == marker
    assert paths.ensure_active_profile() == original
    assert list(paths.profiles.iterdir()) == [original.directory]


@pytest.mark.parametrize("invalid", [None, b"", b"../", b"missing", b"\xff"])
def test_invalid_pointer_with_existing_profile_requires_recovery(paths, invalid):
    original = paths.ensure_active_profile()
    if invalid is None:
        paths.current_file.unlink()
    else:
        paths.current_file.write_bytes(invalid)
    with pytest.raises(PathError, match="data/current"):
        paths.ensure_active_profile()
    assert list(paths.profiles.iterdir()) == [original.directory]
    assert (paths.current_file.read_bytes() if paths.current_file.exists() else None) == invalid


async def _enable(core, key, space):
    await core.save_one_key(key, space)
    await core.set_tts_consent(True)
    await core.set_auto_read(True)
    await core.set_recall_enabled(True)
    await core.set_proactive(True)


def _assert_isolated(core):
    assert not any(m["ready"] or m["has_key"] for m in core.config.status()["purposes"].values())
    assert not core.settings_store.get("one_key.workspace_id")
    for field in ("tts.consent", "tts.enrollment", "tts.auto_read", "memory.recall_enabled", "ui.proactive_enabled"):
        assert not core.settings_store.get(field)


@pytest.mark.parametrize("space,legacy", [("ws-same", True), ("ws-other", True), ("ws-same", False)])
async def test_phone_to_configured_windows(paths, tmp_path, resources_template, backend, monkeypatch, space, legacy):
    phone = _phone(tmp_path, resources_template, backend)
    archive = tmp_path / "source.zip"
    try:
        await _call(phone, "create_profile")
        await _enable(phone.core, "source", "ws-same")
        await phone.core.publish_post("仅存于备份的私密帖")
        with monkeypatch.context() as patch:
            if legacy:
                patch.setattr("agentluo_lite.infrastructure.storage.archive.portable_settings", lambda settings: settings)
            await phone.core.backup(str(archive))
        assert phone.core.config.tts_consent()
        if not legacy:
            with zipfile.ZipFile(archive) as z:
                settings = json.loads(z.read("settings.json"))
                assert not settings["tts"]["consent"] and not settings["memory"]["recall_enabled"]
                assert settings["verification"] == {}
    finally:
        await phone.core.shutdown()

    for phase in ("restore", "restart", "configured"):
        core = make_core(paths, backend)
        try:
            if phase == "restore":
                await core.save_one_key("target", space)
                await core.set_auto_read(False)
                await core.set_proactive(False)
                await core.set_recall_enabled(False)
                preview = await core.preview_archive("lite", str(archive))
                await core.commit_archive(preview["preview_id"], confirm_replace=True)
            if phase != "configured":
                _assert_isolated(core)
                assert (await core.dynamic.run_once())["skipped"] == 1
                assert not backend.requests
            if phase == "restart":
                await _enable(core, "reconfigured", "ws-same")
            if phase == "configured":
                assert core.config.endpoint("chat").api_key == "reconfigured"
                assert core.config.tts_consent() and core.config.auto_read()
                assert core.install_secrets.load("chat", core.config.endpoint("chat").base_url) == "target"
        finally:
            await core.shutdown()


@pytest.mark.parametrize("directory", ["secrets_dir", "profiles"])
async def test_restore_never_reuses_previous_directory(paths, tmp_path, backend, monkeypatch, directory):
    core = make_core(paths, backend)
    try:
        await _enable(core, "installed", "current-ws")
        original = core.profile.version
        backup = await core.backup(str(tmp_path / "same.zip"))
        preview = await core.preview_archive("lite", backup["path"])
        existing = getattr(paths, directory) / "used-version"
        existing.mkdir()
        (existing / "keep").write_bytes(b"old")
        monkeypatch.setattr(paths, "new_version", lambda: "used-version")
        with pytest.raises(ArchiveError, match="版本已存在"):
            await core.commit_archive(preview["preview_id"], confirm_replace=True)
        assert paths.active_version() == original and core.config.tts_consent()
        assert core.config.endpoint("chat").api_key == "installed"
        assert (existing / "keep").read_bytes() == b"old"
    finally:
        await core.shutdown()


async def test_restore_failure_preserves_writer_error_with_unreadable_pointer(paths, tmp_path, backend, monkeypatch):
    core = make_core(paths, backend)
    original = core.profile

    def unreadable():
        raise PathError("无法读取 data/current")

    def fail_write(loaded, profile):
        monkeypatch.setattr(paths, "active_version", unreadable)
        raise ArchiveError("写入失败")

    try:
        backup = await core.backup(str(tmp_path / "source.zip"))
        preview = await core.preview_archive("lite", backup["path"])
        monkeypatch.setattr("agentluo_lite.runtime.core.restore_lite_backup_into_profile", fail_write)
        with pytest.raises(ArchiveError, match="写入失败"):
            await core.commit_archive(preview["preview_id"], confirm_replace=True)
        assert list(paths.profiles.iterdir()) == [original.directory]
        assert core.profile == original
    finally:
        await core.shutdown()


@pytest.mark.parametrize("failure", [
    b"{", b"[]", b'{"tts": null}', b'{"models":{"chat":1}}', b'{"preferences":1}', b"\xff", None,
])
async def test_old_desktop_restore_keeps_unreadable_settings_for_repair(paths, backend, monkeypatch, failure):
    old = make_core(paths, backend)
    try:
        await _enable(old, "install", "old-ws")
        old.chat_db.set_meta("restored_from_backup", "1")
        settings = old.profile.settings_file
        original = settings.read_bytes()
    finally:
        await old.shutdown()

    read = Path.read_text

    def denied(path, *args, **kwargs):
        if path == settings:
            raise PermissionError
        return read(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        if failure is None:
            patch.setattr(Path, "read_text", denied)
        else:
            settings.write_bytes(failure)
        with pytest.raises(CoreError, match="settings.json"):
            make_core(paths, backend)
        assert settings.read_bytes() == (original if failure is None else failure)
    settings.write_bytes(original)
    retried = make_core(paths, backend)
    try:
        _assert_isolated(retried)
        assert (await retried.bootstrap())["profile"]["migrated_credentials"]
        assert not backend.requests
    finally:
        await retried.shutdown()


async def test_old_desktop_restore_migrates_once_and_failed_write_is_retryable(paths, backend, monkeypatch):
    old = make_core(paths, backend)
    try:
        await _enable(old, "install", "old-ws")
        await old.save_preferences({"address": "小晴"})
        await old.publish_post("升级仍保留")
        old.chat_db.set_meta("restored_from_backup", "1")
        before = old.profile.settings_file.read_bytes()
        key_data = old.install_secrets.path.read_bytes()
    finally:
        await old.shutdown()
    replace = os.replace

    def fail_settings(source, dest):
        if dest == old.profile.settings_file:
            raise PermissionError
        replace(source, dest)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_settings)
        with pytest.raises(CoreError, match="settings.json") as error:
            make_core(paths, backend)
        assert isinstance(error.value.__cause__, PermissionError)
    assert old.profile.settings_file.read_bytes() == before
    core = make_core(paths, backend)
    try:
        _assert_isolated(core)
        assert (await core.bootstrap())["profile"]["migrated_credentials"]
        assert core.config.preferences()["address"] == "小晴"
        assert (await core.dynamic.run_once())["skipped"] == 1
        assert not backend.requests
        await _enable(core, "new-local", "old-ws")
    finally:
        await core.shutdown()
    core = make_core(paths, backend)
    try:
        assert core.config.endpoint("chat").api_key == "new-local"
        assert core.config.tts_consent()
        assert core.install_secrets.path.read_bytes() == key_data
    finally:
        await core.shutdown()


async def test_android_verification_retains_only_previous_result(tmp_path, resources_template, backend):
    phone = _phone(tmp_path, resources_template, backend)
    try:
        await _call(phone, "create_profile")
        await _call(phone, "save_one_key", api_key="local")
        assert (await _call(phone, "verify_model", purpose="chat"))["ok"]
        assert phone.core.config.endpoint("chat").verified
    finally:
        await phone.core.shutdown()
    phone = _phone(tmp_path, resources_template, backend)
    try:
        chat = (await phone.attach())["snapshot"]["models"]["purposes"]["chat"]
        assert chat["ready"] and not chat["verified"] and chat["verification_message"]
        assert len(backend.requests) == 1
    finally:
        await phone.core.shutdown()
