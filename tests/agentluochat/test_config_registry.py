from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

import agentluo_lite.infrastructure.models.registry as model_registry
import agentluo_lite.infrastructure.models.config as settings_module
from agentluo_lite.infrastructure.models.client import AdmissionDenied, ModelClient
from agentluo_lite.infrastructure.platform.paths import InstallPaths
from agentluo_lite.infrastructure.platform.secrets import SecretError, SecretStore
from agentluo_lite.infrastructure.models.config import (
    DASHSCOPE_COMPAT,
    DASHSCOPE_RERANK,
    DEFAULT_MODELS,
    MODEL_CONFIG_KEYS,
    PURPOSES,
    ModelConfigService,
    SettingsStore,
    VerificationTicket,
    bailian_endpoints,
    build_default_settings,
)
from agentluo_lite.infrastructure.storage.settings_schema import (
    SettingsValidationError,
    reference_audio_stems,
    validate_settings,
)
from tests.agentluochat.conftest import FakeBackend, wav_bytes


def _config(paths: InstallPaths) -> tuple[SettingsStore, SecretStore, ModelConfigService, Any]:
    profile = paths.ensure_active_profile()
    settings = SettingsStore(profile.settings_file)
    store = SecretStore(paths.secrets_dir)
    config = ModelConfigService(settings, store)
    return settings, store, config, profile


def _stems() -> set[str]:
    return {"叙述的参考音频", "开心参考音频"}


def test_registry_definitions_and_legacy_exports() -> None:
    assert settings_module.PURPOSES is model_registry.PURPOSES
    assert settings_module.PURPOSE_LABELS is model_registry.PURPOSE_LABELS
    assert settings_module.DEFAULT_MODELS is model_registry.DEFAULT_MODELS
    assert settings_module.bailian_endpoints is model_registry.bailian_endpoints
    assert model_registry.PREFERENCE_KEYS == ("relationship", "address", "expression", "personality", "background")
    assert tuple(key for key, _label in settings_module.PREFERENCE_FIELDS) == model_registry.PREFERENCE_KEYS
    assert PURPOSES == ("chat", "function", "image", "tts", "embedding", "rerank")
    assert set(DEFAULT_MODELS) == set(PURPOSES)
    assert DEFAULT_MODELS["chat"] == {"base_url": DASHSCOPE_COMPAT, "model": "qwen3.8-flash", "api_style": "openai"}
    assert DEFAULT_MODELS["tts"]["api_style"] == "bailian_audio"
    assert DEFAULT_MODELS["embedding"]["dimensions"] == 1024
    assert DEFAULT_MODELS["rerank"]["base_url"] == DASHSCOPE_RERANK
    assert model_registry.MODEL_CONFIG_KEYS == frozenset(
        {"base_url", "model", "api_style", "dimensions", "format", "sample_rate", "channels", "rate"}
    )
    defaults = build_default_settings()
    assert defaults["schema_version"] == 1
    assert defaults["models"] == DEFAULT_MODELS
    for purpose in PURPOSES:
        assert "provider" not in defaults["models"][purpose]
    validate_settings(defaults, reference_stems=_stems())
    # 参考音频默认名称必须能被随包白名单找到
    stems = reference_audio_stems(Path(__file__))
    assert "叙述的参考音频" in stems


def test_settings_schema_preserves_backup_semantics() -> None:
    legacy = build_default_settings()
    # 备份校验不收紧未适配的旧地址：仍可读，运行时再由 endpoint 拒绝
    legacy["models"]["chat"]["base_url"] = "http://legacy.example/v1"
    legacy["models"]["embedding"]["base_url"] = "https://unsupported.example/v1"
    # 存档格式的全局字段允许关系保持原样（运行时另按用途收紧）
    legacy["models"]["chat"]["dimensions"] = 1024
    validate_settings(legacy, reference_stems=_stems())

    bad_cases: list[tuple[str, Any]] = []

    def case(name: str, mutate) -> None:
        value = build_default_settings()
        replacement = mutate(value)
        bad_cases.append((name, value if replacement is None else replacement))

    case("non-object", lambda _s: [])
    case("unknown-top", lambda s: s.update({"evil": 1}))
    case("schema-version", lambda s: s.update({"schema_version": 2}))
    case("secret-model", lambda s: s["models"]["chat"].update({"api_key": "sk-hidden"}))
    case("secret-nested", lambda s: s["one_key"].update({"token": "value"}))
    case("model-purpose", lambda s: s["models"].update({"other": {}}))
    case("model-field", lambda s: s["models"]["chat"].update({"provider": "bailian"}))
    case("model-extra-style", lambda s: s["models"]["chat"].update({"api_style": "evil"}))
    case("model-url-type", lambda s: s["models"]["chat"].update({"base_url": 1}))
    case("model-url-len", lambda s: s["models"]["chat"].update({"base_url": "https://" + "a" * 500}))
    case("model-name-type", lambda s: s["models"]["chat"].update({"model": 1}))
    case("dimensions-range", lambda s: s["models"]["embedding"].update({"dimensions": 0}))
    case("dimensions-bool", lambda s: s["models"]["embedding"].update({"dimensions": True}))
    case("dimensions-max", lambda s: s["models"]["embedding"].update({"dimensions": 16385}))
    case("format", lambda s: s["models"]["tts"].update({"format": "ogg"}))
    case("sample-rate", lambda s: s["models"]["tts"].update({"sample_rate": 7999}))
    case("channels", lambda s: s["models"]["tts"].update({"channels": 3}))
    case("rate", lambda s: s["models"]["tts"].update({"rate": 0.2}))
    case("rate-bool", lambda s: s["models"]["tts"].update({"rate": True}))
    case("workspace", lambda s: s["one_key"].update({"workspace_id": "bad ws!"}))
    case("workspace-type", lambda s: s["one_key"].update({"workspace_id": 123}))
    case("workspace-len", lambda s: s["one_key"].update({"workspace_id": "a" * 65}))
    case("verify-purpose", lambda s: s["verification"].update({"other": {}}))
    case("verify-field", lambda s: s["verification"].update({"chat": {"ok": True, "extra": 1}}))
    case("verify-ok", lambda s: s["verification"].update({"chat": {"ok": 1}}))
    case("verify-message", lambda s: s["verification"].update({"chat": {"ok": True, "message": "a" * 401}}))
    case("verify-at", lambda s: s["verification"].update({"chat": {"ok": True, "at": "a" * 65}}))
    case("tts-provider", lambda s: s["tts"].update({"provider": "other"}))
    case("tts-bool", lambda s: s["tts"].update({"auto_read": 1}))
    case("ui-unknown", lambda s: s["ui"].update({"extra": 1}))
    case("ui-volume", lambda s: s["ui"].update({"volume": 1.1}))
    case("ui-volume-bool", lambda s: s["ui"].update({"volume": True}))
    case("ui-switch", lambda s: s["ui"].update({"proactive_enabled": 1}))
    case("ui-scale", lambda s: s["ui"].update({"live2d_scale": 0.4}))
    case("ui-avatar", lambda s: s["ui"].update({"avatar_media_id": 1}))
    case("pref-field", lambda s: s["preferences"].update({"evil": ""}))
    case("pref-type", lambda s: s["preferences"].update({"address": 1}))
    case("pref-len", lambda s: s["preferences"].update({"address": "a" * 401}))
    case("memory-flag", lambda s: s["memory"].update({"recall_enabled": 1}))
    case("memory-field", lambda s: s["memory"].update({"extra": 1}))
    case("voice-field", lambda s: s["voice"].update({"extra": 1}))
    case("voice-ref-missing", lambda s: s["voice"].update({"default_reference": "../../outside"}))
    case("voice-ref-unknown", lambda s: s["voice"].update({"default_reference": "不存在"}))
    case("voice-tone", lambda s: s["voice"].update({"tone_references": {"normal": "不存在"}}))
    case("voice-tone-key", lambda s: s["voice"].update({"tone_references": {"": "开心参考音频"}}))
    case("voice-tone-many", lambda s: s["voice"].update({"tone_references": {str(i): "开心参考音频" for i in range(33)}}))

    for name, value in bad_cases:
        with pytest.raises(SettingsValidationError, match="."):
            validate_settings(value, reference_stems=_stems())
            raise AssertionError(f"未拒绝非法设置：{name}")


