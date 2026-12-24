from __future__ import annotations

import asyncio
import base64
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
import io
import ipaddress
import json
import logging
import socket
from urllib.parse import urljoin
from urllib.parse import urlparse
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from typing import Any

from websockets.exceptions import WebSocketException
import httpx
import numpy as np
from PIL import Image

from agentluo_lite.infrastructure.models.config import PURPOSES, Endpoint, ModelConfigService
from agentluo_lite.infrastructure.models.flash import FlashError, FlashVoice, stream_pcm
from agentluo_lite.infrastructure.models.registry import FLASH_MODEL
from agentluo_lite.infrastructure.tts_timing import TtsTiming

log = logging.getLogger(__name__)


class ModelError(RuntimeError):
    """外部模型调用失败；消息不包含密钥或用户正文。"""


class ModelNotReady(ModelError):
    """模型用途尚未配置完整。"""


class AdmissionDenied(ModelNotReady):
    """当前任务失去外发资格，不把它记为模型验证失败。"""


class ReadAloudDisabled(AdmissionDenied):
    """用户关闭了朗读授权或自动朗读，交付台词时仅保留文字。"""


# 同一操作派生的任务继承该代次，前台恢复只能放行新操作。
_operation_epoch: ContextVar[int | None] = ContextVar("lite_outbound_epoch")


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get("type") in {"text", "output_text"}:
                parts.append(str(part.get("text", "")))
        return "".join(parts)
    return ""


def _openai_url(base: str, leaf: str) -> str:
    base = base.rstrip("/")
    if leaf == "chat/completions" and base.endswith("/chat/completions"):
        return base
    if leaf == "embeddings" and base.endswith("/embeddings"):
        return base
    return f"{base}/{leaf}"


def _http_error(purpose: str, status: int) -> ModelError:
    # 服务商可能在任意错误字段回显密钥或用户原文。验证结果会持久化，仅使用本地提示。
    hint = {
        400: "请检查模型和请求参数",
        401: "请检查 API Key",
        403: "请检查服务权限和业务空间",
        404: "请检查服务地址和模型名称",
        429: "请检查调用额度或稍后重试",
    }.get(status, "请稍后重试" if status >= 500 else "请检查服务配置")
    return ModelError(f"{purpose} 调用失败（HTTP {status}）：{hint}")


