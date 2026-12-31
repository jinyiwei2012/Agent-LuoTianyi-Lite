"""Lite 原件校验、跨端大档案和失败保留原备份。"""
from __future__ import annotations

import base64
import hashlib
import io
import tempfile
import zipfile
from pathlib import Path

import pytest
from PIL import Image, PngImagePlugin

from agentluo_lite.infrastructure.platform.paths import InstallPaths, ProfilePaths
from agentluo_lite.infrastructure.storage import archive_support
from agentluo_lite.infrastructure.storage.archive import ArchiveError, inspect_lite_backup, restore_lite_backup_into_profile
from agentluo_lite.infrastructure.storage.media import MediaError
from tests.agentluochat.conftest import make_core
from tests.agentluochat.test_archive import make_v2_payload, package_v2
from tests.agentluochat.test_mobile_migration import _call, _phone, _pick
from tests.agentluochat.test_security import _rewrite_lite_zip


def _images():
    image = Image.new("RGB", (13, 9), "red")
    jpeg = io.BytesIO()
    orientation = Image.Exif()
    orientation[274] = 6
    image.save(jpeg, format="JPEG", exif=orientation)
    yield jpeg.getvalue(), "image/jpeg", (9, 13)
    png = io.BytesIO()
    info = PngImagePlugin.PngInfo()
    info.add_text("Description", "保留这段原始元数据")
    image.save(png, format="PNG", pnginfo=info)
    yield png.getvalue(), "image/png", (13, 9)
    gif = io.BytesIO()
    image.save(gif, format="GIF", save_all=True, append_images=[Image.new("RGB", image.size, "blue")])
    yield gif.getvalue(), "image/gif", (13, 9)


@pytest.mark.asyncio
async def test_original_bytes_survive_model_copy_backup_and_restore(paths, backend, tmp_path):
    core = make_core(paths, backend)
    try:
        originals = {}
        for data, mime, dimensions in _images():
            saved = core.media.save_image_original(data)
            originals[saved["id"]] = data
            assert saved["mime_type"] == mime
            assert saved["sha256"] == hashlib.sha256(data).hexdigest()
            assert (saved["width"], saved["height"]) == dimensions
            url = core.media.image_data_url_for_model(saved["id"])
            with Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))) as copy:
                assert copy.size == dimensions
            assert core.media.read_bytes(saved["id"]) == data
        backup = await core.backup(str(tmp_path / "images.zip"))
        preview = await core.preview_archive("lite", backup["path"])
        await core.commit_archive(preview["preview_id"], confirm_replace=True)
        for media_id, data in originals.items():
            assert core.media.read_bytes(media_id) == data
        assert not backend.requests
    finally:
        await core.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt, mode", [("PPM", "RGB"), ("TIFF", "RGB"), ("TIFF", "F")])