def test_status_provider_metadata_and_defaults_valid(paths) -> None:
    _settings, _store, config, _profile = _config(paths)
    status = config.status()
    purposes = status["purposes"]
    assert tuple(purposes) == PURPOSES
    for purpose, info in purposes.items():
        assert info["usage"]
        assert keys_are_present(info)
        assert info["requires_workspace_id"] is (purpose == "tts")
        assert info["base_url_editable"] is (purpose in {"chat", "function", "image"})
    for purpose in ("chat", "function", "image"):
        assert purposes[purpose]["providers"] == [{"id": "openai_compatible", "label": "OpenAI 兼容服务"}]
        assert purposes[purpose]["provider"] == "openai_compatible"
    for purpose in ("tts", "embedding", "rerank"):
        assert purposes[purpose]["providers"] == [{"id": "bailian", "label": "阿里云百炼"}]
        assert purposes[purpose]["provider"] == "bailian"
    for purpose in PURPOSES:
        assert purposes[purpose]["ready"] is False

    config.save_one_key("sk-test-key", "ws-test")
    status = config.status()["purposes"]
    expected_urls = {
        "chat": DASHSCOPE_COMPAT,
        "function": DASHSCOPE_COMPAT,
        "image": DASHSCOPE_COMPAT,
        "tts": "https://ws-test.cn-beijing.maas.aliyuncs.com/api/v1/services/audio/tts/SpeechSynthesizer",
        "embedding": DASHSCOPE_COMPAT,
        "rerank": DASHSCOPE_RERANK,
    }
    for purpose in PURPOSES:
        assert status[purpose]["ready"] is True, status[purpose]
        assert status[purpose]["base_url"] == expected_urls[purpose]
        assert status[purpose]["has_key"] is True
        assert status[purpose]["verified"] is False
    assert config.status()["purposes"]["chat"]["provider"] == "openai_compatible"
    assert config.status()["purposes"]["tts"]["provider"] == "bailian"
    # 状态/持久化中不出现 provider 字段或票据
    assert "VerificationTicket" not in json.dumps(config.status(), ensure_ascii=False)
    persisted = json.loads(Path(paths.ensure_active_profile().settings_file).read_text(encoding="utf-8"))
    assert all("provider" not in persisted["models"][p] for p in PURPOSES)


def keys_are_present(info: dict[str, Any]) -> bool:
    required = {"usage", "base_url_editable", "provider", "providers", "requires_workspace_id"}
    return required <= set(info)


def test_first_three_accept_custom_http_and_https_and_reject_invalid_urls(paths) -> None:
    _settings, _store, config, _profile = _config(paths)
    config.save_one_key("sk-base", "ws-test")
    custom_urls = {
        "chat": "https://custom-chat.example/v1/",
        "function": "http://localhost:11434/v1/",
        "image": "http://192.168.1.20:8000/v1/",
    }
    for purpose in ("chat", "function", "image"):
        config.save_manual(
            purpose,
            base_url=custom_urls[purpose],
            model=f"custom-{purpose}",
            api_key=f"sk-{purpose}",
            provider="openai_compatible",
        )
        ep = config.endpoint(purpose)
        expected_url = custom_urls[purpose].rstrip("/")
        assert ep.ready and ep.api_key == f"sk-{purpose}", ep
        assert ep.base_url == expected_url
        assert ep.model == f"custom-{purpose}"
        info = config.status()["purposes"][purpose]
        assert info["base_url_editable"] is True
        assert info["provider"] == "openai_compatible"
        assert info["base_url"] == ep.base_url

    before = config.status()
    for bad in (
        "http://",
        "https://",
        "http://user:pass@localhost:8000/v1",
        "https://custom-chat.example/v1?x=1",
        "https://custom-chat.example/v1#frag",
        "ftp://custom-chat.example/v1",
        "https://custom-chat.example/v1 space",
        "https://custom-chat.example:99999/v1",
        "not-a-url",
    ):
        with pytest.raises(ValueError):
            config.save_manual("chat", base_url=bad, model="bad-model", api_key="sk-bad")
        assert config.status() == before
    with pytest.raises(ValueError):
        config.save_manual("chat", provider="bailian", base_url="https://custom-chat.example/v1")
    with pytest.raises(ValueError):
        config.save_manual("chat", workspace_id="bad ws!")


