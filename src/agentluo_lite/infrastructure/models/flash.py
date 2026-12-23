"""百炼 Flash 的工作空间音色绑定和单句双向流协议。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlsplit

from websockets.asyncio.client import connect

from agentluo_lite.infrastructure.models.config import Endpoint
from agentluo_lite.infrastructure.platform.paths import write_json_atomic

SAMPLE_RATE = 24000


class FlashError(RuntimeError):
    pass


class FlashVoice:
    """仅在安装目录保存音色绑定，不写入可导出的档案。"""

    def __init__(self, reference: Path, directory: Path) -> None:
        self.reference = reference
        self.directory = directory
        self.lock = asyncio.Lock()

    def binding(self, ep: Endpoint, sample: bytes) -> Path:
        digest = hashlib.sha256(sample)
        digest.update(json.dumps([ep.base_url, ep.model, ep.api_key]).encode())
        return self.directory / (digest.hexdigest() + ".json")

    async def resolve(self, ep: Endpoint, request_json) -> str:
        async with self.lock:
            sample = await asyncio.to_thread(self.reference.read_bytes)
            path = self.binding(ep, sample)
            if path.exists():
                voice = json.loads(path.read_text(encoding="utf8")).get("voice_id")
            else:
                payload = {
                    "model": "voice-enrollment",
                    "input": {
                        "action": "create_voice", "target_model": ep.model, "prefix": "litelively",
                        "audio": "data:audio/wav;base64," + base64.b64encode(sample).decode("ascii"),
                        "language_hints": ["zh"], "max_prompt_audio_length": 25.0,
                    },
                }
                url = ep.base_url.rsplit("/", 1)[0] + "/customization"
                response = await request_json(ep, url, payload, timeout=60)
                voice = (response.get("output") or {}).get("voice_id")
            if not isinstance(voice, str) or not voice.strip():
                raise FlashError("百炼未提供有效的复刻音色编号")
            if not path.exists():
                write_json_atomic(path, {"voice_id": voice})
            return voice


async def stream_pcm(ep: Endpoint, voice: str, text: str) -> AsyncIterator[bytes]:
    """每个连接仅发送一个任务。只有收到服务端完成事件才允许提交缓存。"""
    address = "wss://" + urlsplit(ep.base_url).netloc + "/api-ws/v1/inference"
    task_id = uuid.uuid4().hex
    headers = {"Authorization": f"Bearer {ep.api_key}"}
    async with connect(address, additional_headers=headers, open_timeout=15, close_timeout=1) as socket:
        async def send(action: str, **payload) -> None:
            header = {"action": action, "task_id": task_id, "streaming": "duplex"}
            await socket.send(json.dumps({"header": header, "payload": payload}))

        await send(
            "run-task", task_group="audio", task="tts", function="SpeechSynthesizer", model=ep.model,
            parameters={"text_type": "PlainText", "voice": voice, "format": "pcm", "sample_rate": SAMPLE_RATE},
            input={},
        )
        started = False
        size = 0
        while True:
            frame = await asyncio.wait_for(socket.recv(), timeout=45)
            if isinstance(frame, bytes):
                size += len(frame)
                if not started or not frame or len(frame) % 2 or size > 40 * 1024 * 1024:
                    raise FlashError("百炼返回的流式音频无效或过大")
                yield frame
                continue
            header = json.loads(frame)["header"]
            event = header["event"]
            if header.get("task_id") != task_id:
                raise FlashError("百炼返回的任务编号不匹配")
            if event == "task-started" and not started:
                started = True
                await send("continue-task", input={"text": text})
                await send("finish-task", input={})
            elif event == "task-finished" and size:
                return
            elif event == "task-failed":
                raise FlashError("百炼流式合成失败，请检查模型、音色和业务空间权限")
            elif event != "result-generated":
                raise FlashError("百炼流式任务状态异常或没有音频")
