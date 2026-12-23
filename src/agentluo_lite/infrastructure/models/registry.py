"""六类模型用途、服务商、默认值与地址策略的单一来源。

前 3 类（聊天/功能/图片理解）支持自定义 OpenAI 兼容地址，允许 HTTP/HTTPS 的本地或私有端点；
后 3 类（语音合成/向量化/检索重排）仅支持已适配的百炼 HTTPS 服务。持久化格式不新增 provider
字段，服务商由用途策略与当前地址派生。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from agentluo_lite.infrastructure.platform.secrets import normalize_url

DASHSCOPE_COMPAT = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DASHSCOPE_RERANK = "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
FLASH_MODEL = "qwen-audio-3.1-tts-flash"
TTS_ENDPOINT_TEMPLATE = (
    "https://{workspace_id}.cn-beijing.maas.aliyuncs.com/api/v1/services/audio/tts/SpeechSynthesizer"
)
_WORKSPACE_ID_RE = re.compile(r"[A-Za-z0-9_-]+")


@dataclass(frozen=True)
class ProviderSpec:
    id: str
    label: str


@dataclass(frozen=True)
class PurposeSpec:
    id: str
    label: str
    usage: str
    providers: tuple[ProviderSpec, ...]
    default_model: str
    api_style: str
    default_base_url: str
    url_policy: str  # "custom" | "bailian_compat" | "bailian_rerank" | "bailian_tts"
    extra_defaults: tuple[tuple[str, Any], ...] = ()
    extra_fields: frozenset[str] = frozenset()
    base_url_editable: bool = True
    requires_workspace_id: bool = False


PROVIDER_OPENAI_COMPATIBLE = ProviderSpec(id="openai_compatible", label="OpenAI 兼容服务")
PROVIDER_BAILIAN = ProviderSpec(id="bailian", label="阿里云百炼")

# 偏好字段名由最低层定义，设置默认值、读写与存储模式共同复用
PREFERENCE_KEYS: tuple[str, ...] = ("relationship", "address", "expression", "personality", "background")

# 存档/设置校验允许的模型配置字段全集（与旧备份校验保持同一集合）
MODEL_CONFIG_KEYS = frozenset(
    {"base_url", "model", "api_style", "dimensions", "format", "sample_rate", "channels", "rate"}
)

PURPOSE_SPECS: dict[str, PurposeSpec] = {
    "chat": PurposeSpec(
        id="chat",
        label="聊天",
        usage="根据当前消息、偏好、近期上下文和选入的长期记忆生成回复与主动发言。",
        providers=(PROVIDER_OPENAI_COMPATIBLE,),
        default_model="glm-5.2",
        api_style="openai",
        default_base_url=DASHSCOPE_COMPAT,
        url_policy="custom",
        extra_fields=frozenset({"api_style"}),
        base_url_editable=True,
    ),
    "function": PurposeSpec(
        id="function",
        label="功能（点歌判断/摘要/画像/动态/日记）",
        usage="点歌判断与选曲、摘要、用户画像、记忆整理、动态回复与日记。",
        providers=(PROVIDER_OPENAI_COMPATIBLE,),
        default_model="qwen3.8-flash",
        api_style="openai",
        default_base_url=DASHSCOPE_COMPAT,
        url_policy="custom",
        extra_fields=frozenset({"api_style"}),
        base_url_editable=True,
    ),
    "image": PurposeSpec(
        id="image",
        label="图片理解",
        usage="读取用户发送的图片并生成可供对话使用的图片描述（使用压缩副本）。",
        providers=(PROVIDER_OPENAI_COMPATIBLE,),
        default_model="qwen3-vl-plus",
        api_style="openai",
        default_base_url=DASHSCOPE_COMPAT,
        url_policy="custom",
        extra_fields=frozenset({"api_style"}),
        base_url_editable=True,
    ),
    "tts": PurposeSpec(
        id="tts",
        label="语音合成（朗读）",
        usage="Flash 首次上传活泼独白在百炼创建音色，之后上传台词并流式朗读，可能产生费用。",
        providers=(PROVIDER_BAILIAN,),
        default_model=FLASH_MODEL,
        api_style="bailian_audio",
        default_base_url="",
        url_policy="bailian_tts",
        extra_defaults=(("format", "wav"), ("sample_rate", 24000), ("channels", 1)),
        extra_fields=frozenset({"api_style", "format", "sample_rate", "channels", "rate"}),
        base_url_editable=False,
        requires_workspace_id=True,
    ),
    "embedding": PurposeSpec(
        id="embedding",
        label="文本向量化",
        usage="将个人记忆分片与查询文本转换为向量，用于长期回忆检索。",
        providers=(PROVIDER_BAILIAN,),
        default_model="text-embedding-v4",
        api_style="openai",
        default_base_url=DASHSCOPE_COMPAT,
        url_policy="bailian_compat",
        extra_defaults=(("dimensions", 1024),),
        extra_fields=frozenset({"api_style", "dimensions"}),
        base_url_editable=False,
    ),
    "rerank": PurposeSpec(
        id="rerank",
        label="检索重排",
        usage="按当前话题对候选个人记忆排序，仅发送候选记忆文本。",
        providers=(PROVIDER_BAILIAN,),
        default_model="qwen3.7-text-rerank",
        api_style="dashscope_rerank",
        default_base_url=DASHSCOPE_RERANK,
        url_policy="bailian_rerank",
        extra_fields=frozenset({"api_style"}),
        base_url_editable=False,
    ),
}

PURPOSES: tuple[str, ...] = tuple(PURPOSE_SPECS)
PURPOSE_LABELS: dict[str, str] = {purpose: spec.label for purpose, spec in PURPOSE_SPECS.items()}
PURPOSE_CONFIG_FIELDS: dict[str, frozenset[str]] = {
    purpose: frozenset({"base_url", "model", *spec.extra_fields}) for purpose, spec in PURPOSE_SPECS.items()
}


def _build_default_models() -> dict[str, dict[str, Any]]:
    models: dict[str, dict[str, Any]] = {}
    for purpose, spec in PURPOSE_SPECS.items():
        cfg: dict[str, Any] = {
            "base_url": spec.default_base_url,
            "model": spec.default_model,
            "api_style": spec.api_style,
        }
        cfg.update({key: value for key, value in spec.extra_defaults})
        models[purpose] = cfg
    return models


DEFAULT_MODELS: dict[str, dict[str, Any]] = _build_default_models()


def purpose_spec(purpose: str) -> PurposeSpec:
    spec = PURPOSE_SPECS.get(purpose)
    if spec is None:
        raise ValueError(f"未知模型用途：{purpose}")
    return spec


def provider_descriptors(purpose: str) -> list[dict[str, str]]:
    spec = purpose_spec(purpose)
    return [{"id": provider.id, "label": provider.label} for provider in spec.providers]


def is_provider_allowed(purpose: str, provider: str | None) -> bool:
    spec = purpose_spec(purpose)
    return any(item.id == provider for item in spec.providers)


def validate_workspace_id(workspace_id: Any) -> str:
    """严格校验业务空间编号：只接受字符串，不把任意 JSON 类型强转后放行。"""
    if not isinstance(workspace_id, str):
        raise ValueError("业务空间编号非法：仅允许 1-64 位字母、数字、下划线和连字符")
    if len(workspace_id) > 64 or (workspace_id and not _WORKSPACE_ID_RE.fullmatch(workspace_id)):
        raise ValueError("业务空间编号非法：仅允许 1-64 位字母、数字、下划线和连字符")
    return workspace_id


def bailian_endpoints(workspace_id: str | None) -> dict[str, str]:
    ws = str(workspace_id or "").strip()
    tts_url = TTS_ENDPOINT_TEMPLATE.format(workspace_id=ws) if ws else ""
    return {
        "chat": DASHSCOPE_COMPAT,
        "function": DASHSCOPE_COMPAT,
        "image": DASHSCOPE_COMPAT,
        "tts": tts_url,
        "embedding": DASHSCOPE_COMPAT,
        "rerank": DASHSCOPE_RERANK,
    }


def canonical_url(purpose: str, workspace_id: str | None = None) -> str:
    """已适配服务商（目前仅百炼）的规范地址；自定义地址用途返回空串。"""
    spec = purpose_spec(purpose)
    if spec.url_policy == "bailian_compat":
        return DASHSCOPE_COMPAT
    if spec.url_policy == "bailian_rerank":
        return DASHSCOPE_RERANK
    if spec.url_policy == "bailian_tts":
        return bailian_endpoints(workspace_id)["tts"]
    return ""


def _is_valid_custom_url(url: str) -> bool:
    if len(url) > 500 or any(ch.isspace() or ord(ch) < 32 for ch in url):
        return False
    try:
        parts = urlsplit(url)
        parts.port  # 触发端口合法性校验
    except ValueError:
        return False
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if parts.query or parts.fragment:
        return False
    return True


def validate_url(purpose: str, base_url: str | None, workspace_id: str | None = None) -> str:
    """按用途校验并返回规范地址；空地址表示未配置。"""
    spec = purpose_spec(purpose)
    url = normalize_url(base_url)
    if not url:
        return ""
    if spec.url_policy == "custom":
        if not _is_valid_custom_url(url):
            raise ValueError("服务地址必须是有效的 HTTP(S) 地址（不允许内嵌账号、查询参数或片段）")
        return url
    canonical = canonical_url(purpose, workspace_id)
    if canonical and url == canonical:
        return url
    raise ValueError(f"{spec.label}仅支持已适配的百炼服务地址")


def provider_for(purpose: str, base_url: str | None, workspace_id: str | None = None) -> str | None:
    """由用途策略与当前地址派生服务商；旧的不支持地址返回 None。"""
    spec = purpose_spec(purpose)
    provider_id = spec.providers[0].id
    url = normalize_url(base_url)
    if spec.url_policy == "custom":
        return provider_id if (not url or _is_valid_custom_url(url)) else None
    if not url:
        return provider_id
    canonical = canonical_url(purpose, workspace_id)
    return provider_id if (canonical and url == canonical) else None