@pytest.mark.asyncio
async def test_first_three_http_local_endpoint_used_without_automatic_switching(paths, backend: FakeBackend) -> None:
    _settings, store, config, _profile = _config(paths)
    config.save_one_key("sk-base", "ws-test")
    local_url = "http://127.0.0.1:11434/v1"
    config.save_manual("chat", base_url=local_url + "/", model="local-model", api_key="sk-local")
    ep = config.endpoint("chat")
    assert ep.ready is True
    assert ep.base_url == local_url
    assert ep.api_key == "sk-local"
    info = config.status()["purposes"]["chat"]
    assert info["provider"] == "openai_compatible"
    assert info["base_url"] == local_url
    client = ModelClient(config, transport=httpx.MockTransport(backend.handler))
    try:
        ok, message = await client.verify("chat")
        assert ok is True, message
        request = backend.requests[-1]
        assert request["url"] == local_url + "/chat/completions"
        assert request["headers"]["authorization"] == "Bearer sk-local"
        assert request["body"]["model"] == "local-model"
        requests_before = len(backend.requests)
        # 非法地址保存失败不改原地址/密钥，也不会自动改用其他服务
        with pytest.raises(ValueError):
            config.save_manual("chat", base_url="ftp://vendor.example/v1", api_key="sk-vendor")
        assert config.endpoint("chat").base_url == local_url
        assert config.endpoint("chat").api_key == "sk-local"
        assert store.bound_url("chat") == local_url
        assert len(backend.requests) == requests_before
        ok, message = await client.verify("chat")
        assert ok is True, message
        assert backend.requests[-1]["url"] == local_url + "/chat/completions"
        assert backend.requests[-1]["headers"]["authorization"] == "Bearer sk-local"
    finally:
        await client.close()


def test_last_three_enforce_adapted_bailian_endpoints_and_providers(paths) -> None:
    _settings, _store, config, _profile = _config(paths)
    config.save_one_key("sk-test", "ws-test")
    canonical = bailian_endpoints("ws-test")
    for purpose in ("embedding", "rerank", "tts"):
        bad_urls = [
            "https://evil.example/v1",
            "http://dashscope.aliyuncs.com/compatible-mode/v1",
            canonical[purpose] + "/extra",
        ]
        if purpose == "embedding":
            bad_urls.append("https://dashscope.aliyuncs.com/compatible-mode/v2")
        if purpose == "rerank":
            bad_urls.append("https://dashscope.aliyuncs.com/compatible-mode/v1")
        if purpose == "tts":
            bad_urls.append(
                "https://evil-ws.cn-beijing.maas.aliyuncs.com/api/v1/services/audio/tts/SpeechSynthesizer"
            )
            bad_urls.append("https://ws-test.cn-beijing.maas.aliyuncs.com/api/v1/services/audio/tts/Other")
        before = config.status()
        for bad in bad_urls:
            with pytest.raises(ValueError):
                config.save_manual(purpose, base_url=bad, model="bad-model", api_key="sk-bad")
            assert config.status() == before
        # 合法地址与既有 base_url 调用保持兼容
        config.save_manual(purpose, base_url=canonical[purpose], model=f"{purpose}-custom")
        info = config.status()["purposes"][purpose]
        assert info["base_url"] == canonical[purpose]
        assert info["model"] == f"{purpose}-custom"
        assert info["provider"] == "bailian"
        assert info["base_url_editable"] is False
        # 未知 provider 被拒绝
        with pytest.raises(ValueError):
            config.save_manual(purpose, provider="openai_compatible", base_url=canonical[purpose])
        # 显式 provider 由注册表与工作空间解析
        config.save_manual(purpose, provider="bailian", model=f"{purpose}-provider")
        assert config.status()["purposes"][purpose]["provider"] == "bailian"
        assert config.status()["purposes"][purpose]["base_url"] == canonical[purpose]
    # TTS 工作空间变化时，旧的合法地址仍可随 workspace_id 一起提交，但解析结果来自注册表
    old_tts_url = canonical["tts"]
    config.save_manual("tts", provider="bailian", workspace_id="ws-new", base_url=old_tts_url, model="tts-m", api_key="sk-tts-new")
    tts = config.status()["purposes"]["tts"]
    assert tts["base_url"] == bailian_endpoints("ws-new")["tts"]
    assert tts["ready"] is True
    assert config.endpoint("tts").api_key == "sk-tts-new"
    # 不一致的 provider 地址被拒绝，且无副作用
    before = config.status()
    with pytest.raises(ValueError):
        config.save_manual("embedding", provider="bailian", base_url="https://evil.example/v1")
    assert config.status() == before


@pytest.mark.asyncio
async def test_legacy_unsupported_config_remains_readable_but_not_ready(paths, backend: FakeBackend) -> None:
    settings, store, config, _profile = _config(paths)
    config.save_one_key("sk-test", "ws-test")
    # 备份/设置层仍接受旧地址（不收紧）；运行时单独判定不支持且不自动换服务/删密钥
    settings.update(
        {
            "models": {
                "embedding": {"base_url": "https://legacy.example/v1"},
                "chat": {"base_url": "ftp://legacy.example/v1"},
            }
        }
    )
    ep = config.endpoint("embedding")
    assert ep.ready is False
    assert ep.base_url == "https://legacy.example/v1"
    assert "服务地址" in ep.reason
    assert ep.api_key is None
    assert store.has("embedding") is True
    assert store.bound_url("embedding") == DASHSCOPE_COMPAT
    assert config.model_cfg("embedding")["base_url"] == "https://legacy.example/v1"
    info = config.status()["purposes"]["embedding"]
    assert info["ready"] is False
    assert info["provider"] is None
    assert info["base_url"] == "https://legacy.example/v1"
    assert info["verified"] is False

    chat_ep = config.endpoint("chat")
    assert chat_ep.ready is False and chat_ep.base_url == "ftp://legacy.example/v1"
    assert "服务地址" in chat_ep.reason
    assert store.has("chat") is True

    client = ModelClient(config, transport=httpx.MockTransport(backend.handler))
    try:
        ok, message = await client.verify("embedding")
        assert ok is False and "服务地址" in message
        assert backend.requests == []
    finally:
        await client.close()

    before = config.status()
    with pytest.raises(ValueError):
        config.save_manual("embedding", base_url="https://legacy.example/v1", model="x")
    assert config.status() == before
    assert store.has("embedding") is True


