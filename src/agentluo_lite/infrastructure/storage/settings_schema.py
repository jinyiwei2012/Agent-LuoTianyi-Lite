"""settings.json 的共享校验模式。

备份校验与本地设置保存共用同一份字段/范围/枚举/白名单定义；备份语义保持原样，
不在此处收紧未适配的旧服务地址（运行时由 model_registry 单独拒绝）。
"""

from __future__ import annotations

import copy
import re
import sys
from pathlib import Path
from typing import Any

from agentluo_lite.infrastructure.models.registry import (
    MODEL_CONFIG_KEYS,
    PREFERENCE_KEYS,
    PURPOSES,
    PURPOSE_SPECS,
    validate_workspace_id,
)

SETTINGS_SCHEMA_VERSION = 1
SETTINGS_TOP_LEVEL_KEYS = frozenset(
    {"schema_version", "models", "one_key", "verification", "tts", "ui", "preferences", "memory", "voice"}
)
MAX_PREFERENCE_LENGTH = 400
TTS_PROVIDER_DEFAULT = PURPOSE_SPECS["tts"].api_style
TTS_PROVIDER_NAMES = frozenset({TTS_PROVIDER_DEFAULT})
API_STYLES = frozenset(spec.api_style for spec in PURPOSE_SPECS.values())
AUDIO_FORMATS = frozenset({"wav", "mp3", "pcm"})
SECRET_KEY_NAMES = frozenset(
    {"api_key", "apikey", "secret", "token", "password", "authorization", "access_token", "refresh_token"}
)
_REFERENCE_SAFE_RE = re.compile(r"^[^/\\:\x00]{1,100}$")


class SettingsValidationError(ValueError):
    """settings 数据不符合既定模式。"""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise SettingsValidationError(message)


def validate_model_field(key: str, value: Any) -> None:
    """校验单个模型配置字段的值；共享给备份校验与运行时手动保存。"""
    if key == "base_url":
        _require(isinstance(value, str) and len(value) <= 500, "模型服务地址非法")
    elif key == "model":
        _require(isinstance(value, str) and len(value) <= 200, "模型名非法")
    elif key == "api_style":
        _require(isinstance(value, str) and value in API_STYLES, "模型接口类型非法")
    elif key == "dimensions":
        _require(type(value) is int and 1 <= value <= 16384, "向量维度非法")
    elif key == "format":
        _require(isinstance(value, str) and value in AUDIO_FORMATS, "音频格式非法")
    elif key == "sample_rate":
        _require(type(value) is int and 8000 <= value <= 192000, "采样率非法")
    elif key == "channels":
        _require(type(value) is int and 1 <= value <= 2, "声道数非法")
    elif key == "rate":
        _require(
            isinstance(value, (int, float)) and not isinstance(value, bool) and 0.25 <= float(value) <= 4.0,
            "语速非法",
        )
    else:
        raise SettingsValidationError(f"模型配置字段非法：{key}")