async def test_png_conversion_releases_pixels_even_on_encoding_failure(paths, backend, monkeypatch, fmt, mode):
    source = io.BytesIO()
    Image.new(mode, (13, 9)).save(source, format=fmt)
    encoded = []
    save = Image.Image.save

    def observe_save(image, *args, **kwargs):
        encoded.append(image)  # 持有副本，确保像素释放不依赖垃圾回收。
        return save(image, *args, **kwargs)

    core = make_core(paths, backend)
    try:
        monkeypatch.setattr(Image.Image, "save", observe_save)
        if mode == "F":  # 浮点 TIFF 可解码，但 PNG 不支持浮点像素。
            with pytest.raises(MediaError, match="PNG"):
                core.media.save_image_original(source.getvalue())
            assert core.chat_db.scalar("SELECT count(*) FROM media") == 0
        else:
            saved = core.media.save_image_original(source.getvalue())
            assert saved["mime_type"] == "image/png"
            with Image.open(io.BytesIO(core.media.read_bytes(saved["id"]))) as result:
                assert result.format == "PNG" and result.size == (13, 9)
        with pytest.raises(ValueError, match="closed"):
            encoded[0].getpixel((0, 0))
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_media_must_match_database_even_when_archive_manifest_matches(paths, backend, tmp_path):
    core = make_core(paths, backend)
    target = tmp_path / "good.zip"
    try:
        original, _, _ = next(_images())
        saved = core.media.save_image_original(original)
        await core.backup(str(target))
        good = target.read_bytes()
        for changed in (b"BADIMG", bytes(len(original))):
            Path(saved["path"]).write_bytes(changed)
            with pytest.raises(ArchiveError, match="媒体原件"):
                await core.backup(str(target))
            assert target.read_bytes() == good
            rewritten = _rewrite_lite_zip(target, tmp_path / "bad.zip", {saved["rel_path"]: changed})
            with pytest.raises(ArchiveError, match="媒体原件"):
                await core.preview_archive("lite", str(rewritten))
        Path(saved["path"]).write_bytes(original)
        assert core.media.row(saved["id"])["sha256"] == hashlib.sha256(original).hexdigest()
        core.chat_db.execute("UPDATE media SET size_bytes=size_bytes+1 WHERE id=?", (saved["id"],))
        with pytest.raises(ArchiveError, match="媒体原件"):
            await core.backup(str(target))
        assert target.read_bytes() == good
        assert not backend.requests
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_large_import_and_both_sqlite_snapshots_round_trip_through_phone(paths, backend, resources_template, tmp_path):
    # 2000 字节文本同时写入 content 和 model_content。原包不到 64 MiB，聊天库会越过旧上限。
    payload, files = make_v2_payload()
    sample = payload["conversations"][0]
    content = "x" * 2000
    payload["conversations"].extend(dict(sample, uuid=f"bulk-{i}", content=content) for i in range(18000))
    upstream = package_v2(tmp_path / "upstream.zip", payload, files)
    with zipfile.ZipFile(upstream) as archive:
        assert archive.getinfo("data.json").file_size < 64 * 1024**2
    pc = make_core(paths, backend)
    source = tmp_path / "large.zip"
    try:
        preview = await pc.preview_archive("upstream", str(upstream))
        await pc.commit_archive(preview["preview_id"])
        # 记忆原文和分块也能独立越过普通成员的上限。
        text = "m" * 1024**2
        for i in range(33):
            item = dict(source_type="manual", source_id=f"long-{i}", content=text, history_only=True)
            pc.memory_db.write_item(item, [text], str.split)
        await pc.backup(str(source))
        with zipfile.ZipFile(source) as archive:
            for name in ("chat.sqlite", "memory.sqlite"):
                assert archive.getinfo(name).file_size > 64 * 1024**2
    finally:
        await pc.shutdown()

    phone = _phone(tmp_path, resources_template, backend)
    try:
        preview = await _call(phone, "preview_archive", kind="lite", file=_pick(phone, source))
        await _call(phone, "commit_archive", preview_id=preview["preview_id"], confirm_replace=True)
        exported = await _call(phone, "backup")
        returned = phone.device.filePath(exported["export"])
    finally:
        await phone.core.shutdown()

    pc = make_core(paths, backend)
    try:
        preview = await pc.preview_archive("lite", returned)
        await pc.commit_archive(preview["preview_id"], confirm_replace=True)
    finally:
        await pc.shutdown()
    reopened = make_core(paths, backend)
    try:
        assert reopened.chat_db.scalar("SELECT content FROM messages WHERE id='bulk-17999'") == content
        assert reopened.memory_db.scalar("SELECT content FROM memory_items WHERE source_id='long-32'") == text
        assert not backend.requests
    finally:
        await reopened.shutdown()