@pytest.mark.asyncio
async def test_legacy_invalid_model_fields_and_api_style_are_not_ready(paths, backend: FakeBackend) -> None:
    _settings, store, config, profile = _config(paths)
    config.save_one_key("sk-test", "ws-test")
    # 旧 settings 文件在载入时不做新校验：构造旧式 api_style/类型错误与额外字段
    raw = json.loads(profile.settings_file.read_text(encoding="utf-8"))
    raw["models"]["embedding"]["api_style"] = "bailian_audio"
    raw["models"]["rerank"]["model"] = 123
    raw["models"]["image"]["unknown_extra"] = True
    profile.settings_file.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    reloaded = SettingsStore(profile.settings_file)
    config2 = ModelConfigService(reloaded, store)
    # 旧值保持可读、不被静默改写
    assert config2.model_cfg("embedding")["api_style"] == "bailian_audio"
    assert config2.model_cfg("rerank")["model"] == 123
    assert config2.model_cfg("image")["unknown_extra"] is True
    expected_reasons = {"embedding": "接口类型", "rerank": "模型名", "image": "未知字段"}
    for purpose, needle in expected_reasons.items():
        ep = config2.endpoint(purpose)
        assert ep.ready is False
        assert needle in ep.reason, (purpose, ep.reason)
        assert ep.api_key is None
        info = config2.status()["purposes"][purpose]
        assert info["ready"] is False
        assert info["verified"] is False
        assert needle in info["reason"]
        assert store.has(purpose) is True
    saved = json.loads(profile.settings_file.read_text(encoding="utf-8"))
    assert saved["models"]["embedding"]["api_style"] == "bailian_audio"
    assert saved["models"]["rerank"]["model"] == 123
    assert saved["models"]["image"]["unknown_extra"] is True

    client = ModelClient(config2, transport=httpx.MockTransport(backend.handler))
    try:
        for purpose in ("embedding", "rerank", "image"):
            ok, message = await client.verify(purpose)
            assert ok is False and message
        assert backend.requests == []
    finally:
        await client.close()


def test_rejected_manual_save_has_no_side_effects(paths) -> None:
    settings, store, config, profile = _config(paths)
    config.save_one_key("sk-base", "ws-test")
    config.save_manual("chat", base_url="https://custom.example/v1", model="model-a", api_key="sk-chat-a")
    config.set_verification("chat", True, "ok")
    before_status = config.status()
    before_settings = profile.settings_file.read_bytes()
    before_secrets = (paths.secrets_dir / "secrets.json").read_bytes()
    assert before_status["purposes"]["chat"]["verified"] is True

    invalid_calls = [
        lambda: config.save_manual("bogus", model="x"),
        lambda: config.save_manual("chat", extra={"evil": 1}),
        lambda: config.save_manual("chat", extra={"base_url": "https://evil.example/v1"}),
        lambda: config.save_manual("chat", extra={"model": "hack"}),
        lambda: config.save_manual("chat", extra={"api_key": "sk-hack"}),
        lambda: config.save_manual("chat", extra="not-a-dict"),
        lambda: config.save_manual("chat", extra={"api_style": "bailian_audio"}),
        lambda: config.save_manual("chat", base_url="ftp://bad.example/v1"),
        lambda: config.save_manual("chat", base_url="http://user:pass@bad.example/v1"),
        lambda: config.save_manual("embedding", base_url="https://evil.example/v1"),
        lambda: config.save_manual("embedding", extra={"dimensions": 0}),
        lambda: config.save_manual("embedding", extra={"dimensions": True}),
        lambda: config.save_manual("embedding", extra={"format": "wav"}),
        lambda: config.save_manual("tts", extra={"format": "ogg"}),
        lambda: config.save_manual("tts", extra={"sample_rate": 1}),
        lambda: config.save_manual("tts", extra={"channels": 9}),
        lambda: config.save_manual("tts", extra={"rate": 9.0}),
        lambda: config.save_manual("tts", extra={"api_style": "openai"}),
        lambda: config.save_manual("tts", base_url="http://bad.example/v1"),
        lambda: config.save_manual("chat", provider="unknown"),
        lambda: config.save_manual("tts", workspace_id="bad ws"),
        lambda: config.save_manual("chat", workspace_id=123),
        lambda: config.save_manual("rerank", model="x", provider="openai_compatible"),
    ]
    for call in invalid_calls:
        with pytest.raises(ValueError):
            call()
        assert config.status() == before_status
        assert profile.settings_file.read_bytes() == before_settings
        assert (paths.secrets_dir / "secrets.json").read_bytes() == before_secrets
    with pytest.raises(SecretError):
        config.save_manual("chat", base_url="", api_key="sk-new")
    assert config.status() == before_status
    assert profile.settings_file.read_bytes() == before_settings
    assert (paths.secrets_dir / "secrets.json").read_bytes() == before_secrets
    assert config.endpoint("chat").api_key == "sk-chat-a"
    assert store.bound_url("chat") == "https://custom.example/v1"


def test_verification_ticket_success_redaction_and_single_use(paths) -> None:
    _settings, _store, config, _profile = _config(paths)
    config.save_one_key("sk-test", "ws-test")
    ticket = config.verification_ticket("chat")
    assert isinstance(ticket, VerificationTicket)
    rendered = repr(ticket) + str(ticket)
    assert "chat" not in rendered and "sk-" not in rendered
    assert "VerificationTicket" not in json.dumps(config.status(), ensure_ascii=False)
    secret_message = "HTTP 401 Authorization: Bearer sk-leaked-abcdef123456"
    assert config.commit_verification(ticket, False, secret_message) is True
    info = config.status()["purposes"]["chat"]
    assert info["verified"] is False
    assert "sk-leaked-abcdef123456" not in info["verification_message"]
    assert "REDACTED" in info["verification_message"]
    saved = json.loads(Path(config.settings.path).read_text(encoding="utf-8"))
    assert "sk-leaked-abcdef123456" not in json.dumps(saved, ensure_ascii=False)
    # 票据单次使用，不能重放
    assert config.commit_verification(ticket, True, "replay") is False

    fresh = config.verification_ticket("chat")
    assert config.commit_verification(fresh, True, "连接正常") is True
    assert config.status()["purposes"]["chat"]["verified"] is True
    assert config.commit_verification(fresh, True, "replay") is False
    assert config.commit_verification(object(), True, "bogus") is False
    with pytest.raises(ValueError):
        config.verification_ticket("bogus")

    # discard 一次性移除且幂等：之后不能再提交，也不改变已有验证状态
    config.set_verification("chat", False, "before-discard")
    discarded = config.verification_ticket("chat")
    assert config.discard_verification(discarded) is None
    assert config.commit_verification(discarded, True, "after-discard") is False
    info = config.status()["purposes"]["chat"]
    assert info["verified"] is False
    assert info["verification_message"] == "before-discard"
    config.discard_verification(discarded)
    config.discard_verification(object())