def _reject_secret_fields(value: Any, path: str = "settings") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            name = str(key).lower()
            if name in SECRET_KEY_NAMES and item not in (None, ""):
                raise SettingsValidationError(f"设置包含禁止的密钥字段：{path}.{key}")
            _reject_secret_fields(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_secret_fields(item, f"{path}[{index}]")


def _validate_reference_name(name: Any, label: str, allowed: set[str]) -> None:
    if not isinstance(name, str) or _REFERENCE_SAFE_RE.fullmatch(name) is None or name not in allowed:
        raise SettingsValidationError(f"{label}不在随包参考音频白名单内")


def portable_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """整档备份与恢复只迁移普通偏好，不能携带设备绑定和运行授权。"""
    result = copy.deepcopy(settings)
    result["verification"] = {}
    result["one_key"] = {"workspace_id": ""}
    result.setdefault("models", {}).setdefault("tts", {})["base_url"] = ""
    result.setdefault("tts", {}).update(auto_read=False, consent=False, enrollment=False)
    result.setdefault("ui", {})["proactive_enabled"] = False
    result.setdefault("memory", {})["recall_enabled"] = False
    return result


def validate_settings(settings: Any, *, reference_stems: set[str]) -> None:
    """校验完整 settings 对象；失败抛出 SettingsValidationError（ValueError 子类）。"""
    if not isinstance(settings, dict):
        raise SettingsValidationError("settings 非法")
    _reject_secret_fields(settings)
    if set(settings) - SETTINGS_TOP_LEVEL_KEYS:
        raise SettingsValidationError("settings 包含未知字段")
    if "schema_version" in settings and settings["schema_version"] != SETTINGS_SCHEMA_VERSION:
        raise SettingsValidationError("settings 版本不受支持")
    models = settings.get("models", {})
    if not isinstance(models, dict) or set(models) - set(PURPOSES):
        raise SettingsValidationError("模型配置非法")
    for purpose, cfg in models.items():
        if not isinstance(cfg, dict) or set(cfg) - MODEL_CONFIG_KEYS:
            raise SettingsValidationError(f"模型配置字段非法：{purpose}")
        for key, value in cfg.items():
            validate_model_field(key, value)
    one_key = settings.get("one_key", {})
    if not isinstance(one_key, dict) or set(one_key) - {"workspace_id"}:
        raise SettingsValidationError("一键配置字段非法")
    workspace_id = one_key.get("workspace_id", "")
    try:
        validate_workspace_id(workspace_id)
    except ValueError as exc:
        raise SettingsValidationError("业务空间编号非法") from exc
    verification = settings.get("verification", {})
    if not isinstance(verification, dict) or set(verification) - set(PURPOSES):
        raise SettingsValidationError("验证状态非法")
    for item in verification.values():
        if not isinstance(item, dict) or set(item) - {"ok", "message", "at"}:
            raise SettingsValidationError("验证状态字段非法")
        if not isinstance(item.get("ok"), bool):
            raise SettingsValidationError("验证结果非法")
        if not isinstance(item.get("message", ""), str) or len(item.get("message", "")) > 400:
            raise SettingsValidationError("验证消息非法")
        if not isinstance(item.get("at", ""), str) or len(item.get("at", "")) > 64:
            raise SettingsValidationError("验证时间非法")
    tts = settings.get("tts", {})
    if not isinstance(tts, dict) or set(tts) - {"provider", "auto_read", "consent", "enrollment"}:
        raise SettingsValidationError("朗读设置非法")
    tts_provider = tts.get("provider", TTS_PROVIDER_DEFAULT)
    if not isinstance(tts_provider, str) or tts_provider not in TTS_PROVIDER_NAMES:
        raise SettingsValidationError("TTS 服务类型不受支持")
    for key in ("auto_read", "consent", "enrollment"):
        if key in tts and not isinstance(tts[key], bool):
            raise SettingsValidationError("朗读开关非法")
    ui = settings.get("ui", {})
    if not isinstance(ui, dict) or set(ui) - {
        "volume", "proactive_enabled", "tray_hint_shown", "live2d_scale", "avatar_media_id"
    }:
        raise SettingsValidationError("界面设置字段非法")
    if "volume" in ui:
        if isinstance(ui["volume"], bool) or not isinstance(ui["volume"], (int, float)) or not (0.0 <= float(ui["volume"]) <= 1.0):
            raise SettingsValidationError("音量非法")
    for key in ("proactive_enabled", "tray_hint_shown"):
        if key in ui and not isinstance(ui[key], bool):
            raise SettingsValidationError("界面开关非法")
    if "live2d_scale" in ui:
        if (
            isinstance(ui["live2d_scale"], bool)
            or not isinstance(ui["live2d_scale"], (int, float))
            or not (0.5 <= float(ui["live2d_scale"]) <= 3.0)
        ):
            raise SettingsValidationError("模型缩放非法")
    if "avatar_media_id" in ui and (not isinstance(ui["avatar_media_id"], str) or len(ui["avatar_media_id"]) > 64):
        raise SettingsValidationError("头像编号非法")
    preferences = settings.get("preferences", {})
    if not isinstance(preferences, dict) or set(preferences) - set(PREFERENCE_KEYS):
        raise SettingsValidationError("偏好字段非法")
    for value in preferences.values():
        if not isinstance(value, str) or len(value) > MAX_PREFERENCE_LENGTH:
            raise SettingsValidationError("偏好文本非法")
    memory = settings.get("memory", {})
    if (
        not isinstance(memory, dict)
        or set(memory) - {"recall_enabled"}
        or ("recall_enabled" in memory and not isinstance(memory["recall_enabled"], bool))
    ):
        raise SettingsValidationError("记忆设置非法")
    voice = settings.get("voice", {})
    if not isinstance(voice, dict) or set(voice) - {"default_reference", "tone_references"}:
        raise SettingsValidationError("声音参考设置非法")
    allowed_refs = set(reference_stems)
    if "default_reference" in voice:
        _validate_reference_name(voice["default_reference"], "默认参考音频", allowed_refs)
    tone = voice.get("tone_references", {})
    if not isinstance(tone, dict) or len(tone) > 32:
        raise SettingsValidationError("语气参考映射非法")
    for key, value in tone.items():
        if not isinstance(key, str) or len(key) > 64 or not key.strip():
            raise SettingsValidationError("语气参考键非法")
        _validate_reference_name(value, "语气参考音频", allowed_refs)


def reference_audio_stems(anchor: Path | None = None) -> set[str]:
    """发现随包参考音频名（不含扩展名）；与旧备份白名单逻辑兼容并支持额外锚点。"""
    here = Path(__file__).resolve()
    anchors: list[Path] = []
    if anchor is not None:
        target = Path(anchor).resolve()
        anchors.append(target if target.is_dir() else target.parent)
    anchors.append(here.parent)
    directories: list[Path] = []
    for base in anchors:
        directories.append(base / "resources" / "tts" / "reference_audio")
        for parent in base.parents:
            directories.append(parent / "resources" / "tts" / "reference_audio")
    directories.append(Path(getattr(sys, "_MEIPASS", "")) / "resources" / "tts" / "reference_audio")
    seen: set[str] = set()
    for directory in directories:
        key = str(directory)
        if key in seen:
            continue
        seen.add(key)
        try:
            if directory.is_dir():
                return {path.stem for path in directory.glob("*.wav") if path.is_file()}
        except OSError:
            continue
    return set()