class ModelClient:
    """六类用途的直连模型客户端（OpenAI 兼容、DashScope 重排、百炼音频生成）。"""

    def __init__(
        self,
        config: ModelConfigService,
        *,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        flash_voice: FlashVoice | None = None,
        admission: Callable[[], int | None] | None = None,
        exiting: Callable[[], bool] | None = None,
        reference_loader: Callable[[str], tuple[bytes, str, str]] | None = None,
    ) -> None:
        self.config = config
        self._owns = client is None
        self._transport = transport
        self._client: httpx.AsyncClient | None = client
        self._download_client: httpx.AsyncClient | None = None
        self.reference_loader = reference_loader
        self.flash_voice = flash_voice
        self._admission = admission
        self._exiting = exiting
        self._automatic_read = ContextVar("automatic_read", default=False)
        self._active_requests = 0
        self._closed = False

    def begin_operation(self) -> None:
        """独立命令或新一轮调度开始时调用。离线操作仍可执行。"""
        if self._admission is not None:
            _operation_epoch.set(self._admission())

    @contextmanager
    def automatic_read(self) -> Iterator[None]:
        """仅自动朗读及其子任务依赖自动开关，不影响并发的手动验证和注册。"""
        token = self._automatic_read.set(True)
        try:
            yield
        finally:
            self._automatic_read.reset(token)

    def _admit(self, ep: Endpoint) -> None:
        # 退出排空期间客户端仍然打开，已获操作许可的任务也不能发起下一次请求。
        if self._closed or (self._exiting is not None and self._exiting()):
            raise AdmissionDenied("应用正在退出或档案已关闭，已停止发送")
        self.check_binding(ep)
        if ep.purpose == "tts":
            if not self.config.tts_consent():
                raise ReadAloudDisabled("未授权朗读，已停止发送")
            if self._automatic_read.get() and not self.config.auto_read():
                raise ReadAloudDisabled("自动朗读已关闭，已停止发送")
        if self._admission is None:
            return
        epoch = self._admission()
        try:
            expected = _operation_epoch.get()
        except LookupError:
            # 直接调用模型的临时任务，没有上层调度时在首次外发绑定。
            _operation_epoch.set(epoch)
            expected = epoch
        if epoch is None or epoch < 0 or epoch != expected:
            raise AdmissionDenied("应用已切至后台或档案已切换，已停止发送")

    def check_binding(self, ep: Endpoint) -> None:
        # 验证结果等显示字段可能在请求期间变化，只有实际外发配置参与比对。
        live = self.config.endpoint(ep.purpose)
        if not live.ready or (live.base_url, live.model, live.api_key, live.extra) != (
            ep.base_url, ep.model, ep.api_key, ep.extra
        ):
            raise AdmissionDenied("模型配置已变更，已停止发送")

    def _check_recall(self, endpoint: Endpoint | None, confirmed: bool) -> None:
        # 只有单独确认的建索引和固定文本验证可以在关闭自动回忆时使用其冻结端点。
        if confirmed and endpoint is not None:
            return
        if not self.config.settings.get("memory.recall_enabled", False):
            raise AdmissionDenied("长期回忆已关闭，已停止发送")

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._closed:
            raise ModelError("模型客户端已关闭")
        if self._client is None:
            self._client = httpx.AsyncClient(transport=self._transport, follow_redirects=False)
        return self._client

    @property
    def http(self) -> httpx.AsyncClient:
        return self._ensure_client()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._download_client is not None:
            try:
                await self._download_client.aclose()
            except Exception:  # noqa: BLE001
                pass
            self._download_client = None
        if self._owns and self._client is not None:
            await self._client.aclose()

    def _downloader(self) -> httpx.AsyncClient:
        if self._closed:
            raise ModelError("模型客户端已关闭")
        if self._download_client is None:
            self._download_client = httpx.AsyncClient(transport=self._transport, follow_redirects=False)
        return self._download_client

    @staticmethod
    def _is_public_address(value: str) -> bool:
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            return False
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        return bool(
            address.is_global
            and not address.is_private
            and not address.is_loopback
            and not address.is_link_local
            and not address.is_multicast
            and not address.is_reserved
            and not address.is_unspecified
        )

    async def _validate_audio_url(self, url: str) -> None:
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ModelError("TTS 返回的音频地址不受支持（仅允许 HTTPS 公网地址）")
        try:
            port = parsed.port or 443
        except ValueError as exc:
            raise ModelError("TTS 返回的音频端口非法") from exc
        host = parsed.hostname.rstrip(".").lower()
        if not host or host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
            raise ModelError("TTS 返回的音频地址不是公网地址")
        try:
            literal = ipaddress.ip_address(host)
            addresses = [str(literal)]
        except ValueError:
            try:
                infos = await asyncio.to_thread(socket.getaddrinfo, host, port, 0, socket.SOCK_STREAM)
            except OSError as exc:
                raise ModelError("TTS 返回的音频地址无法解析") from exc
            addresses = []
            for info in infos:
                try:
                    addresses.append(str(info[4][0]))
                except (IndexError, TypeError):
                    continue
        if not addresses or any(not self._is_public_address(item) for item in addresses):
            raise ModelError("TTS 返回的音频地址指向非公网或受限地址")

    async def _download_audio(self, url: str, *, endpoint: Endpoint, max_bytes: int = 40 * 1024 * 1024) -> bytes:
        current = url
        for _hop in range(4):
            self._admit(endpoint)
            await self._validate_audio_url(current)
            self._admit(endpoint)
            try:
                async with self._downloader().stream("GET", current, timeout=120.0) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location:
                            raise ModelError("TTS 音频下载重定向缺少地址")
                        current = urljoin(current, location)
                        continue
                    if response.status_code >= 400:
                        raise ModelError(f"下载合成音频失败（HTTP {response.status_code}）")
                    content_type = (response.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                    if not (
                        content_type.startswith("audio/")
                        or content_type in {"application/octet-stream", "binary/octet-stream"}
                    ):
                        raise ModelError("TTS 音频下载返回了非音频响应")
                    declared = response.headers.get("content-length")
                    if declared:
                        try:
                            if int(declared) > max_bytes:
                                raise ModelError("TTS 音频文件过大")
                        except ValueError:
                            pass
                    buffer = bytearray()
                    async for chunk in response.aiter_bytes(64 * 1024):
                        if len(buffer) + len(chunk) > max_bytes:
                            raise ModelError("TTS 音频文件过大")
                        buffer.extend(chunk)
                    return bytes(buffer)
            except ModelError:
                raise
            except httpx.TimeoutException as exc:
                raise ModelError("下载合成音频失败或超时") from exc
            except httpx.HTTPError as exc:
                raise ModelError("下载合成音频失败或超时") from exc
        raise ModelError("TTS 音频下载重定向次数过多")

    def endpoint(self, purpose: str) -> Endpoint:
        ep = self.config.endpoint(purpose)
        if not ep.ready or not ep.api_key:
            raise ModelNotReady(f"{purpose} 尚未就绪：{ep.reason or '缺少配置'}")
        return ep

    def _resolve_endpoint(self, purpose: str, endpoint: Endpoint | None) -> Endpoint:
        """使用显式传入的冻结端点，或读取当前配置；不做全局覆盖。"""
        ep = endpoint if endpoint is not None else self.endpoint(purpose)
        if ep.purpose != purpose:
            raise ModelError(f"端点用途不匹配：{purpose}")
        if not ep.ready or not ep.api_key:
            raise ModelNotReady(f"{purpose} 尚未就绪：{ep.reason or '缺少配置'}")
        return ep

    def _headers(self, ep: Endpoint, *, accept: str = "application/json") -> dict[str, str]:
        return {
            "Authorization": f"Bearer {ep.api_key}",
            "Content-Type": "application/json",
            "Accept": accept,
        }

    async def _request_json(
        self,
        ep: Endpoint,
        url: str,
        payload: dict[str, Any],
        *,
        timeout: float = 120.0,
        retries: int = 0,
        timing: TtsTiming | None = None,
    ) -> dict[str, Any]:
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            self._admit(ep)
            try:
                response = await self.http.post(
                    url, json=payload, headers=self._headers(ep), timeout=timeout,
                    extensions={"trace": timing.trace_http} if timing else None,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < retries:
                    await asyncio.sleep(0.4 * (attempt + 1))
                    continue
                raise ModelError(f"{ep.purpose} 网络失败或超时（{type(exc).__name__}）") from exc
            if response.status_code >= 400:
                error = _http_error(ep.purpose, response.status_code)
                if response.status_code in {408, 409, 429, 500, 502, 503, 504} and attempt < retries:
                    await asyncio.sleep(0.4 * (attempt + 1))
                    continue
                raise error
            try:
                data = response.json()
            except ValueError as exc:
                raise ModelError(f"{ep.purpose} 返回了非 JSON 响应") from exc
            if not isinstance(data, dict):
                raise ModelError(f"{ep.purpose} 响应格式非法")
            if data.get("error"):
                raise ModelError(f"{ep.purpose} 返回错误，请检查模型配置和服务权限")
            return data
        raise ModelError(f"{ep.purpose} 调用失败（{type(last_exc).__name__ if last_exc else '未知错误'}）")

    # ---------- 文本对话 ----------
    def _chat_payload(
        self,
        ep: Endpoint,
        messages: list[dict[str, Any]],
        *,
        temperature: float | None,
        top_p: float | None,
        max_tokens: int | None,
        json_mode: bool,
        stream: bool,
        extra_body: dict[str, Any] | None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"model": ep.model, "messages": messages}
        for key, value in (("temperature", temperature), ("top_p", top_p), ("max_tokens", max_tokens)):
            if value is not None:
                payload[key] = value
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        if stream:
            payload["stream"] = True
        if isinstance(extra_body, dict):
            payload.update(extra_body)
        return payload

    async def chat(
        self,
        purpose: str,
        messages: list[dict[str, Any]],
        *,
        temperature: float | None = 0.7,
        top_p: float | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
        extra_body: dict[str, Any] | None = None,
        timeout: float = 120.0,
        endpoint: Endpoint | None = None,
    ) -> str:
        ep = self._resolve_endpoint(purpose, endpoint)
        url = _openai_url(ep.base_url, "chat/completions")
        payload = self._chat_payload(
            ep, messages, temperature=temperature, top_p=top_p, max_tokens=max_tokens,
            json_mode=json_mode, stream=False, extra_body=extra_body,
        )
        data = await self._request_json(ep, url, payload, timeout=timeout)
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ModelError(f"{purpose} 响应缺少 choices")
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        text = _content_text(message.get("content") if isinstance(message, dict) else None)
        if not text.strip():
            raise ModelError(f"{purpose} 返回空内容")
        return text

    async def chat_stream(
        self,
        purpose: str,
        messages: list[dict[str, Any]],
        *,
        temperature: float | None = 0.7,
        top_p: float | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
        extra_body: dict[str, Any] | None = None,
        timeout: float = 120.0,
        endpoint: Endpoint | None = None,
    ) -> AsyncIterator[str]:
        ep = self._resolve_endpoint(purpose, endpoint)
        url = _openai_url(ep.base_url, "chat/completions")
        payload = self._chat_payload(
            ep, messages, temperature=temperature, top_p=top_p, max_tokens=max_tokens,
            json_mode=json_mode, stream=True, extra_body=extra_body,
        )
        headers = self._headers(ep, accept="text/event-stream")
        yielded = False
        finish_reason: str | None = None
        saw_done = False
        try:
            self._admit(ep)
            async with self.http.stream("POST", url, json=payload, headers=headers, timeout=timeout) as response:
                if response.status_code >= 400:
                    raise _http_error(purpose, response.status_code)
                async for raw_line in response.aiter_lines():
                    line = raw_line.strip()
                    if not line or line.startswith(":") or not line.startswith("data:"):
                        continue
                    data_text = line[5:].strip()
                    if data_text == "[DONE]":
                        saw_done = True
                        break
                    try:
                        chunk = json.loads(data_text)
                    except json.JSONDecodeError as exc:
                        raise ModelError(f"{purpose} 流式响应包含非法 JSON") from exc
                    if isinstance(chunk, dict) and chunk.get("error"):
                        raise ModelError(f"{purpose} 流式错误，请检查模型配置和服务权限")
                    choices = chunk.get("choices") if isinstance(chunk, dict) else None
                    if not isinstance(choices, list) or not choices:
                        continue
                    choice = choices[0] if isinstance(choices[0], dict) else {}
                    delta = choice.get("delta") or {}
                    text = _content_text(delta.get("content"))
                    if text:
                        yielded = True
                        yield text
                    if choice.get("finish_reason"):
                        finish_reason = str(choice["finish_reason"])
        except httpx.TimeoutException as exc:
            raise ModelError(f"{purpose} 流式请求超时") from exc
        except httpx.TransportError as exc:
            raise ModelError(f"{purpose} 流式连接中断") from exc
        if not yielded:
            raise ModelError(f"{purpose} 流式响应未返回正文")
        if finish_reason is not None and finish_reason not in {"stop", "length"}:
            raise ModelError(f"{purpose} 流式响应异常结束")
        if finish_reason is None and not saw_done:
            raise ModelError(f"{purpose} 流式响应意外中断")

    async def describe_image(
        self, prompt: str, image_data_url: str, *, timeout: float = 120.0, endpoint: Endpoint | None = None
    ) -> str:
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": image_data_url, "detail": "auto"}},
                ],
            }
        ]
        return await self.chat("image", messages, temperature=0.3, max_tokens=1024, timeout=timeout, endpoint=endpoint)

    # ---------- 向量 ----------
    async def embed(
        self, texts: Sequence[str], *, timeout: float = 30.0, endpoint: Endpoint | None = None,
        confirmed: bool = False,
    ) -> list[list[float]]:
        ep = self._resolve_endpoint("embedding", endpoint)
        self._check_recall(endpoint, confirmed)
        items = [str(text) for text in texts]
        if not items:
            return []
        url = _openai_url(ep.base_url, "embeddings")
        payload: dict[str, Any] = {"model": ep.model, "input": items}
        dims = (ep.extra or {}).get("dimensions")
        if dims:
            payload["dimensions"] = int(dims)
        data = await self._request_json(ep, url, payload, timeout=timeout)
        rows = data.get("data")
        if not isinstance(rows, list) or len(rows) != len(items):
            raise ModelError("embedding 返回数量不符")
        indexed: dict[int, list[float]] = {}
        expected_dim = int(dims) if dims else None
        for fallback_index, row in enumerate(rows):
            if not isinstance(row, dict) or not isinstance(row.get("embedding"), list):
                raise ModelError("embedding 响应格式非法")
            index = row.get("index", fallback_index)
            if not isinstance(index, int) or index < 0 or index >= len(items) or index in indexed:
                raise ModelError("embedding 响应 index 非法或重复")
            vector = np.asarray([float(v) for v in row["embedding"]], dtype=np.float64)
            if expected_dim is not None and vector.shape[0] != expected_dim:
                raise ModelError(f"embedding 维度不符：期望 {expected_dim}，实际 {vector.shape[0]}")
            if vector.size == 0 or not np.all(np.isfinite(vector)):
                raise ModelError("embedding 含空值或非有限数值")
            norm = float(np.linalg.norm(vector))
            if norm <= 0:
                raise ModelError("embedding 为零向量")
            indexed[index] = (vector / norm).astype(np.float32).tolist()
        if len(indexed) != len(items):
            raise ModelError("embedding 响应缺少条目")
        return [indexed[index] for index in range(len(items))]

    # ---------- 重排 ----------
    async def rerank(
        self,
        query: str,
        documents: Sequence[str],
        *,
        top_n: int | None = None,
        timeout: float = 30.0,
        endpoint: Endpoint | None = None,
        confirmed: bool = False,
    ) -> list[tuple[int, float]]:
        ep = self._resolve_endpoint("rerank", endpoint)
        self._check_recall(endpoint, confirmed)
        docs = [str(doc) for doc in documents]
        if not docs:
            return []
        url = ep.base_url
        if not url.rstrip("/").endswith("/text-rerank/text-rerank"):
            url = url.rstrip("/") + "/api/v1/services/rerank/text-rerank/text-rerank"
        payload = {
            "model": ep.model,
            "input": {"query": query, "documents": docs},
            "parameters": {"top_n": int(top_n or len(docs)), "return_documents": False},
        }
        data = await self._request_json(ep, url, payload, timeout=timeout)
        results = ((data.get("output") or {}).get("results")) if isinstance(data.get("output"), dict) else None
        if not isinstance(results, list):
            raise ModelError("rerank 响应缺少 results")
        seen: set[int] = set()
        parsed: list[tuple[int, float]] = []
        for item in results:
            if not isinstance(item, dict):
                raise ModelError("rerank 结果格式非法")
            index = item.get("index")
            score = item.get("relevance_score")
            if not isinstance(index, int) or index < 0 or index >= len(docs) or index in seen:
                raise ModelError("rerank 返回了非法或重复索引")
            if not isinstance(score, (int, float)) or not np.isfinite(float(score)):
                raise ModelError("rerank 返回了非法分数")
            seen.add(index)
            parsed.append((index, float(score)))
        return sorted(parsed, key=lambda pair: (-pair[1], pair[0]))

    # ---------- 语音合成 ----------
    async def prepare_flash_voice(self, endpoint: Endpoint) -> str:
        ep = self._resolve_endpoint("tts", endpoint)
        if self._closed or ep.model != FLASH_MODEL or self.flash_voice is None:
            raise ModelError("Flash 朗读配置无效")
        if not self.config.settings.get("tts.enrollment", False) or not self.config.tts_consent():
            error = ReadAloudDisabled if self._automatic_read.get() else ModelError
            raise error("请先允许上传参考音频并注册百炼音色")
        try:
            self._admit(ep)
            return await self.flash_voice.resolve(ep, self._request_json)
        except FlashError as exc:
            raise ModelError(str(exc)) from exc
        except (OSError, ValueError, KeyError) as exc:
            raise ModelError(f"Flash 音色加载失败（{type(exc).__name__}）") from exc

    async def stream_tts(self, text: str, endpoint: Endpoint) -> AsyncIterator[bytes]:
        if not text.strip():
            raise ModelError("Flash 朗读台词为空")
        ep = self._resolve_endpoint("tts", endpoint)
        voice = await self.prepare_flash_voice(ep)
        try:
            async with aclosing(stream_pcm(ep, voice, text, admit=self._admit)) as chunks:
                async for chunk in chunks:
                    yield chunk
        except FlashError as exc:
            raise ModelError(str(exc)) from exc
        except (WebSocketException, OSError, asyncio.TimeoutError, ValueError, KeyError) as exc:
            raise ModelError(f"Flash 音色加载或流式连接失败（{type(exc).__name__}）") from exc

    async def synthesize_tts(
        self,
        text: str,
        reference_audio: bytes,
        reference_mime: str,
        *,
        output_format: str = "wav",
        sample_rate: int = 48000,
        channels: int = 1,
        rate: float = 1.0,
        timeout: float = 300.0,
        endpoint: Endpoint | None = None,
        timing: TtsTiming | None = None,
    ) -> bytes:
        timing = timing or TtsTiming()
        ep = self._resolve_endpoint("tts", endpoint)
        if not text.strip():
            raise ModelError("TTS 文本为空")
        if not reference_audio:
            raise ModelError("缺少参考音频")
        with timing.measure("encode"):
            encoded = base64.b64encode(reference_audio).decode("ascii")
            data_uri = f"data:{reference_mime};base64,{encoded}"
            payload = {
                "model": ep.model,
                "input": {
                    "text_prompt": f"@voice1 说：“{text.strip()}”",
                    "references": [{"audio_data": data_uri}],
                    "format": output_format,
                    "sample_rate": int(sample_rate),
                    "channels": int(channels),
                    "rate": float(rate),
                },
            }
        with timing.measure("request"):
            data = await self._request_json(ep, ep.base_url, payload, timeout=timeout, timing=timing)
        output = data.get("output") or {}
        audio = output.get("audio") or {}
        if output.get("finish_reason") not in (None, "stop"):
            raise ModelError("TTS 未正常完成")
        url = str(audio.get("url") or "").strip()
        raw_b64 = str(audio.get("data") or "").strip()
        if url:
            # 百炼北京区返回带签名的 HTTP 地址。仅升级已知结果域名，保留原始签名串。
            parsed = urlparse(url)
            if parsed.scheme == "http" and parsed.netloc == "dashscope-result-bj.oss-cn-beijing.aliyuncs.com":
                url = "https:" + url[len("http:"):]
            with timing.measure("download"):
                content = await self._download_audio(url, endpoint=ep)
            content_type = "audio/*"
        elif raw_b64:
            try:
                with timing.measure("inline_decode"):
                    content = base64.b64decode(raw_b64)
            except Exception as exc:  # noqa: BLE001
                raise ModelError("TTS 返回的音频数据无法解码") from exc
            content_type = ""
        else:
            raise ModelError("TTS 响应缺少音频地址或数据")
        if not content:
            raise ModelError("TTS 返回空音频")
        if len(content) > 40 * 1024 * 1024:
            raise ModelError("TTS 音频文件过大")
        if "text/" in content_type.lower() or "json" in content_type.lower():
            raise ModelError("TTS 返回了非音频响应")
        return content

    # ---------- 验证 ----------
    async def verify(self, purpose: str, *, endpoint: Endpoint | None = None) -> tuple[bool, str]:
        if purpose not in PURPOSES:
            return False, f"未知用途：{purpose}"
        try:
            ep = self._resolve_endpoint(purpose, endpoint)
            if purpose in {"chat", "function"}:
                await self.chat(
                    purpose,
                    [{"role": "user", "content": "请只回复：OK"}],
                    temperature=0,
                    max_tokens=16,
                    timeout=30,
                    endpoint=ep,
                )
                return True, "连接正常"
            if purpose == "embedding":
                vectors = await self.embed(["连接验证"], timeout=30, endpoint=ep, confirmed=True)
                return True, f"向量正常（维度 {len(vectors[0])}）"
            if purpose == "rerank":
                results = await self.rerank(
                    "连接验证", ["连接验证", "无关文本"], top_n=2, timeout=30, endpoint=ep, confirmed=True
                )
                return True, f"重排正常（返回 {len(results)} 条）"
            if purpose == "image":
                with io.BytesIO() as buf:
                    Image.new("RGB", (128, 128), "blue").save(buf, format="PNG")
                    probe = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
                await self.describe_image("请只回复：图片可用", probe, timeout=30, endpoint=ep)
                return True, "图片理解连接正常"
            if purpose == "tts":
                if ep.model == FLASH_MODEL:
                    size = 0
                    async for chunk in self.stream_tts("你好，我是洛天依。", ep):
                        size += len(chunk)
                    return True, f"流式合成正常（{size} 字节）"
                if self.reference_loader is None:
                    return False, "缺少参考音频"
                audio, mime, _name = self.reference_loader("normal")
                tts_extra = ep.extra or {}
                blob = await self.synthesize_tts(
                    "你好，我是洛天依。",
                    audio,
                    mime,
                    output_format=str(tts_extra.get("format") or "wav"),
                    sample_rate=int(tts_extra.get("sample_rate") or 48000),
                    channels=int(tts_extra.get("channels") or 1),
                    rate=float(tts_extra.get("rate") or 1.0),
                    timeout=300,
                    endpoint=ep,
                )
                return True, f"合成正常（{len(blob)} 字节）"
            return False, f"未知用途：{purpose}"
        except AdmissionDenied:
            raise
        except ModelNotReady as exc:
            return False, str(exc)
        except ModelError as exc:
            return False, str(exc)[:200]
        except Exception as exc:  # noqa: BLE001
            return False, f"验证失败：{type(exc).__name__}"