def test_verification_ticket_invalidated_by_config_key_one_key_and_clear(paths) -> None:
    _settings, _store, config, _profile = _config(paths)
    config.save_one_key("sk-base", "ws-test")

    ticket = config.verification_ticket("chat")
    config.save_manual("chat", model="changed-model")
    assert config.commit_verification(ticket, True, "stale") is False
    assert config.status()["purposes"]["chat"]["verified"] is False

    # 同一地址更换密钥也必须失效
    ticket = config.verification_ticket("function")
    config.save_manual("function", api_key="sk-second")
    assert config.commit_verification(ticket, True, "stale") is False

    # 地址改回原值也不能复活旧票据（单调修订）
    ticket = config.verification_ticket("image")
    original_url = config.model_cfg("image")["base_url"]
    config.save_manual("image", base_url="https://alt.example/v1")
    config.save_manual("image", base_url=original_url, api_key="sk-image-back")
    assert config.commit_verification(ticket, True, "stale") is False

    # 扩展字段（dimensions）变化同样失效
    ticket = config.verification_ticket("embedding")
    config.save_manual("embedding", extra={"dimensions": 8})
    assert config.commit_verification(ticket, True, "stale") is False

    # 一键配置清空所有用途验证并使旧票据失效
    chat_ticket = config.verification_ticket("chat")
    tts_ticket = config.verification_ticket("tts")
    config.save_one_key("sk-other", "ws-other")
    assert config.commit_verification(chat_ticket, True, "stale") is False
    assert config.commit_verification(tts_ticket, True, "stale") is False
    assert all(item["verified"] is False for item in config.status()["purposes"].values())

    # 清除密钥使旧票据失效
    ticket = config.verification_ticket("rerank")
    config.clear_key("rerank")
    assert config.commit_verification(ticket, True, "stale") is False
    with pytest.raises(ValueError):
        config.clear_key("bogus")

    # 保存失效时回收该用途在途票据；其他用途票据不受影响
    chat_ticket = config.verification_ticket("chat")
    func_ticket = config.verification_ticket("function")
    config.save_manual("chat", model="purge-model")
    assert len(config._tickets) == 1
    assert config.commit_verification(chat_ticket, True, "stale") is False
    assert config.commit_verification(func_ticket, True, "ok") is True
    # 未消费/未丢弃的票据记录仍有上限
    for _ in range(130):
        config.verification_ticket("tts")
    assert len(config._tickets) <= 128


@pytest.mark.asyncio
async def test_frozen_endpoint_verify_uses_snapshot_for_custom_purposes(paths, backend: FakeBackend) -> None:
    _settings, _store, config, _profile = _config(paths)
    config.save_one_key("sk-base", "ws-test")
    config.save_manual("chat", base_url="https://first.example/v1", model="model-first", api_key="sk-first")
    config.save_manual("image", base_url="https://img-first.example/v1", model="image-first", api_key="sk-img-first")
    chat_ep = config.endpoint("chat")
    chat_ticket = config.verification_ticket("chat")
    image_ep = config.endpoint("image")
    image_ticket = config.verification_ticket("image")

    client = ModelClient(config, transport=httpx.MockTransport(backend.handler))
    try:
        ok, message = await client.verify("chat", endpoint=chat_ep)
        assert ok is True, message
        request = backend.requests[-1]
        assert request["url"] == "https://first.example/v1/chat/completions"
        assert request["headers"]["authorization"] == "Bearer sk-first"
        assert request["body"]["model"] == "model-first"
        config.save_manual("chat", base_url="https://second.example/v1", model="model-second", api_key="sk-second")
        assert config.commit_verification(chat_ticket, True, message) is False

        ok, message = await client.verify("image", endpoint=image_ep)
        assert ok is True, message
        request = backend.requests[-1]
        assert request["url"] == "https://img-first.example/v1/chat/completions"
        assert request["headers"]["authorization"] == "Bearer sk-img-first"
        assert request["body"]["model"] == "image-first"
        config.save_manual("image", base_url="https://img-second.example/v1", model="image-second", api_key="sk-img-second")
        assert config.commit_verification(image_ticket, True, message) is False

        # 已发送的结果不能写回新配置，尚未发送的旧快照也不能再使用。
        for frozen in (chat_ep, image_ep):
            with pytest.raises(AdmissionDenied):
                await client.verify(frozen.purpose, endpoint=frozen)
        assert len(backend.requests) == 2

        # 不传 endpoint 的既有调用仍使用当前配置
        ok, message = await client.verify("chat")
        assert ok is True, message
        request = backend.requests[-1]
        assert request["url"] == "https://second.example/v1/chat/completions"
        assert request["headers"]["authorization"] == "Bearer sk-second"
        assert request["body"]["model"] == "model-second"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_frozen_endpoint_verify_uses_snapshot_for_bailian_purposes(paths, backend: FakeBackend) -> None:
    _settings, _store, config, _profile = _config(paths)
    config.save_one_key("sk-base", "ws-test")
    config.save_manual("embedding", extra={"dimensions": 4})
    embed_ep = config.endpoint("embedding")
    embed_ticket = config.verification_ticket("embedding")
    rerank_ep = config.endpoint("rerank")
    rerank_ticket = config.verification_ticket("rerank")
    config.save_manual("tts", model="qwen-audio-3.1-tts-next")
    tts_ep = config.endpoint("tts")
    tts_ticket = config.verification_ticket("tts")
    config.set_tts_consent(True)

    client = ModelClient(
        config,
        transport=httpx.MockTransport(backend.handler),
        reference_loader=lambda tone: (wav_bytes(), "audio/wav", "ref"),
    )
    try:
        ok, message = await client.verify("embedding", endpoint=embed_ep)
        assert ok is True and "维度 4" in message, message
        request = backend.requests[-1]
        assert request["url"] == DASHSCOPE_COMPAT + "/embeddings"
        assert request["headers"]["authorization"] == "Bearer sk-base"
        assert request["body"]["model"] == "text-embedding-v4"
        assert request["body"]["dimensions"] == 4
        config.save_manual("embedding", model="embed-new", extra={"dimensions": 8})
        assert config.commit_verification(embed_ticket, True, message) is False

        ok, message = await client.verify("rerank", endpoint=rerank_ep)
        assert ok is True, message
        request = backend.requests[-1]
        assert request["url"] == DASHSCOPE_RERANK
        assert request["headers"]["authorization"] == "Bearer sk-base"
        assert request["body"]["model"] == "qwen3.7-text-rerank"
        config.save_manual("rerank", model="rerank-new")
        assert config.commit_verification(rerank_ticket, True, message) is False

        ok, message = await client.verify("tts", endpoint=tts_ep)
        assert ok is True, message
        request = backend.requests[-1]
        assert request["url"] == (
            "https://ws-test.cn-beijing.maas.aliyuncs.com/api/v1/services/audio/tts/SpeechSynthesizer"
        )
        assert request["headers"]["authorization"] == "Bearer sk-base"
        assert request["body"]["model"] == "qwen-audio-3.1-tts-next"
        config.save_manual(
            "tts", provider="bailian", workspace_id="ws-new", model="tts-new", api_key="sk-tts-new",
        )
        assert config.commit_verification(tts_ticket, True, message) is False

        for frozen in (embed_ep, rerank_ep, tts_ep):
            with pytest.raises(AdmissionDenied):
                await client.verify(frozen.purpose, endpoint=frozen)
        assert len(backend.requests) == 3

        # 不传 endpoint 时按当前配置校验
        ok, message = await client.verify("tts")
        assert ok is True, message
        request = backend.requests[-1]
        assert request["url"] == (
            "https://ws-new.cn-beijing.maas.aliyuncs.com/api/v1/services/audio/tts/SpeechSynthesizer"
        )
        assert request["headers"]["authorization"] == "Bearer sk-tts-new"
        assert request["body"]["model"] == "tts-new"
    finally:
        await client.close()


