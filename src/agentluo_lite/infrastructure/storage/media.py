from __future__ import annotations

import base64
import hashlib
import io
import os
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from agentluo_lite.infrastructure.platform.paths import ProfilePaths
from agentluo_lite.infrastructure.timeutil import now_iso
from agentluo_lite.infrastructure.storage.chat_db import ChatDB

IMAGE_FORMATS = {"PNG": ("image/png", "png"), "JPEG": ("image/jpeg", "jpg"), "WEBP": ("image/webp", "webp"), "GIF": ("image/gif", "gif"), "BMP": ("image/bmp", "bmp")}


class MediaError(ValueError):
    pass


class MediaStore:
    """档案内媒体原件：原图不压缩入档，模型使用单独生成的副本。"""

    def __init__(self, profile: ProfilePaths, db: ChatDB) -> None:
        self.profile = profile
        self.db = db
        self.media_dir = profile.media_dir
        self.media_dir.mkdir(parents=True, exist_ok=True)

    def _abs(self, rel_path: str) -> Path:
        target = (self.profile.directory / rel_path).resolve()
        root = self.profile.directory.resolve()
        if not str(target).startswith(str(root) + os.sep) and target != root:
            raise MediaError("媒体路径越界")
        return target

    def _insert(self, *, kind: str, mime: str, data: bytes, ext: str, width: int | None = None, height: int | None = None, duration_ms: int | None = None, original_name: str | None = None, subdir: str | None = None) -> dict[str, Any]:
        media_id = str(uuid.uuid4())
        folder_rel = Path("media") / (subdir or media_id)
        folder = self.profile.directory / folder_rel
        folder.mkdir(parents=True, exist_ok=True)
        filename = f"{media_id}.{ext}" if subdir else f"original.{ext}"
        target = folder / filename
        target.write_bytes(data)
        rel_path = str((folder_rel / filename).as_posix())
        record = {
            "id": media_id,
            "kind": kind,
            "mime_type": mime,
            "rel_path": rel_path,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size_bytes": len(data),
            "width": width,
            "height": height,
            "duration_ms": duration_ms,
            "original_name": (original_name or "")[:200] or None,
            "status": "available",
            "created_at": now_iso(),
        }
        self.db.insert("media", record)
        return self.view(media_id) or {}

    def view(self, media_id: str) -> dict[str, Any] | None:
        row = self.db.query_one("SELECT * FROM media WHERE id=?", (media_id,))
        if row is None:
            return None
        if not row.get("rel_path"):
            return {
                "id": row["id"], "kind": row["kind"], "mime_type": row["mime_type"], "rel_path": "",
                "path": "", "url": "", "sha256": row["sha256"], "size_bytes": row["size_bytes"],
                "width": row["width"], "height": row["height"], "duration_ms": row["duration_ms"],
                "original_name": row["original_name"], "available": False, "status": row["status"],
                "created_at": row["created_at"],
            }
        try:
            path = self._abs(row["rel_path"])
            available = path.is_file() and row["status"] == "available"
        except MediaError:
            available = False
        return {
            "id": row["id"],
            "kind": row["kind"],
            "mime_type": row["mime_type"],
            "rel_path": row["rel_path"],
            "path": str(self._abs(row["rel_path"])),
            "url": self._abs(row["rel_path"]).resolve().as_uri() if available else "",
            "sha256": row["sha256"],
            "size_bytes": row["size_bytes"],
            "width": row["width"],
            "height": row["height"],
            "duration_ms": row["duration_ms"],
            "original_name": row["original_name"],
            "available": available,
            "status": row["status"],
            "created_at": row["created_at"],
        }

    def row(self, media_id: str) -> dict[str, Any] | None:
        return self.db.query_one("SELECT * FROM media WHERE id=?", (media_id,))

    def read_bytes(self, media_id: str) -> bytes:
        row = self.row(media_id)
        if row is None:
            raise MediaError("媒体不存在")
        path = self._abs(row["rel_path"])
        if not path.is_file():
            raise MediaError("媒体原件缺失")
        return path.read_bytes()

    def save_image_original(self, data: bytes, original_name: str | None = None, *, kind: str = "image") -> dict[str, Any]:
        if not data:
            raise MediaError("图片数据为空")
        if len(data) > 30 * 1024 * 1024:
            raise MediaError("图片文件过大（超过 30MB）")
        try:
            with Image.open(io.BytesIO(data)) as probe:
                probe.verify()
            with Image.open(io.BytesIO(data)) as source:
                # 转置产生的副本不保留 format，先记下原格式。
                fmt = (source.format or "").upper()
                image = ImageOps.exif_transpose(source)
        except Exception as exc:  # noqa: BLE001
            raise MediaError("无法识别的图片文件") from exc
        # Pillow 的内存副本退出自身上下文时不会释放像素，编码失败也应显式关闭。
        with closing(image):
            width, height = image.size
            if fmt not in IMAGE_FORMATS:
                with io.BytesIO() as buffer:
                    try:
                        image.save(buffer, format="PNG")
                    except (OSError, ValueError) as exc:
                        raise MediaError("无法将图片转换为 PNG，请改用其他图片格式") from exc
                    data = buffer.getvalue()
        mime, ext = IMAGE_FORMATS.get(fmt, ("image/png", "png"))
        subdir = "avatars" if kind == "avatar" else None
        return self._insert(kind=kind, mime=mime, data=data, ext=ext, width=width, height=height, original_name=original_name, subdir=subdir)

    def save_audio(self, data: bytes, *, mime: str = "audio/wav", ext: str = "wav", duration_ms: int | None = None, original_name: str | None = None, kind: str = "audio") -> dict[str, Any]:
        if not data:
            raise MediaError("音频数据为空")
        return self._insert(kind=kind, mime=mime, data=data, ext=ext, duration_ms=duration_ms, original_name=original_name)

    def save_file(self, data: bytes, *, kind: str, mime: str, ext: str, original_name: str | None = None) -> dict[str, Any]:
        if not data:
            raise MediaError("文件为空")
        return self._insert(kind=kind, mime=mime, data=data, ext=ext, original_name=original_name)

    def image_data_url_for_model(self, media_id: str, *, max_bytes: int = 6 * 1024 * 1024, max_side: int = 2048) -> str:
        """生成模型用的压缩副本（不修改原件）。"""
        raw = self.read_bytes(media_id)
        try:
            image = ImageOps.exif_transpose(Image.open(io.BytesIO(raw)))
            if image.mode not in ("RGB", "RGBA", "L"):
                image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
            if max(image.size) > max_side:
                image.thumbnail((max_side, max_side))
            buffer = io.BytesIO()
            if image.mode == "RGBA":
                image.save(buffer, format="PNG")
                mime = "image/png"
            else:
                image.convert("RGB").save(buffer, format="JPEG", quality=88)
                mime = "image/jpeg"
            payload = buffer.getvalue()
            if len(payload) > max_bytes:
                buffer = io.BytesIO()
                image.convert("RGB").save(buffer, format="JPEG", quality=70)
                payload = buffer.getvalue()
                mime = "image/jpeg"
            return f"data:{mime};base64,{base64.b64encode(payload).decode('ascii')}"
        except Exception as exc:  # noqa: BLE001
            raise MediaError("图片无法处理") from exc

    def as_data_url(self, media_id: str) -> str:
        row = self.row(media_id)
        if row is None:
            raise MediaError("媒体不存在")
        return f"data:{row['mime_type']};base64,{base64.b64encode(self.read_bytes(media_id)).decode('ascii')}"

    def remove_old_avatar(self, media_id: str) -> bool:
        """旧包里头像设置可能指向聊天原图，重置时只移除独占的头像。"""
        row = self.row(media_id)
        if not row or row["kind"] != "avatar":
            return False
        if self.db.query_one("SELECT 1 FROM messages WHERE media_id=? LIMIT 1", (media_id,)):
            return False
        return self.delete(media_id)

    def delete(self, media_id: str) -> bool:
        row = self.row(media_id)
        if row is None:
            return False
        self.db.execute("DELETE FROM media WHERE id=?", (media_id,))
        try:
            path = self._abs(row["rel_path"])
            if path.is_file():
                path.unlink()
            parent = path.parent
            if parent != self.media_dir and parent.parent == self.media_dir and parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
        except Exception:  # noqa: BLE001
            pass
        return True
