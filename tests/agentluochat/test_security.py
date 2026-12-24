from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import subprocess
import zipfile
from pathlib import Path

import pytest

import agentluo_lite.interaction.chat.timing as chat_module
from agentluo_lite.runtime.core import CoreError
from agentluo_lite.desktop.logging_setup import RedactingFormatter
from agentluo_lite.infrastructure.models.client import ModelError
from agentluo_lite.infrastructure.storage.archive import (
    ArchiveError,
    CHAT_SCHEMA_VERSION,
    LITE_BACKUP_FORMAT,
    LITE_BACKUP_VERSION,
    MEMORY_SCHEMA_VERSION,
    inspect_lite_backup,
    inspect_upstream_v2,
)
from tests.agentluochat.conftest import AutoPlayback, configure_one_key, make_core, wait_until


@pytest.mark.asyncio
async def test_tts_download_url_ssrf_guards(paths, backend) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.set_tts_consent(True)
        for bad_url in (
            "http://93.184.216.34/audio.wav",
            "https://127.0.0.1/audio.wav",
            "https://169.254.169.254/latest/meta-data/",
            "https://10.0.0.8/audio.wav",
            "https://[::1]/audio.wav",
            "file:///C:/Windows/win.ini",
        ):
            backend.tts_url = bad_url
            with pytest.raises(ModelError):
                await core.client.synthesize_tts("你好", b"RIFFxxxxWAVE", "audio/wav")
        assert backend.get_requests == []
        # 重定向到元数据地址：只请求第一跳，下一跳在校验时被拒绝，不访问内网
        backend.tts_url = "https://93.184.216.34/redirect-to-metadata"
        with pytest.raises(ModelError):
            await core.client.synthesize_tts("你好", b"RIFFxxxxWAVE", "audio/wav")
        assert backend.get_requests == ["https://93.184.216.34/redirect-to-metadata"]
        # HTTPS 跳转到公网音频地址可以成功下载
        backend.tts_url = "https://93.184.216.34/redirect-audio"
        blob = await core.client.synthesize_tts("你好", b"RIFFxxxxWAVE", "audio/wav")
        assert blob == backend.tts_audio
        assert backend.get_requests[-2:] == ["https://93.184.216.34/redirect-audio", "https://93.184.216.34/audio.wav"]
    finally:
        await core.shutdown()


def test_junction_rejected_in_directory_archive(tmp_path) -> None:
    if os.name != "nt":
        pytest.skip("Windows junction test")
    package = tmp_path / "package"
    package.mkdir()
    (package / "manifest.json").write_text("{}", encoding="utf-8")
    (package / "data.json").write_text("{}", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "leak.txt").write_text("secret", encoding="utf-8")
    link = package / "media"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
        capture_output=True, timeout=20,
    )
    if result.returncode != 0 or not link.exists():
        pytest.skip("当前环境无法创建 NTFS junction")
    try:
        with pytest.raises(ArchiveError):
            inspect_upstream_v2(package)
    finally:
        try:
            os.rmdir(link)
        except OSError:
            pass


def test_log_redacts_exception_tracebacks() -> None:
    formatter = RedactingFormatter("%(levelname)s %(message)s")
    try:
        raise RuntimeError("Bearer abcdefghijklmnop sk-supersecret123 api_key=another-secret")
    except RuntimeError:
        import sys

        record = logging.LogRecord("test", logging.ERROR, __file__, 1, "失败：sk-supersecret123", (), sys.exc_info())
    text = formatter.format(record)
    assert "sk-supersecret123" not in text
    assert "abcdefghijklmnop" not in text
    assert "another-secret" not in text
    assert "REDACTED" in text


@pytest.mark.asyncio
async def test_verification_message_redacted_and_backup_blocks_mutations(paths, backend, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.05)
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        # 远端错误回显类似密钥的片段也不会进入验证状态/settings.json
        core.config.set_verification("chat", False, "HTTP 401 Authorization: Bearer sk-leaked-abcdef123456")
        saved = json.loads(core.profile.settings_file.read_text(encoding="utf-8"))
        assert "sk-leaked-abcdef123456" not in json.dumps(saved, ensure_ascii=False)
        assert "REDACTED" in saved["verification"]["chat"]["message"]

        # 暂停期间写命令被拒绝
        core._paused = True
        for coro in (
            core.save_preferences({"address": "x"}),
            core.set_avatar(str(tmp_path / "none.png")),
            core.publish_post("paused"),
            core.clear_cache(),
        ):
            with pytest.raises(CoreError):
                await coro
        core._paused = False

        # 活跃回复期间拒绝备份，避免在写入中途快照造成不一致
        await core.set_tts_consent(True)
        playback = AutoPlayback(core, status=lambda event: None)
        backend.chat_responses.append("[欣喜]这是一段正在播放的回复内容。")
        await core.start()
        await core.send_text("开始")
        await wait_until(lambda: len(playback.plays) == 1)
        with pytest.raises(CoreError):
            await core.backup(str(tmp_path / "active.zip"))
        await core.stop_playback()
        await wait_until(lambda: core.chat._current is None)
    finally:
        await core.shutdown()