def test_settings_store_uses_shared_schema_and_preserves_on_failure(paths) -> None:
    profile = paths.ensure_active_profile()
    store = SettingsStore(profile.settings_file)
    before = store.data
    with pytest.raises(SettingsValidationError):
        store.update({"schema_version": 2})
    assert store.data == before
    assert not profile.settings_file.exists()
    with pytest.raises(SettingsValidationError):
        store.update({"models": {"chat": {"unknown": 1}}})
    assert store.data == before
    assert not profile.settings_file.exists()

    store.save(build_default_settings())
    assert profile.settings_file.is_file()
    store.update({"models": {"embedding": {"base_url": "https://legacy.example/v1"}}})
    assert store.get("models.embedding.base_url") == "https://legacy.example/v1"
    valid = copy.deepcopy(store.data)
    valid["schema_version"] = 1
    validate_settings(valid, reference_stems=reference_audio_stems(profile.settings_file))
    with pytest.raises(SettingsValidationError):
        store.save({"models": {"chat": {"base_url": 123}}})
    assert store.get("models.chat.base_url") == DASHSCOPE_COMPAT


def test_manual_save_single_atomic_write_and_first_write_failure_keeps_old_state(paths, monkeypatch) -> None:
    _settings, store, config, profile = _config(paths)
    config.save_one_key("sk-base", "ws-test")
    config.save_manual("chat", base_url="https://old.example/v1", model="old-model", api_key="sk-old")
    config.set_verification("chat", True, "ok")
    before_status = config.status()
    before_settings = profile.settings_file.read_bytes()
    before_secrets = (paths.secrets_dir / "secrets.json").read_bytes()
    real_write = settings_module.write_json_atomic
    writes: list[dict[str, Any]] = []

    def failing_write(path, payload):
        writes.append(payload)
        raise OSError("disk full")

    monkeypatch.setattr(settings_module, "write_json_atomic", failing_write)
    with pytest.raises(OSError):
        config.save_manual("chat", base_url="https://new.example/v1", model="new-model", api_key="sk-new")
    assert len(writes) == 1
    assert profile.settings_file.read_bytes() == before_settings
    assert (paths.secrets_dir / "secrets.json").read_bytes() == before_secrets
    assert config.status() == before_status
    assert config.endpoint("chat").api_key == "sk-old"
    assert config.status()["purposes"]["chat"]["verified"] is True
    assert store.bound_url("chat") == "https://old.example/v1"

    writes.clear()

    def counting_write(path, payload):
        writes.append(payload)
        real_write(path, payload)

    monkeypatch.setattr(settings_module, "write_json_atomic", counting_write)
    config.save_manual("chat", base_url="https://new.example/v1", model="new-model", api_key="sk-new")
    assert len(writes) == 1
    saved = json.loads(profile.settings_file.read_text(encoding="utf-8"))
    assert saved["models"]["chat"]["base_url"] == "https://new.example/v1"
    assert saved["models"]["chat"]["model"] == "new-model"
    assert "chat" not in (saved.get("verification") or {})
    assert config.status()["purposes"]["chat"]["verified"] is False
    assert config.endpoint("chat").api_key == "sk-new"


def test_clear_key_single_atomic_write_and_failure_keeps_key_and_verification(paths, monkeypatch) -> None:
    _settings, store, config, profile = _config(paths)
    config.save_one_key("sk-base", "ws-test")
    config.save_manual("chat", base_url="https://old.example/v1", model="old-model", api_key="sk-old")
    config.set_verification("chat", True, "ok")
    before_status = config.status()
    before_settings = profile.settings_file.read_bytes()
    before_secrets = (paths.secrets_dir / "secrets.json").read_bytes()
    real_write = settings_module.write_json_atomic
    writes: list[dict[str, Any]] = []

    def failing_write(path, payload):
        writes.append(payload)
        raise OSError("disk full")

    monkeypatch.setattr(settings_module, "write_json_atomic", failing_write)
    with pytest.raises(OSError):
        config.clear_key("chat")
    assert len(writes) == 1
    assert profile.settings_file.read_bytes() == before_settings
    assert (paths.secrets_dir / "secrets.json").read_bytes() == before_secrets
    assert store.has("chat") is True
    assert config.status() == before_status
    assert config.status()["purposes"]["chat"]["verified"] is True

    writes.clear()

    def counting_write(path, payload):
        writes.append(payload)
        real_write(path, payload)

    monkeypatch.setattr(settings_module, "write_json_atomic", counting_write)
    config.clear_key("chat")
    assert len(writes) == 1
    saved = json.loads(profile.settings_file.read_text(encoding="utf-8"))
    assert "chat" not in (saved.get("verification") or {})
    assert store.has("chat") is False
    assert config.status()["purposes"]["chat"]["verified"] is False