@pytest.mark.asyncio
async def test_only_lite_root_databases_get_the_larger_limit(paths, backend, tmp_path, monkeypatch):
    core = make_core(paths, backend)
    target = tmp_path / "limited.zip"
    try:
        await core.backup(str(target))
        original = target.read_bytes()
        monkeypatch.setattr(archive_support, "MAX_ENTRY_BYTES", 8192)
        inspect_lite_backup(target)
        for name in ("media/chat.sqlite", "media/memory.sqlite", "data.json"):
            changed = _rewrite_lite_zip(target, tmp_path / "extra.zip", {name: bytes(8193)})
            with pytest.raises(ArchiveError, match="64 MiB"):
                inspect_lite_backup(changed)
        payload, files = make_v2_payload()
        for name in ("chat.sqlite", "memory.sqlite"):
            upstream = package_v2(tmp_path / "upstream.zip", payload, {**files, name: bytes(8193)})
            with pytest.raises(ArchiveError, match="64 MiB"):
                await core.preview_archive("upstream", str(upstream))
        monkeypatch.setattr(archive_support, "MAX_LITE_DB_BYTES", 8192)
        with pytest.raises(ArchiveError, match="1 GiB"):
            await core.backup(str(target))
        assert target.read_bytes() == original
        with pytest.raises(ArchiveError, match="1 GiB"):
            await core.preview_archive("lite", str(target))
    finally:
        await core.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["normal #1", "normal %20 test"])
async def test_backup_with_uri_characters_in_install_and_temp_paths(name, tmp_path, backend, resources_template, monkeypatch):
    root = tmp_path / name
    scratch = root / "临时文件"
    scratch.mkdir(parents=True)
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    core = make_core(InstallPaths(root, resources=resources_template), backend)
    try:
        original, _, _ = next(_images())
        saved = core.media.save_image_original(original)
        await core.save_preferences({"address": "原档"})
        target = root / "资料.zip"
        await core.backup(str(target))
        await core.save_preferences({"address": "临时改动"})
        preview = await core.preview_archive("lite", str(target))
        await core.commit_archive(preview["preview_id"], confirm_replace=True)
        assert core.config.preferences()["address"] == "原档"
        assert core.media.read_bytes(saved["id"]) == original
        assert not backend.requests
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_lite_preview_counts_old_placeholders_and_newly_missing_files(paths, backend, tmp_path, resources_template):
    desktop = make_core(paths, backend)
    backup = tmp_path / "with-missing.zip"
    try:
        upstream = package_v2(tmp_path / "upstream.zip", *make_v2_payload())
        imported = await desktop.preview_archive("upstream", str(upstream))
        assert imported["media_missing"] == 1
        await desktop.commit_archive(imported["preview_id"])
        Path(desktop.media.view("media-img")["path"]).unlink()
        await desktop.backup(str(backup))
        preview = await desktop.preview_archive("lite", str(backup))
        assert preview["counts"]["media"] == 3 and preview["media_missing"] == 2
        # 导出只修改快照，不能回写当前档案。
        assert desktop.media.row("media-img")["status"] == "available"
    finally:
        await desktop.shutdown()

    session = _phone(tmp_path, resources_template, backend)
    try:
        preview = await _call(session, "preview_archive", kind="lite", file=_pick(session, backup))
        assert preview["counts"]["media"] == 3 and preview["media_missing"] == 2
        await _call(session, "commit_archive", preview_id=preview["preview_id"], confirm_replace=True)
        db = session.core.chat_db
        assert db.scalar("SELECT COUNT(*) FROM media WHERE status='missing'") == preview["media_missing"]
        assert session.core.media.view("media-aud")["available"]
        assert not backend.requests
    finally:
        await session.core.shutdown()


@pytest.mark.asyncio
async def test_restore_rechecks_the_actual_package_after_inspection(paths, backend, tmp_path):
    # 写入器按块重读源包时，必须拒绝切换为另一份同样有效、但用户未预览过的备份。
    core = make_core(paths, backend)
    source = tmp_path / "change.zip"
    try:
        await core.backup(str(source))
        inspected = inspect_lite_backup(source)
        await core.save_preferences({"address": "另一份备份"})
        await core.backup(str(source))
        candidate = ProfilePaths(version="candidate", directory=tmp_path / "candidate")
        with pytest.raises(ArchiveError, match="重新预览"):
            restore_lite_backup_into_profile(inspected, candidate)
        assert not list(candidate.directory.iterdir())
        assert core.config.preferences()["address"] == "另一份备份"
    finally:
        await core.shutdown()
