from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest
from PIL import Image, ImageOps

from agentluo_lite.runtime.core import CoreError
from agentluo_lite.infrastructure.storage.media import MediaError
from tests.agentluochat.conftest import configure_one_key, make_core, wait_until


@pytest.mark.asyncio
async def test_set_avatar_crop_validates_and_replaces_old_only_on_success(paths, backend, tmp_path) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        old_source = tmp_path / "old.png"
        Image.new("RGB", (20, 20), (10, 20, 30)).save(old_source, format="PNG")
        await core.set_avatar(str(old_source))
        old_id = core.settings_store.get("ui.avatar_media_id")
        old_file = Path(core.media.view(old_id)["path"])
        assert old_file.is_file()

        source = tmp_path / "source.png"
        image = Image.new("RGB", (40, 30), (0, 0, 0))
        for x in range(5, 15):
            for y in range(4, 14):
                image.putpixel((x, y), ((x * 10) % 256, (y * 10) % 256, 200))
        image.save(source, format="PNG")
        media_count = core.chat_db.scalar("SELECT COUNT(*) FROM media")
        too_big = tmp_path / "too_big.png"
        with open(too_big, "wb") as handle:
            handle.truncate(30 * 1024 * 1024 + 1)
        with pytest.raises(MediaError):
            await core.set_avatar(str(too_big))
        assert core.settings_store.get("ui.avatar_media_id") == old_id
        assert core.chat_db.scalar("SELECT COUNT(*) FROM media") == media_count
        invalid_crops = [
            {"x": True, "y": 4, "size": 10},
            {"x": 5, "y": 4, "size": True},
            {"x": 5.0, "y": 4, "size": 10},
            {"x": "5", "y": 4, "size": 10},
            {"x": 5, "y": 4},
            {"x": 5, "y": 4, "size": 10, "extra": 1},
            {"x": 5, "y": 4, "size": 0},
            {"x": 5, "y": 4, "size": -4},
            {"x": -1, "y": 4, "size": 10},
            {"x": 5, "y": -1, "size": 10},
            {"x": 35, "y": 4, "size": 10},
            {"x": 5, "y": 25, "size": 10},
            {"x": 40, "y": 0, "size": 1},
            "not-a-dict",
        ]
        for bad in invalid_crops:
            with pytest.raises(MediaError):
                await core.set_avatar(str(source), bad)
            assert core.settings_store.get("ui.avatar_media_id") == old_id
            assert core.chat_db.scalar("SELECT COUNT(*) FROM media") == media_count
            assert old_file.is_file()

        info = await core.set_avatar(str(source), {"x": 5, "y": 4, "size": 10})
        assert info["configured"] is True
        new_id = core.settings_store.get("ui.avatar_media_id")
        assert new_id != old_id
        record = core.media.view(new_id)
        assert record["mime_type"] == "image/png" and record["width"] == 10 and record["height"] == 10
        with Image.open(record["path"]) as out:
            assert out.format == "PNG" and out.size == (10, 10)
            assert out.convert("RGB").getpixel((0, 0)) == (50, 40, 200)
            assert out.convert("RGB").getpixel((9, 9)) == (140, 130, 200)
        assert core.media.view(old_id) is None
        assert not old_file.exists()
        assert core.chat_db.scalar("SELECT COUNT(*) FROM media") == media_count
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_set_avatar_crop_uses_exif_transposed_coordinates(paths, backend, tmp_path) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        raw = Image.new("RGB", (40, 20), (0, 0, 0))
        for x in range(40):
            for y in range(20):
                raw.putpixel((x, y), (220, 30, 30) if x < 20 else (30, 30, 220))
        source = tmp_path / "exif.jpg"
        exif = Image.Exif()
        exif[0x0112] = 6
        raw.save(source, format="JPEG", quality=98, exif=exif)
        with Image.open(source) as im:
            expected = ImageOps.exif_transpose(im).convert("RGB")
        assert expected.size == (20, 40)

        info = await core.set_avatar(str(source), {"x": 12, "y": 30, "size": 8})
        assert info["configured"] is True
        record = core.media.view(core.settings_store.get("ui.avatar_media_id"))
        with Image.open(record["path"]) as out:
            assert out.format == "PNG" and out.size == (8, 8)
            got = out.convert("RGB").getpixel((4, 4))
            want = expected.getpixel((16, 34))
            assert all(abs(a - b) <= 30 for a, b in zip(got, want))

        old_id = core.settings_store.get("ui.avatar_media_id")
        media_count = core.chat_db.scalar("SELECT COUNT(*) FROM media")
        # 该裁剪在原始 40 宽内合法，但 EXIF 转置后仅 20 宽，必须拒绝
        with pytest.raises(MediaError):
            await core.set_avatar(str(source), {"x": 15, "y": 0, "size": 10})
        with pytest.raises(MediaError):
            await core.set_avatar(str(source), {"x": 0, "y": 35, "size": 10})
        assert core.settings_store.get("ui.avatar_media_id") == old_id
        assert core.chat_db.scalar("SELECT COUNT(*) FROM media") == media_count
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_set_avatar_without_crop_preserves_legacy_save_behavior(paths, backend, tmp_path) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        source = tmp_path / "photo.jpg"
        Image.new("RGB", (24, 16), (200, 100, 50)).save(source, format="JPEG", quality=90)
        raw = source.read_bytes()
        # 旧接口等价路径：原始字节直接交给 MediaStore.save_image_original，不预先裁剪/转码
        legacy = core.media.save_image_original(raw, source.name, kind="avatar")
        legacy_bytes = Path(legacy["path"]).read_bytes()
        core.media.delete(legacy["id"])
        await core.set_avatar(str(source))
        record = core.media.view(core.settings_store.get("ui.avatar_media_id"))
        assert Path(record["path"]).read_bytes() == legacy_bytes
        assert record["mime_type"] == legacy["mime_type"]
        assert record["width"] == legacy["width"] == 24 and record["height"] == legacy["height"] == 16
        await core.set_avatar(str(source), crop=None)
        record2 = core.media.view(core.settings_store.get("ui.avatar_media_id"))
        assert Path(record2["path"]).read_bytes() == legacy_bytes
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_set_avatar_pause_and_cancellation_roll_back_new_media(paths, backend, tmp_path) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        old_source = tmp_path / "old.png"
        Image.new("RGB", (12, 12), (1, 2, 3)).save(old_source, format="PNG")
        await core.set_avatar(str(old_source))
        old_id = core.settings_store.get("ui.avatar_media_id")
        old_file = Path(core.media.view(old_id)["path"])
        new_source = tmp_path / "new.png"
        Image.new("RGB", (30, 30), (90, 80, 70)).save(new_source, format="PNG")
        media_before = core.chat_db.scalar("SELECT COUNT(*) FROM media")
        entered = threading.Event()
        release = threading.Event()
        original_save = core.media.save_image_original

        def slow_save(*args, **kwargs):
            record = original_save(*args, **kwargs)
            entered.set()
            assert release.wait(5)
            return record

        core.media.save_image_original = slow_save
        task = asyncio.create_task(core.set_avatar(str(new_source), {"x": 2, "y": 2, "size": 10}))
        await wait_until(entered.is_set, timeout=3)
        core._paused = True
        release.set()
        with pytest.raises(CoreError):
            await asyncio.wait_for(task, timeout=3)
        core._paused = False
        assert core.settings_store.get("ui.avatar_media_id") == old_id
        assert old_file.is_file()
        assert core.chat_db.scalar("SELECT COUNT(*) FROM media") == media_before

        entered.clear()
        release.clear()
        task2 = asyncio.create_task(core.set_avatar(str(new_source), {"x": 2, "y": 2, "size": 10}))
        await wait_until(entered.is_set, timeout=3)
        task2.cancel()
        await asyncio.sleep(0.1)
        assert not task2.done(), "取消时必须等待媒体写入线程结算"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task2, timeout=3)
        assert core.settings_store.get("ui.avatar_media_id") == old_id
        assert old_file.is_file()
        assert core.chat_db.scalar("SELECT COUNT(*) FROM media") == media_before

        core.media.save_image_original = original_save
        info = await core.set_avatar(str(new_source), {"x": 2, "y": 2, "size": 10})
        assert info["configured"] is True
        assert core.settings_store.get("ui.avatar_media_id") != old_id
    finally:
        release.set()
        core._paused = False
        await core.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,replace", [("image", False), ("avatar", True)])
