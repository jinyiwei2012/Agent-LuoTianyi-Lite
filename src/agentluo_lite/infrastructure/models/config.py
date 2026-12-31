from __future__ import annotations

import copy
import hashlib
import json
import logging
import secrets as _secrets
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from agentluo_lite.infrastructure.models.registry import (
    DASHSCOPE_COMPAT,
    DASHSCOPE_RERANK,
    DEFAULT_MODELS,
    FLASH_MODEL,
    MODEL_CONFIG_KEYS,
    PREFERENCE_KEYS,
    PURPOSE_CONFIG_FIELDS,
    PURPOSE_LABELS,
    PURPOSE_SPECS,
    PURPOSES,
    bailian_endpoints,
    canonical_url,
    is_provider_allowed,
    provider_descriptors,
    provider_for,
    purpose_spec,
    validate_url,
    validate_workspace_id,
)
from agentluo_lite.infrastructure.platform.paths import write_json_atomic
from agentluo_lite.infrastructure.platform.secrets import (
    SecretBindingError,
    SecretDecryptError,
    SecretError,
    SecretStore,
    normalize_url,
)
from agentluo_lite.infrastructure.redaction import redact
from agentluo_lite.infrastructure.storage.settings_schema import (
    MAX_PREFERENCE_LENGTH,
    SETTINGS_SCHEMA_VERSION,
    SettingsValidationError,
    reference_audio_stems,
    validate_model_field,
    validate_settings,
)
from agentluo_lite.infrastructure.timeutil import now_iso

log = logging.getLogger(__name__)

__all__ = [
    "DASHSCOPE_COMPAT",
    "DASHSCOPE_RERANK",
    "DEFAULT_MODELS",
    "MODEL_CONFIG_KEYS",
    "PREFERENCE_FIELDS",
    "PREFERENCE_KEYS",
    "PURPOSES",
    "PURPOSE_CONFIG_FIELDS",
    "PURPOSE_LABELS",
    "PURPOSE_SPECS",
    "RELATIONSHIP_PRESETS",
    "Endpoint",
    "ModelConfigService",
    "SettingsStore",
    "SettingsValidationError",
    "VerificationTicket",
    "bailian_endpoints",
    "build_default_settings",
    "deep_merge",
    "reference_audio_stems",
    "validate_settings",
]

RELATIONSHIP_PRESETS = ("朋友", "知己", "偶像", "搭档", "家人")

PREFERENCE_FIELDS = tuple(
    zip(PREFERENCE_KEYS, ("关系", "称呼", "表达风格", "性格特点", "补充背景"))
)


def build_default_settings() -> dict[str, Any]:
    return {
        "schema_version": SETTINGS_SCHEMA_VERSION,
        "models": copy.deepcopy(DEFAULT_MODELS),
        "one_key": {"workspace_id": ""},
        "verification": {},
        "tts": {"provider": DEFAULT_MODELS["tts"]["api_style"], "auto_read": True, "consent": False},
        "ui": {"volume": 0.8, "proactive_enabled": True, "tray_hint_shown": False, "live2d_scale": 1.0},
        "preferences": {key: "" for key in PREFERENCE_KEYS},
        "memory": {"recall_enabled": False},
        "voice": {"default_reference": "叙述的参考音频", "tone_references": {}},
    }


def deep_merge(base: Any, patch: Any) -> Any:
    if isinstance(base, dict) and isinstance(patch, dict):
        merged = copy.deepcopy(base)
        for key, value in patch.items():
            if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
                merged[key] = deep_merge(merged[key], value)
            else:
                merged[key] = copy.deepcopy(value)
        return merged
    return copy.deepcopy(patch)


class SettingsStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._data = self._load()
        self.tts_consent_epoch = 0
        self.auto_read_epoch = 0

    def _load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return build_default_settings()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("settings root must be object")
            # 载入时不按新规则拒绝旧配置：未适配的旧地址仍可读取，由运行时就绪检查明确提示
            return deep_merge(build_default_settings(), raw)
        except (OSError, ValueError) as exc:
            log.warning("读取设置失败，使用默认设置：%s", type(exc).__name__)
            return build_default_settings()

    @property
    def data(self) -> dict[str, Any]:
        return copy.deepcopy(self._data)

    def get(self, path: str, default: Any = None) -> Any:
        node: Any = self._data
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return copy.deepcopy(node)

    def _validate(self, data: dict[str, Any]) -> None:
        validate_settings(data, reference_stems=reference_audio_stems(self.path))

    def _commit(self, updated: dict[str, Any]) -> None:
        self._validate(updated)
        write_json_atomic(self.path, updated)
        # 一键启用和手动设置共用写入入口。只有成功撤销才使在途任务失效，重新开启不恢复旧授权。
        tts = updated.get("tts", {})
        if any(self.get(f"tts.{key}", False) and not tts.get(key, False) for key in ("consent", "enrollment")):
            self.tts_consent_epoch += 1
        if self.get("tts.auto_read", True) and not tts.get("auto_read", True):
            self.auto_read_epoch += 1
        self._data = updated

    def save(self, data: dict[str, Any]) -> None:
        self._commit(deep_merge(build_default_settings(), data))

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        self._commit(deep_merge(self._data, patch or {}))
        return self.data

    def remove(self, path: str) -> None:
        """删除一个配置路径（deep_merge 无法删除键，清理验证状态等需要它）。"""
        parts = path.split(".")
        updated = copy.deepcopy(self._data)
        node: Any = updated
        for part in parts[:-1]:
            if not isinstance(node, dict) or part not in node:
                return
            node = node[part]
        if isinstance(node, dict) and parts[-1] in node:
            node.pop(parts[-1], None)
            self._commit(updated)


@dataclass(frozen=True)
class Endpoint:
    purpose: str
    base_url: str
    model: str
    api_key: str | None
    ready: bool
    reason: str = ""
    verified: bool = False
    verification_message: str = ""
    has_key: bool = False
    extra: dict[str, Any] | None = None
    tts_consent_epoch: int = 0
    auto_read_epoch: int | None = None


@dataclass(frozen=True, slots=True)
class VerificationTicket:
    """不透明的一次性验证凭据：只携带随机令牌，不暴露配置或密钥。"""

    _token: str

    def __repr__(self) -> str:
        return "VerificationTicket(<opaque>)"

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True, slots=True)
class _VerificationSnapshot:
    purpose: str
    revision: int
    config_fingerprint: str
    key_identity: str


