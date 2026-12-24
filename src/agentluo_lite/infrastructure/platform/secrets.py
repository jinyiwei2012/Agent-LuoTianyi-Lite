from __future__ import annotations

import base64
import ctypes
import json
import os
import secrets
from pathlib import Path
from typing import Any

from agentluo_lite.infrastructure.timeutil import now_iso


class SecretError(RuntimeError):
    pass


class SecretBindingError(SecretError):
    """保存的密钥绑定的服务地址与当前地址不一致。"""


class SecretDecryptError(SecretError):
    """密钥无法用当前 Windows 用户解密（换机/换用户）。"""


if os.name == "nt":
    from ctypes import wintypes

    class _DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob), wintypes.LPCWSTR, ctypes.POINTER(_DataBlob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(_DataBlob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p
    _CRYPTPROTECT_UI_FORBIDDEN = 0x1

    def _blob(data: bytes) -> tuple[_DataBlob, Any]:
        buffer = ctypes.create_string_buffer(data, len(data))
        return _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer

    def dpapi_protect(data: bytes, *, entropy: bytes = b"agentluo-chat-lite") -> bytes:
        in_blob, _keep = _blob(data)
        ent_blob, _ent_keep = _blob(entropy)
        out_blob = _DataBlob()
        ok = _crypt32.CryptProtectData(
            ctypes.byref(in_blob), "AgentluoChat-Lite", ctypes.byref(ent_blob), None, None,
            _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out_blob),
        )
        if not ok:
            raise SecretError(f"DPAPI 加密失败（错误码 {ctypes.get_last_error()}）")
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            _kernel32.LocalFree(out_blob.pbData)

    def dpapi_unprotect(data: bytes, *, entropy: bytes = b"agentluo-chat-lite") -> bytes:
        in_blob, _keep = _blob(data)
        ent_blob, _ent_keep = _blob(entropy)
        out_blob = _DataBlob()
        ok = _crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, ctypes.byref(ent_blob), None, None,
            _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out_blob),
        )
        if not ok:
            raise SecretDecryptError(f"密钥无法解密（错误码 {ctypes.get_last_error()}），请重新填写")
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            _kernel32.LocalFree(out_blob.pbData)

else:  # 移动端显式注入平台密钥保护器
    def dpapi_protect(data: bytes, *, entropy: bytes = b"agentluo-chat-lite") -> bytes:
        raise SecretError("当前平台不支持 Windows DPAPI")

    def dpapi_unprotect(data: bytes, *, entropy: bytes = b"agentluo-chat-lite") -> bytes:
        raise SecretDecryptError("当前平台不支持 Windows DPAPI")


def normalize_url(value: str | None) -> str:
    return str(value or "").strip().rstrip("/")


class SecretStore:
    """DPAPI 保护的密钥，每条绑定服务地址；单独存放在 data/secrets/，不进入备份。"""

    def __init__(self, directory: Path, *, protector=None) -> None:
        self._protector = protector
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "secrets.json"
        self._data: dict[str, Any] = {}
        self._unreadable = False
        self._missing = False
        self._load()

    def for_profile(self, version: str) -> "SecretStore":
        return SecretStore(self.directory / version, protector=self._protector)

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or any(not isinstance(entry, dict) for entry in raw.values()):
                raise ValueError("密钥文件格式错误")
            self._data = raw
        except FileNotFoundError:
            self._missing = True
            return
        except (OSError, ValueError):
            # 离线功能仍然可用，禁止后续操作用空字典覆盖已有密钥。
            self._unreadable = True

    def _require_readable(self) -> None:
        if self._unreadable:
            raise SecretDecryptError("无法读取密钥文件，已禁止覆盖。请检查文件和权限后重启")

    def _save(self, data: dict[str, Any]) -> None:
        self._require_readable()
        if self._missing:
            try:
                self.path.lstat()
            except FileNotFoundError:
                pass
            else:
                self._unreadable = True
                raise SecretError("密钥文件已在外部恢复，请重启后再保存")
        self.directory.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp-" + secrets.token_hex(4))
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
            self._data = data
            self._missing = False
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def save(self, purpose: str, api_key: str, base_url: str) -> None:
        self._require_readable()
        key = str(api_key or "").strip()
        url = normalize_url(base_url)
        if not key:
            raise SecretError("密钥不能为空")
        if not url:
            raise SecretError("保存密钥前必须填写服务地址")
        raw = key.encode("utf-8")
        blob = (self._protector.seal(purpose, url, raw) if self._protector else dpapi_protect(raw))
        entry = {
            "blob": base64.b64encode(blob).decode("ascii"),
            "url": url,
            "updated_at": now_iso(),
        }
        self._save({**self._data, purpose: entry})

    def delete(self, purpose: str) -> None:
        self._require_readable()
        if purpose in self._data:
            self._save({k: v for k, v in self._data.items() if k != purpose})

    def clear(self) -> None:
        self._save({})

    def has(self, purpose: str) -> bool:
        return purpose in self._data

    def bound_url(self, purpose: str) -> str:
        entry = self._data.get(purpose)
        return str(entry.get("url") or "") if isinstance(entry, dict) else ""

    def load(self, purpose: str, base_url: str) -> str | None:
        self._require_readable()
        entry = self._data.get(purpose)
        if not isinstance(entry, dict):
            return None
        url = normalize_url(base_url)
        if normalize_url(str(entry.get("url") or "")) != url:
            raise SecretBindingError("服务地址已变更，旧密钥不能用于新地址，请重新填写")
        try:
            blob = base64.b64decode(str(entry.get("blob") or ""))
            raw = self._protector.open(purpose, url, blob) if self._protector else dpapi_unprotect(blob)
            return raw.decode("utf-8")
        except SecretDecryptError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise SecretDecryptError("密钥无法解密，请重新填写") from exc