def test_one_key_single_atomic_write_and_failure_preserves_keys(paths, monkeypatch) -> None:
    _settings, store, config, profile = _config(paths)
    config.save_one_key("sk-base", "ws-test")
    config.set_verification("chat", True, "ok")
    before_status = config.status()
    before_settings = profile.settings_file.read_bytes()
    before_secrets = (paths.secrets_dir / "secrets.json").read_bytes()
    real_write = settings_module.write_json_atomic
    writes: list[dict[str, Any]] = []

    def failing_write(path, payload):
        writes.append(payload)
        raise OSError("disk full")

    monkeypatch.setattr(settings_module, "write_json_atomic", failing_write)
    with pytest.raises(OSError):
        config.save_one_key("sk-new", "ws-new")
    assert len(writes) == 1
    assert profile.settings_file.read_bytes() == before_settings
    assert (paths.secrets_dir / "secrets.json").read_bytes() == before_secrets
    assert config.status() == before_status
    assert store.bound_url("chat") == DASHSCOPE_COMPAT
    assert config.status()["purposes"]["chat"]["verified"] is True

    writes.clear()

    def counting_write(path, payload):
        writes.append(payload)
        real_write(path, payload)

    monkeypatch.setattr(settings_module, "write_json_atomic", counting_write)
    config.save_one_key("sk-new", "ws-new")
    assert len(writes) == 1
    saved = json.loads(profile.settings_file.read_text(encoding="utf-8"))
    assert saved["verification"] == {}
    assert saved["one_key"] == {"workspace_id": "ws-new"}
    urls = bailian_endpoints("ws-new")
    for purpose in PURPOSES:
        expected = copy.deepcopy(DEFAULT_MODELS[purpose])
        expected["base_url"] = urls[purpose]
        assert saved["models"][purpose] == expected, purpose
    assert config.endpoint("chat").api_key == "sk-new"
    assert all(not item["verified"] for item in config.status()["purposes"].values())


def test_secret_write_failure_after_settings_save_leaves_no_false_verified(paths, monkeypatch) -> None:
    _settings, store, config, profile = _config(paths)
    config.save_one_key("sk-base", "ws-test")
    config.save_manual("chat", base_url="https://same.example/v1", model="old-model", api_key="sk-old")
    config.set_verification("chat", True, "ok")
    assert config.status()["purposes"]["chat"]["verified"] is True
    real_save = store.save

    def failing_save(*args, **kwargs):
        raise SecretError("secret disk unavailable")

    monkeypatch.setattr(store, "save", failing_save)
    with pytest.raises(SecretError) as excinfo:
        config.save_manual("chat", model="new-model", api_key="sk-new")
    assert "密钥" in str(excinfo.value)
    assert "sk-new" not in str(excinfo.value)
    saved = json.loads(profile.settings_file.read_text(encoding="utf-8"))
    assert saved["models"]["chat"]["model"] == "new-model"
    assert "chat" not in (saved.get("verification") or {})
    ep = config.endpoint("chat")
    assert ep.ready is True and ep.api_key == "sk-old"
    assert ep.verified is False
    assert config.status()["purposes"]["chat"]["verified"] is False
    monkeypatch.setattr(store, "save", real_save)

    # 清除密钥时设置先落盘清验证；即使密钥文件删除失败也不保留“已验证”
    config.set_verification("chat", True, "ok")
    real_delete = store.delete

    def failing_delete(purpose):
        raise OSError("secret file locked")

    monkeypatch.setattr(store, "delete", failing_delete)
    with pytest.raises(SecretError) as excinfo:
        config.clear_key("chat")
    assert "密钥" in str(excinfo.value)
    saved = json.loads(profile.settings_file.read_text(encoding="utf-8"))
    assert "chat" not in (saved.get("verification") or {})
    assert store.has("chat") is True
    assert config.status()["purposes"]["chat"]["verified"] is False
    monkeypatch.setattr(store, "delete", real_delete)

    # 一键配置在设置落盘后密钥写入失败：验证已全部清除，不会假称已验证
    monkeypatch.setattr(store, "save", failing_save)
    with pytest.raises(SecretError) as excinfo:
        config.save_one_key("sk-once", "ws-once")
    assert "密钥" in str(excinfo.value)
    saved = json.loads(profile.settings_file.read_text(encoding="utf-8"))
    assert saved["verification"] == {}
    assert saved["one_key"] == {"workspace_id": "ws-once"}
    assert all(not item["verified"] for item in config.status()["purposes"].values())


def test_persisted_verified_not_trusted_after_external_key_change_or_restore(paths) -> None:
    _settings, store, config, profile = _config(paths)
    config.save_one_key("sk-base", "ws-test")
    custom_url = "https://bound.example/v1"
    config.save_manual("chat", base_url=custom_url, model="bound-model", api_key="sk-A")
    ticket = config.verification_ticket("chat")
    assert config.commit_verification(ticket, True, "连接正常") is True
    assert config.status()["purposes"]["chat"]["verified"] is True
    verified_settings = profile.settings_file.read_bytes()
    text = verified_settings.decode("utf-8")
    assert "sk-A" not in text
    assert hashlib.sha256(b"sk-A").hexdigest() not in text

    # 外部直接更换同一地址的密钥（不经过配置服务）：旧验证不得继续显示为通过
    store.save("chat", "sk-B", custom_url)
    assert config.model_cfg("chat")["model"] == "bound-model"
    assert config.endpoint("chat").api_key == "sk-B"
    assert config.status()["purposes"]["chat"]["ready"] is True
    assert config.status()["purposes"]["chat"]["verified"] is False

    # 重新验证后可恢复通过
    ticket2 = config.verification_ticket("chat")
    assert config.commit_verification(ticket2, True, "连接正常") is True
    assert config.status()["purposes"]["chat"]["verified"] is True

    # 恢复带旧验证 ok=true 的设置文件（属于密钥 A），当前密钥为 B：运行时不信任该布尔值
    profile.settings_file.write_bytes(verified_settings)
    restored = ModelConfigService(SettingsStore(profile.settings_file), store)
    ep = restored.endpoint("chat")
    assert ep.ready is True and ep.api_key == "sk-B"
    info = restored.status()["purposes"]["chat"]
    assert info["ready"] is True
    assert info["verified"] is False