class ModelConfigService:
    """六类模型配置：保存与验证分离、密钥绑定服务地址、支持百炼单密钥模式。"""

    def __init__(self, settings: SettingsStore, secrets: SecretStore) -> None:
        self.settings = settings
        self.secrets = secrets
        self._revisions: dict[str, int] = {purpose: 0 for purpose in PURPOSES}
        self._tickets: dict[str, _VerificationSnapshot] = {}
        self._verified_bindings: dict[str, _VerificationSnapshot] = {}

    # ---------- 读取 ----------
    def model_cfg(self, purpose: str) -> dict[str, Any]:
        cfg = dict(self.settings.get(f"models.{purpose}", {}) or {})
        defaults = DEFAULT_MODELS.get(purpose, {})
        for key, value in defaults.items():
            cfg.setdefault(key, value)
        return cfg

    def endpoint(self, purpose: str) -> Endpoint:
        spec = purpose_spec(purpose)
        cfg = self.model_cfg(purpose)
        raw_url = normalize_url(cfg.get("base_url"))
        model = str(cfg.get("model") or "").strip()
        workspace_id = str(self.settings.get("one_key.workspace_id", "") or "").strip()
        verification = self.settings.get(f"verification.{purpose}", {}) or {}
        if not isinstance(verification, dict):
            verification = {}
        verification_ok = bool(verification.get("ok"))
        vmsg = str(verification.get("message") or "")
        has_key = self.secrets.has(purpose)
        api_key: str | None = None
        reason = ""
        base_url = raw_url
        config_error = ""
        try:
            self._validate_runtime_model_cfg(purpose, cfg)
        except ValueError as exc:
            config_error = str(exc) or "模型配置无效"
        if config_error:
            # 旧配置可读但不静默改写；配置不满足用途字段/接口类型时明确不就绪
            reason = config_error
        elif raw_url:
            try:
                base_url = validate_url(purpose, raw_url, workspace_id)
            except ValueError:
                # 旧配置可读但不就绪：不静默替换地址、不删除旧密钥、不换用其他服务
                base_url = raw_url
                if spec.base_url_editable:
                    reason = "服务地址必须是有效的 HTTP(S) 地址，请重新保存配置"
                else:
                    reason = f"{spec.label}仅支持已适配的百炼服务地址，请重新保存配置"
        else:
            reason = "尚未配置服务地址" + ("（TTS 需先填写业务空间编号）" if purpose == "tts" else "")
        if not model:
            reason = reason or "尚未配置模型名称"
        if base_url and not reason:
            try:
                api_key = self.secrets.load(purpose, base_url)
            except SecretBindingError as exc:
                reason = str(exc)
            except SecretDecryptError as exc:
                reason = str(exc)
            if api_key is None and not reason:
                reason = "尚未填写 API Key"
        ready = bool(base_url and model and api_key and not reason)
        verified = False
        if verification_ok and ready:
            bound = self._verified_bindings.get(purpose)
            if bound is not None:
                verified = bound == self._snapshot(purpose, cfg=cfg, api_key=api_key, key_resolved=True)
        return Endpoint(
            purpose=purpose,
            base_url=base_url,
            model=model,
            api_key=api_key,
            ready=ready,
            reason=reason,
            verified=verified,
            verification_message=vmsg,
            has_key=has_key,
            extra={k: v for k, v in cfg.items() if k not in {"base_url", "model", "api_key"}},
            tts_consent_epoch=self.settings.tts_consent_epoch if purpose == "tts" else 0,
        )

    def automatic_read_endpoint(self) -> Endpoint | None:
        """轮次开始时绑定自动朗读。手动验证和音色初始化不受自动开关影响。"""
        if not self.auto_read() or not self.tts_consent():
            return None
        return replace(self.endpoint("tts"), auto_read_epoch=self.settings.auto_read_epoch)

    def read_allowed(self, endpoint: Endpoint) -> bool:
        if endpoint.tts_consent_epoch != self.settings.tts_consent_epoch or not self.tts_consent():
            return False
        return endpoint.auto_read_epoch is None or (
            endpoint.auto_read_epoch == self.settings.auto_read_epoch and self.auto_read()
        )

    def status(self) -> dict[str, Any]:
        workspace_id = str(self.settings.get("one_key.workspace_id", "") or "")
        purposes: dict[str, Any] = {}
        for purpose in PURPOSES:
            spec = purpose_spec(purpose)
            endpoint = self.endpoint(purpose)
            purposes[purpose] = {
                "label": spec.label,
                "usage": spec.usage,
                "base_url": endpoint.base_url,
                "base_url_editable": spec.base_url_editable,
                "provider": provider_for(purpose, endpoint.base_url, workspace_id),
                "providers": provider_descriptors(purpose),
                "requires_workspace_id": spec.requires_workspace_id,
                "model": endpoint.model,
                "has_key": endpoint.has_key,
                "ready": endpoint.ready,
                "reason": endpoint.reason,
                "verified": endpoint.verified,
                "verification_message": endpoint.verification_message,
                "extra": endpoint.extra or {},
            }
        return {
            "one_key": {"workspace_id": self.settings.get("one_key.workspace_id", "")},
            "purposes": purposes,
        }

    # ---------- 保存 ----------
    def _bump_revision(self, purpose: str) -> None:
        self._revisions[purpose] = self._revisions.get(purpose, 0) + 1
        self._verified_bindings.pop(purpose, None)
        # 保存/清除使该用途的在途验证票据失效，同时回收记录，避免长期累积
        stale_tokens = [token for token, snapshot in self._tickets.items() if snapshot.purpose == purpose]
        for token in stale_tokens:
            self._tickets.pop(token, None)

    @staticmethod
    def _without_verification(prospective: dict[str, Any], purpose: str | None = None) -> None:
        verification = prospective.get("verification")
        if not isinstance(verification, dict):
            prospective["verification"] = {}
            return
        updated = dict(verification)
        if purpose is None:
            updated = {}
        else:
            updated.pop(purpose, None)
        prospective["verification"] = updated

    @staticmethod
    def _secret_failure(exc: Exception) -> SecretError:
        detail = redact(str(exc))[:160] or type(exc).__name__
        return SecretError(f"模型配置已保存并清除旧验证，但密钥操作失败：{detail}")

    @staticmethod
    def _rebuilt_manual_cfg(purpose: str, old_cfg: dict[str, Any]) -> dict[str, Any]:
        """按注册表默认值与当前合法字段重建用途配置，丢弃旧的不兼容字段/错误值。"""
        spec = purpose_spec(purpose)
        allowed = PURPOSE_CONFIG_FIELDS[purpose]
        rebuilt = copy.deepcopy(DEFAULT_MODELS[purpose])
        for key, value in old_cfg.items():
            if key in {"base_url", "model", "api_style"} or key not in allowed:
                continue
            try:
                validate_model_field(key, value)
            except ValueError:
                continue
            rebuilt[key] = copy.deepcopy(value)
        rebuilt["api_style"] = spec.api_style
        return rebuilt

    @staticmethod
    def _validate_runtime_model_cfg(purpose: str, cfg: dict[str, Any]) -> None:
        spec = purpose_spec(purpose)
        allowed = PURPOSE_CONFIG_FIELDS[purpose]
        if set(cfg) - allowed:
            raise ValueError(f"{spec.label}模型配置包含未知字段")
        for key, value in cfg.items():
            validate_model_field(key, value)
        if cfg.get("api_style") != spec.api_style:
            raise ValueError(f"{spec.label}接口类型不受支持")

    def save_manual(
        self,
        purpose: str,
        *,
        base_url: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        workspace_id: str | None = None,
        extra: dict[str, Any] | None = None,
        provider: str | None = None,
    ) -> None:
        spec = purpose_spec(purpose)
        if provider is not None and str(provider).strip():
            provider_id = str(provider).strip()
            if not is_provider_allowed(purpose, provider_id):
                raise ValueError(f"{spec.label}不支持服务商：{provider}")
        if extra is not None and not isinstance(extra, dict):
            raise ValueError("模型扩展字段必须是对象")
        extra_fields = dict(extra or {})
        forbidden_extra = set(extra_fields) & {"base_url", "model", "api_key"}
        if forbidden_extra:
            raise ValueError("扩展字段不能覆盖服务地址、模型名或密钥")
        allowed_extra = PURPOSE_CONFIG_FIELDS[purpose] - {"base_url", "model"}
        unknown_extra = set(extra_fields) - allowed_extra
        if unknown_extra:
            names = "、".join(sorted(str(key) for key in unknown_extra))
            raise ValueError(f"模型配置包含未知字段：{names}")

        old_cfg = self.model_cfg(purpose)
        old_url = normalize_url(old_cfg.get("base_url"))
        current_ws = str(self.settings.get("one_key.workspace_id", "") or "").strip()
        new_ws = current_ws
        if workspace_id is not None:
            new_ws = validate_workspace_id(workspace_id.strip() if isinstance(workspace_id, str) else workspace_id)
        if model is not None:
            new_model = str(model).strip()
        else:
            old_model = old_cfg.get("model")
            if isinstance(old_model, str) and len(old_model) <= 200:
                new_model = old_model.strip()
            else:
                new_model = str(DEFAULT_MODELS[purpose]["model"])

        if spec.base_url_editable:
            new_url_candidate = normalize_url(base_url) if base_url is not None else old_url
        else:
            # 后三类由注册表与工作空间解析，拒绝任意地址；兼容提交旧规范地址（如随 workspace 更新）
            canonical_new = canonical_url(purpose, new_ws)
            canonical_old = canonical_url(purpose, current_ws)
            provided = normalize_url(base_url) if base_url is not None else ""
            allowed_urls = {canonical_new}
            if canonical_old:
                allowed_urls.add(canonical_old)
            if provided and provided not in allowed_urls:
                raise ValueError(f"{spec.label}的服务地址由已适配服务商与业务空间决定，不能指定其他地址")
            new_url_candidate = canonical_new
        new_url = validate_url(purpose, new_url_candidate, new_ws)
        if "api_style" in extra_fields and extra_fields["api_style"] != spec.api_style:
            raise ValueError(f"{spec.label}接口类型不受支持")

        # 显式重新配置：按注册表默认值与当前支持的合法字段重建该用途配置
        effective = self._rebuilt_manual_cfg(purpose, old_cfg)
        effective["base_url"] = new_url
        effective["model"] = new_model
        for key, value in extra_fields.items():
            effective[key] = copy.deepcopy(value)
        self._validate_runtime_model_cfg(purpose, effective)

        provided_key = str(api_key or "").strip()
        if provided_key and not new_url:
            raise SecretError("保存密钥前必须填写服务地址")

        # 配置变更与验证失效合并为一次原子设置写入（先落盘设置，再更新密钥文件）
        prospective = self.settings.data
        models = prospective.get("models")
        if not isinstance(models, dict):
            models = {}
            prospective["models"] = models
        models[purpose] = effective
        if workspace_id is not None:
            prospective["one_key"] = {"workspace_id": new_ws}
        self._without_verification(prospective, purpose)
        self.settings.save(prospective)
        self._bump_revision(purpose)

        try:
            if new_url != old_url:
                # 更换服务地址时旧密钥不能带出；只有同时提供新密钥才保存
                self.secrets.delete(purpose)
                if provided_key and new_url:
                    self.secrets.save(purpose, provided_key, new_url)
            elif provided_key:
                self.secrets.save(purpose, provided_key, new_url)
        except Exception as exc:
            raise self._secret_failure(exc) from exc

    def save_one_key(self, api_key: str, workspace_id: str | None = None) -> None:
        key = str(api_key or "").strip()
        if not key:
            raise SecretError("请填写百炼 API Key")
        raw_ws = workspace_id if workspace_id is not None else self.settings.get("one_key.workspace_id", "")
        if isinstance(raw_ws, str):
            ws = validate_workspace_id(raw_ws.strip())
        else:
            ws = validate_workspace_id(raw_ws)
        urls = bailian_endpoints(ws)
        prospective = self.settings.data
        models: dict[str, Any] = {}
        for purpose in PURPOSES:
            cfg = copy.deepcopy(DEFAULT_MODELS[purpose])
            cfg["base_url"] = urls[purpose]
            models[purpose] = cfg
        prospective["models"] = models
        prospective["one_key"] = {"workspace_id": ws}
        prospective["verification"] = {}
        # 一键配置整体重建六类配置并清空验证，单次原子写入设置
        self.settings.save(prospective)
        for purpose in PURPOSES:
            self._bump_revision(purpose)
        try:
            for purpose in PURPOSES:
                base_url = urls[purpose]
                if base_url:
                    self.secrets.save(purpose, key, base_url)
                else:
                    self.secrets.delete(purpose)
        except Exception as exc:
            raise self._secret_failure(exc) from exc

    def clear_key(self, purpose: str) -> None:
        purpose_spec(purpose)
        prospective = self.settings.data
        self._without_verification(prospective, purpose)
        # 先原子清除验证状态，再删除密钥；设置写失败时不删除密钥，保持旧状态一致
        self.settings.save(prospective)
        self._bump_revision(purpose)
        try:
            self.secrets.delete(purpose)
        except Exception as exc:
            raise self._secret_failure(exc) from exc

    def set_verification(self, purpose: str, ok: bool, message: str) -> None:
        """兼容直接写入验证状态；消息始终脱敏并截断，并记录内存绑定。"""
        verification = self.settings.get("verification", {}) or {}
        if not isinstance(verification, dict):
            verification = {}
        verification = dict(verification)
        verification[purpose] = {"ok": bool(ok), "message": redact(message)[:200], "at": now_iso()}
        prospective = self.settings.data
        prospective["verification"] = verification
        self.settings.save(prospective)
        if bool(ok):
            self._verified_bindings[purpose] = self._snapshot(purpose)
        else:
            self._verified_bindings.pop(purpose, None)

    # ---------- 验证凭据 ----------
    @staticmethod
    def _hash_api_key(api_key: str | None) -> str:
        if not api_key:
            return ""
        return hashlib.sha256(api_key.encode("utf-8")).hexdigest()

    def _key_identity(self, purpose: str, base_url: str) -> str:
        if not base_url:
            return ""
        try:
            api_key = self.secrets.load(purpose, base_url)
        except SecretError:
            return ""
        return self._hash_api_key(api_key)

    @staticmethod
    def _config_fingerprint(purpose: str, cfg: dict[str, Any], workspace_id: str) -> str:
        spec = purpose_spec(purpose)
        normalized = copy.deepcopy(cfg)
        normalized["base_url"] = normalize_url(normalized.get("base_url"))
        normalized["model"] = str(normalized.get("model") or "").strip()
        payload: dict[str, Any] = {"models": normalized}
        if spec.requires_workspace_id:
            payload["workspace_id"] = workspace_id
        return hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        ).hexdigest()

    def _snapshot(
        self,
        purpose: str,
        *,
        cfg: dict[str, Any] | None = None,
        api_key: str | None = None,
        key_resolved: bool = False,
    ) -> _VerificationSnapshot:
        purpose_spec(purpose)
        if cfg is None:
            cfg = self.model_cfg(purpose)
        workspace_id = str(self.settings.get("one_key.workspace_id", "") or "") if purpose == "tts" else ""
        fingerprint = self._config_fingerprint(purpose, cfg, workspace_id)
        if key_resolved:
            key_identity = self._hash_api_key(api_key)
        else:
            base_url = normalize_url(cfg.get("base_url"))
            key_identity = self._key_identity(purpose, base_url)
        return _VerificationSnapshot(
            purpose=purpose,
            revision=self._revisions.get(purpose, 0),
            config_fingerprint=fingerprint,
            key_identity=key_identity,
        )

    def verification_ticket(self, purpose: str) -> VerificationTicket:
        purpose_spec(purpose)
        token = _secrets.token_urlsafe(24)
        if len(self._tickets) >= 128:
            oldest = next(iter(self._tickets))
            self._tickets.pop(oldest, None)
        self._tickets[token] = self._snapshot(purpose)
        return VerificationTicket(token)

    def discard_verification(self, ticket: VerificationTicket) -> None:
        """丢弃尚未提交的验证票据（暂停/取消/切换档案时由调用方清理）；不修改配置或验证状态。"""
        token = getattr(ticket, "_token", None)
        if isinstance(token, str):
            self._tickets.pop(token, None)

    def commit_verification(self, ticket: VerificationTicket, ok: bool, message: str) -> bool:
        token = getattr(ticket, "_token", None)
        if not isinstance(token, str):
            return False
        snapshot = self._tickets.pop(token, None)
        if snapshot is None or snapshot.purpose not in PURPOSES:
            return False
        if self._snapshot(snapshot.purpose) != snapshot:
            return False
        self.set_verification(snapshot.purpose, bool(ok), str(message))
        return True

    # ---------- 偏好 / 开关 ----------
    def preferences(self) -> dict[str, str]:
        prefs = self.settings.get("preferences", {}) or {}
        return {key: str(prefs.get(key) or "").strip() for key in PREFERENCE_KEYS}

    def save_preferences(self, patch: dict[str, Any]) -> dict[str, str]:
        current = self.preferences()
        for key in current:
            if key in patch:
                value = patch[key]
                if value is None:
                    value = ""
                if not isinstance(value, str):
                    raise ValueError("偏好字段必须是文本")
                if len(value.strip()) > MAX_PREFERENCE_LENGTH:
                    label = dict(PREFERENCE_FIELDS)[key]
                    raise ValueError(f"{label}最多允许 {MAX_PREFERENCE_LENGTH} 字，偏好未保存。")
                current[key] = value.strip()
        self.settings.update({"preferences": current})
        return current

    def tts_consent(self) -> bool:
        if str(self.model_cfg("tts").get("model")).strip() == FLASH_MODEL and not self.settings.get("tts.enrollment", False):
            return False
        return bool(self.settings.get("tts.consent", False))

    def set_tts_consent(self, consent: bool) -> None:
        self.settings.update({"tts": {"consent": bool(consent), "enrollment": bool(consent)}})

    def auto_read(self) -> bool:
        return bool(self.settings.get("tts.auto_read", True))

    def set_auto_read(self, value: bool) -> None:
        self.settings.update({"tts": {"auto_read": bool(value)}})

    def proactive_enabled(self) -> bool:
        return bool(self.settings.get("ui.proactive_enabled", True))

    def set_proactive_enabled(self, value: bool) -> None:
        self.settings.update({"ui": {"proactive_enabled": bool(value)}})

    def volume(self) -> float:
        try:
            return max(0.0, min(1.0, float(self.settings.get("ui.volume", 0.8))))
        except (TypeError, ValueError):
            return 0.8

    def set_volume(self, value: float) -> None:
        self.settings.update({"ui": {"volume": max(0.0, min(1.0, float(value)))}})