async def test_restored_avatar_reference_cannot_delete_chat_original(paths, backend, tmp_path, kind, replace):
    core = make_core(paths, backend)
    try:
        photo = tmp_path / "shared.png"
        Image.new("RGB", (12, 12), "blue").save(photo)
        data = photo.read_bytes()
        media_id = core.media.save_image_original(data, photo.name, kind=kind)["id"]
        core.chat_db.add_message(id="shared", kind="image", role="user", media_id=media_id, status="displayed")
        core.settings_store.update({"ui": {"avatar_media_id": media_id}})
        backup = await core.backup(str(tmp_path / "shared.zip"))
        preview = await core.preview_archive("lite", backup["path"])
        await core.commit_archive(preview["preview_id"], confirm_replace=True)
        if replace:
            await core.set_avatar(str(photo))
        else:
            await core.reset_avatar()
        assert core.settings_store.get("ui.avatar_media_id") != media_id
        assert core.media.read_bytes(core.chat_db.get_message("shared")["media_id"]) == data
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_cropped_avatar_backup_restore_roundtrip(paths, backend, tmp_path) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        source = tmp_path / "src.png"
        image = Image.new("RGB", (32, 32), (0, 0, 0))
        for x in range(32):
            for y in range(32):
                image.putpixel((x, y), ((x * 7) % 256, (y * 5) % 256, 128))
        image.save(source, format="PNG")
        await core.set_avatar(str(source), {"x": 4, "y": 6, "size": 12})
        saved_id = core.settings_store.get("ui.avatar_media_id")
        saved_bytes = Path(core.media.view(saved_id)["path"]).read_bytes()
        backup = await core.backup(str(tmp_path / "avatar-backup.zip"))
        await core.set_avatar(str(source), {"x": 0, "y": 0, "size": 8})
        preview = await core.preview_archive("lite", backup["path"])
        result = await core.commit_archive(preview["preview_id"], confirm_replace=True)
        assert result["committed"] is True
        assert core.avatar_info()["configured"] is True
        restored_id = core.settings_store.get("ui.avatar_media_id")
        restored_path = Path(core.media.view(restored_id)["path"])
        assert restored_path.read_bytes() == saved_bytes
        with Image.open(restored_path) as out:
            assert out.format == "PNG" and out.size == (12, 12)
        assert (await core.memory_status())["state"] != "building"
        assert core._paused is False
    finally:
        await core.shutdown()
