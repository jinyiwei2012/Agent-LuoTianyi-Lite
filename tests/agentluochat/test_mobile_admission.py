"""验证移动端休眠、恢复和撤销授权时实际提交给服务商的内容。"""

import asyncio
import json

import httpx
import pytest

from agentluo_lite.infrastructure.models import flash
from agentluo_lite.infrastructure.models.client import AdmissionDenied
from tests.agentluochat.conftest import configure_one_key, make_core


async def test_background_rejects_verification_chat_and_images_without_losing_previous_result(paths, backend):
    epoch = 1
    core = make_core(paths, backend, admission=lambda: epoch)
    try:
        await configure_one_key(core)
        assert (await core.verify_model("chat"))["ok"]
        epoch = None
        with pytest.raises(AdmissionDenied):
            await core.verify_model("chat")
        with pytest.raises(AdmissionDenied):
            await core.client.describe_image("识图", "data:image/png;base64,AA==")
        with pytest.raises(AdmissionDenied):
            await anext(core.client.chat_stream("chat", [{"role": "user", "content": "草稿"}]))
        assert core.config.endpoint("chat").verified
        assert len(backend.requests) == 1
    finally:
        await core.shutdown()


async def test_index_batch_and_child_task_do_not_continue_across_foreground_epochs(paths, backend):
    epoch = 0
    core = make_core(paths, backend, admission=lambda: epoch)
    try:
        await configure_one_key(core)
        client = core.client
        frozen = core.config.endpoint("embedding")
        with pytest.raises(AdmissionDenied):
            await client.embed(["仅冻结端点不代表用户授权"], endpoint=frozen)
        await client.embed(["用户确认的首批记录"], endpoint=frozen, confirmed=True)
        epoch = 2  # 已离开又恢复前台，旧任务仍不得继续上传
        with pytest.raises(AdmissionDenied):
            await asyncio.create_task(client.embed(["第二批记录"], endpoint=frozen, confirmed=True))
        client.begin_operation()
        assert (await core.verify_model("embedding"))["ok"]
        with pytest.raises(AdmissionDenied):
            await client.rerank("当前消息", ["历史原文"])
        await core.clear_model_key("embedding")
        with pytest.raises(AdmissionDenied):
            await client.embed(["旧密钥不再可用"], endpoint=frozen, confirmed=True)
        assert len(backend.requests) == 2
    finally:
        await core.shutdown()


async def test_background_between_download_redirects_stops_follow_up(paths, backend, monkeypatch):
    epoch = 1
    handler = backend.handler

    def pause_after_get(request):
        nonlocal epoch
        if request.method == "GET":
            epoch = None
        return handler(request)

    monkeypatch.setattr(backend, "handler", pause_after_get)
    backend.tts_url = "https://93.184.216.34/redirect-audio"
    core = make_core(paths, backend, admission=lambda: epoch)
    try:
        await configure_one_key(core)
        await core.set_tts_consent(True)
        with pytest.raises(AdmissionDenied):
            await core.verify_model("tts")
        assert backend.get_requests == [backend.tts_url]
    finally:
        await core.shutdown()


@pytest.mark.parametrize("pause", [
    "before_upload", "while_loading", "after_upload", "after_connect", "before_text", "revoke", "desktop_revoke",
    "after_text",
])
async def test_flash_checks_permission_at_each_outbound_step(paths, backend, monkeypatch, pause):
    epoch = 3
    sent = []

    def register(request):
        nonlocal epoch
        sent.append("register")
        if pause == "after_upload":
            epoch = 4
        return httpx.Response(200, json={"output": {"voice_id": "test"}})

    class Socket:
        async def __aenter__(self):
            nonlocal epoch
            sent.append("connect")
            if pause == "after_connect":
                epoch = None
            return self

        async def __aexit__(self, *args):
            pass

        async def send(self, message):
            nonlocal epoch
            header = json.loads(message)["header"]
            self.task_id = header["task_id"]
            sent.append(header["action"])
            if pause == "after_text" and header["action"] == "continue-task":
                epoch = None

        async def recv(self):
            nonlocal epoch
            assert sent[-1] == "run-task"
            if pause == "before_text":
                epoch = None
            if pause in {"revoke", "desktop_revoke"}:
                await core.set_tts_consent(False)
            return json.dumps({"header": {"task_id": self.task_id, "event": "task-started"}})

    monkeypatch.setattr(flash, "connect", lambda *args, **kwargs: Socket())
    monkeypatch.setattr(backend, "handler", register)
    core = make_core(paths, backend, admission=None if pause == "desktop_revoke" else lambda: epoch)
    try:
        await core.save_one_key("test", "ws-test")
        await core.set_tts_consent(True)
        if pause == "before_upload":
            epoch = None
        if pause == "while_loading":
            voice = core.client.flash_voice
            read_bytes = type(voice.reference).read_bytes

            def leave_while_loading(path):
                nonlocal epoch
                data = read_bytes(path)
                if path == voice.reference:
                    epoch = None
                return data

            monkeypatch.setattr(type(voice.reference), "read_bytes", leave_while_loading)
        with pytest.raises(AdmissionDenied):
            await core.verify_model("tts")
        expected = ["register", "connect", "run-task", "continue-task"]
        count = {
            "before_upload": 0, "while_loading": 0, "after_upload": 1, "after_connect": 2,
            "before_text": 3, "revoke": 3, "desktop_revoke": 3, "after_text": 4,
        }
        assert sent == expected[:count[pause]]
    finally:
        await core.shutdown()