def test_manual_save_rebuilds_legacy_purpose_cfg_and_preserves_other_purposes(paths) -> None:
    _settings, store, config, profile = _config(paths)
    config.save_one_key("sk-base", "ws-test")
    config.save_manual("embedding", model="text-embedding-v4", extra={"dimensions": 4})
    config.save_manual(
        "tts",
        model="qwen-audio-3.1-tts-next",
        extra={"format": "mp3", "sample_rate": 24000, "channels": 2, "rate": 1.25},
    )
    raw = json.loads(profile.settings_file.read_text(encoding="utf-8"))
    raw["models"]["chat"]["dimensions"] = 1024
    raw["models"]["chat"]["format"] = "mp3"
    raw["models"]["function"]["sample_rate"] = 16000
    profile.settings_file.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    config2 = ModelConfigService(SettingsStore(profile.settings_file), store)
    before_other = copy.deepcopy(config2.settings.data["models"]["tts"])
    before_embedding = copy.deepcopy(config2.settings.data["models"]["embedding"])
    assert config2.model_cfg("chat")["dimensions"] == 1024
    ep = config2.endpoint("chat")
    assert ep.ready is False and "未知字段" in ep.reason
    assert config2.endpoint("function").ready is False

    # 显式保存重建该用途：旧不兼容字段移除，只保留当前允许且合法的值
    config2.save_manual("chat", model="recovered-chat")
    saved = json.loads(profile.settings_file.read_text(encoding="utf-8"))
    assert set(saved["models"]["chat"]) <= MODEL_CONFIG_KEYS
    assert "dimensions" not in saved["models"]["chat"] and "format" not in saved["models"]["chat"]
    assert saved["models"]["chat"]["model"] == "recovered-chat"
    assert saved["models"]["chat"]["base_url"] == DASHSCOPE_COMPAT
    assert saved["models"]["chat"]["api_style"] == "openai"
    chat = config2.status()["purposes"]["chat"]
    assert chat["ready"] is True and chat["verified"] is False and chat["provider"] == "openai_compatible"
    # 手动保存只动目标用途，其他用途保持原样（包括尚未修复的旧字段）
    assert saved["models"]["tts"] == before_other
    assert saved["models"]["embedding"] == before_embedding
    assert saved["models"]["function"]["sample_rate"] == 16000
    assert config2.endpoint("function").ready is False

    config2.save_manual("embedding", model="embedding-new")
    embedding_cfg = config2.model_cfg("embedding")
    assert embedding_cfg["dimensions"] == 4 and embedding_cfg["model"] == "embedding-new"
    config2.save_manual("tts", model="tts-new")
    tts_cfg = config2.model_cfg("tts")
    assert (tts_cfg["format"], tts_cfg["sample_rate"], tts_cfg["channels"], tts_cfg["rate"]) == (
        "mp3", 24000, 2, 1.25
    )
    assert config2.status()["purposes"]["tts"]["ready"] is True


def test_one_key_replaces_legacy_incompatible_fields_for_all_purposes(paths) -> None:
    _settings, store, config, profile = _config(paths)
    config.save_one_key("sk-base", "ws-test")
    config.set_verification("chat", True, "ok")
    raw = json.loads(profile.settings_file.read_text(encoding="utf-8"))
    raw["models"]["chat"]["dimensions"] = 1024
    raw["models"]["function"]["format"] = "wav"
    raw["models"]["image"]["channels"] = 2
    raw["models"]["rerank"]["sample_rate"] = 16000
    raw["models"]["embedding"]["dimensions"] = 4
    raw["models"]["tts"]["format"] = "mp3"
    raw["models"]["tts"]["rate"] = 1.5
    raw["verification"] = {"chat": {"ok": True, "message": "old", "at": "2026-01-01T00:00:00+00:00"}}
    profile.settings_file.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    config2 = ModelConfigService(SettingsStore(profile.settings_file), store)
    assert config2.model_cfg("chat")["dimensions"] == 1024
    assert config2.endpoint("chat").ready is False
    config2.save_one_key("sk-one", "ws-one")
    saved = json.loads(profile.settings_file.read_text(encoding="utf-8"))
    urls = bailian_endpoints("ws-one")
    for purpose in PURPOSES:
        expected = copy.deepcopy(DEFAULT_MODELS[purpose])
        expected["base_url"] = urls[purpose]
        assert saved["models"][purpose] == expected, purpose
        assert set(saved["models"][purpose]) <= MODEL_CONFIG_KEYS
        assert saved["models"][purpose]["api_style"] == DEFAULT_MODELS[purpose]["api_style"]
    assert saved["verification"] == {}
    assert saved["one_key"] == {"workspace_id": "ws-one"}
    for purpose in PURPOSES:
        info = config2.status()["purposes"][purpose]
        assert info["ready"] is True and info["verified"] is False, (purpose, info)


@pytest.mark.asyncio
async def test_frozen_tts_verify_uses_snapshot_audio_params(paths, backend: FakeBackend) -> None:
    _settings, _store, config, _profile = _config(paths)
    config.save_one_key("sk-base", "ws-test")
    config.save_manual(
        "tts", model="qwen-audio-3.1-tts-next",
        extra={"format": "mp3", "sample_rate": 24000, "channels": 2, "rate": 1.25},
    )
    ep = config.endpoint("tts")
    extra = dict(ep.extra or {})
    assert (extra["format"], extra["sample_rate"], extra["channels"], extra["rate"]) == ("mp3", 24000, 2, 1.25)
    ticket = config.verification_ticket("tts")
    config.set_tts_consent(True)
    client = ModelClient(
        config,
        transport=httpx.MockTransport(backend.handler),
        reference_loader=lambda tone: (wav_bytes(), "audio/wav", "ref"),
    )
    try:
        ok, message = await client.verify("tts", endpoint=ep)
        assert ok is True, message
        request = backend.requests[-1]
        assert request["url"] == (
            "https://ws-test.cn-beijing.maas.aliyuncs.com/api/v1/services/audio/tts/SpeechSynthesizer"
        )
        assert request["body"]["model"] == "qwen-audio-3.1-tts-next"
        payload = request["body"]["input"]
        assert (payload["format"], payload["sample_rate"], payload["channels"], payload["rate"]) == (
            "mp3", 24000, 2, 1.25
        )
        config.save_manual("tts", extra={"format": "wav", "sample_rate": 48000, "channels": 1, "rate": 0.8})
        assert config.commit_verification(ticket, True, message) is False
        with pytest.raises(AdmissionDenied):
            await client.verify("tts", endpoint=ep)
        assert len(backend.requests) == 1

        ok, message = await client.verify("tts")
        assert ok is True, message
        payload = backend.requests[-1]["body"]["input"]
        assert (payload["format"], payload["sample_rate"], payload["channels"], payload["rate"]) == (
            "wav", 48000, 1, 0.8
        )
    finally:
        await client.close()