def _lite_zip(path: Path, members: dict[str, bytes], *, chat_schema: int = CHAT_SCHEMA_VERSION, memory_schema: int = MEMORY_SCHEMA_VERSION) -> Path:
    files = {name: hashlib.sha256(blob).hexdigest() for name, blob in members.items()}
    sizes = {name: len(blob) for name, blob in members.items()}
    manifest = {
        "format": LITE_BACKUP_FORMAT, "version": LITE_BACKUP_VERSION, "created_at": "2026-12-20T00:00:00+00:00",
        "profile_version": "pv", "chat_schema": chat_schema, "memory_schema": memory_schema,
        "files": files, "sizes": sizes,
    }
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
        for name, blob in members.items():
            archive.writestr(name, blob)
    return path


def _rewrite_lite_zip(source: Path, target: Path, replacements: dict[str, bytes], extra: dict[str, bytes] | None = None) -> Path:
    with zipfile.ZipFile(source) as archive:
        members = {name: archive.read(name) for name in archive.namelist() if name != "manifest.json"}
        manifest = json.loads(archive.read("manifest.json"))
    members.update(replacements)
    if extra:
        members.update(extra)
    manifest["files"] = {name: hashlib.sha256(blob).hexdigest() for name, blob in members.items()}
    manifest["sizes"] = {name: len(blob) for name, blob in members.items()}
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
        for name, blob in members.items():
            archive.writestr(name, blob)
    return target


@pytest.mark.asyncio
async def test_lite_backup_rejects_uninitialized_db_bad_settings_and_orphan_media(paths, backend, tmp_path) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        from PIL import Image

        avatar = tmp_path / "avatar.png"
        Image.new("RGB", (8, 8), (220, 120, 160)).save(avatar, format="PNG")
        await core.set_avatar(str(avatar))
        backup = tmp_path / "good.zip"
        await core.backup(str(backup))
        with zipfile.ZipFile(backup) as archive:
            raw_members = {name: archive.read(name) for name in archive.namelist() if name != "manifest.json"}
        settings = json.loads(raw_members["settings.json"])
        # 两个 0 字节库：外层清单哈希自洽也必须拒绝
        empty = _lite_zip(tmp_path / "empty-db.zip", {"chat.sqlite": b"", "memory.sqlite": b"", "settings.json": raw_members["settings.json"]})
        with pytest.raises(ArchiveError):
            inspect_lite_backup(empty)
        # settings.json 的参考音频引用必须来自白名单
        bad_settings = json.loads(json.dumps(settings))
        bad_settings["voice"]["default_reference"] = "../../outside"
        bad_ref = _rewrite_lite_zip(backup, tmp_path / "bad-ref.zip", {"settings.json": json.dumps(bad_settings, ensure_ascii=False).encode("utf-8")})
        with pytest.raises(ArchiveError):
            inspect_lite_backup(bad_ref)
        # settings 中禁止夹带密钥字段
        bad_secret = json.loads(json.dumps(settings))
        bad_secret["models"]["chat"]["api_key"] = "sk-hidden"
        secret_zip = _rewrite_lite_zip(backup, tmp_path / "bad-secret.zip", {"settings.json": json.dumps(bad_secret, ensure_ascii=False).encode("utf-8")})
        with pytest.raises(ArchiveError):
            inspect_lite_backup(secret_zip)
        # 备份内出现未引用媒体文件
        orphan = _rewrite_lite_zip(backup, tmp_path / "orphan.zip", {}, extra={"media/evil/file.bin": b"hidden"})
        with pytest.raises(ArchiveError):
            inspect_lite_backup(orphan)
        # 媒体表中两条记录指向同一原件路径也必须拒绝（影响后续备份/删除的一致性）
        db_copy = tmp_path / "chat-copy.sqlite"
        db_copy.write_bytes(raw_members["chat.sqlite"])
        con = sqlite3.connect(str(db_copy))
        try:
            con.execute(
                "INSERT INTO media(id,kind,mime_type,rel_path,sha256,size_bytes,width,height,duration_ms,original_name,status,created_at) "
                "SELECT 'dup-media-id',kind,mime_type,rel_path,sha256,size_bytes,width,height,duration_ms,original_name,status,created_at "
                "FROM media WHERE status='available' LIMIT 1"
            )
            con.commit()
        finally:
            con.close()
        dup_media = _rewrite_lite_zip(backup, tmp_path / "dup-media.zip", {"chat.sqlite": db_copy.read_bytes()})
        with pytest.raises(ArchiveError):
            inspect_lite_backup(dup_media)
        # 未初始化/损坏原件仍在预览阶段被拒绝，原档案不受影响
        with pytest.raises(ArchiveError):
            await core.preview_archive("lite", str(empty))
        assert core.paths.active_version() == core.profile.version
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_bailian_signed_audio_download_upgrades_only_result_host(paths, backend, monkeypatch):
    import socket

    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.set_tts_consent(True)
        monkeypatch.setattr(socket, "getaddrinfo", lambda *args: [(0, 0, 0, "", ("93.184.216.34", 443))])
        host = "dashscope-result-bj.oss-cn-beijing.aliyuncs.com"
        backend.tts_url = f"http://{host}/audio.wav?signature=x%2By%3D"
        assert await core.client.synthesize_tts("你好", b"RIFFxxxxWAVE", "audio/wav") == backend.tts_audio
        assert backend.get_requests == [f"https://{host}/audio.wav?signature=x%2By%3D"]
        backend.tts_url = f"http://{host}.example.org/audio.wav"
        with pytest.raises(ModelError):
            await core.client.synthesize_tts("你好", b"RIFFxxxxWAVE", "audio/wav")
        assert len(backend.get_requests) == 1
    finally:
        await core.shutdown()
