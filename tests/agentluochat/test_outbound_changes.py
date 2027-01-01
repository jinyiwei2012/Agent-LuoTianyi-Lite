"""发出下一次请求前重新判断退出状态、授权、配置和长期回忆材料。"""

import asyncio
import json
import threading

import pytest

from agentluo_lite.character.cognition.prompts import ReplyDraft
from agentluo_lite.infrastructure.models.client import AdmissionDenied, ModelError
from agentluo_lite.infrastructure.storage.vector_index import SQLiteVectorIndex
from agentluo_lite.interaction.chat import timing
from agentluo_lite.interaction.chat.round import ActiveRound
from agentluo_lite.runtime.core import CoreError
from tests.agentluochat.conftest import AutoPlayback, configure_one_key, make_core, wait_until
from tests.agentluochat.test_android_session import make_session


class WaitingSample:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def read_bytes(self):
        self.entered.set()
        assert self.release.wait(10)
        return b"test-sample"


@pytest.mark.parametrize(("mobile", "action"), [
    (False, "exit"), (True, "exit"), (True, "background_exit"), (False, "revoke"), (True, "revoke"),
    (False, "regrant"), (True, "regrant"),
])
async def test_one_key_waiting_for_sample_cannot_register_after_shutdown_or_revocation(paths, backend, mobile, action):
    epoch = 1
    core = make_core(paths, backend, admission=(lambda: epoch) if mobile else None, index_factory=SQLiteVectorIndex)
    sample = WaitingSample()
    core.client.flash_voice.reference = sample
    save = asyncio.create_task(core.save_one_key("test", "ws-test", activate=True))
    try:
        await wait_until(sample.entered.is_set)
        if action in {"revoke", "regrant"}:
            await core.set_tts_consent(False)
            if action == "regrant":
                await core.set_tts_consent(True)
        else:
            if action == "background_exit":
                epoch = None
            stop = asyncio.create_task(core.shutdown())
            await wait_until(lambda: core._exiting)
            assert not stop.done()
        sample.release.set()
        with pytest.raises(CoreError, match="已停止发送"):
            await asyncio.wait_for(save, 5)
        assert not backend.requests
    finally:
        sample.release.set()
        await asyncio.gather(save, return_exceptions=True)
        await asyncio.wait_for(core.shutdown(), 5)


@pytest.mark.parametrize("model", ["next", "flash"])
@pytest.mark.parametrize("change", ["consent", "auto_read", "regrant", "reenable", "clear_key"])
async def test_waiting_for_sample_drops_speech_but_delivers_text(paths, backend, model, change):
    core = make_core(paths, backend)
    sample = WaitingSample()
    events = []
    core.events.subscribe(events.append)
    try:
        if model == "flash":
            await core.save_one_key("test", "ws-test")
            core.client.flash_voice.reference = sample
        else:
            await configure_one_key(core)
            core.chat.delivery.tts_reference_loader = lambda tone: (sample.read_bytes(), "audio/wav", "ref")
        await core.set_tts_consent(True)
        rt = ActiveRound("test", [], tts_endpoint=core.config.automatic_read_endpoint())
        draft = ReplyDraft("保留文字", "保留文字", "normal", "normal")
        task = asyncio.create_task(core.chat.delivery.deliver_say(rt, draft))
        await wait_until(sample.entered.is_set)
        if change in {"consent", "regrant"}:
            await core.set_tts_consent(False)
            if change == "regrant":
                await core.set_tts_consent(True)
        elif change in {"auto_read", "reenable"}:
            await core.set_auto_read(False)
            if change == "reenable":
                await core.set_auto_read(True)
        else:
            await core.clear_model_key("tts")
        sample.release.set()
        await asyncio.wait_for(task, 5)
        assert not backend.requests
        assert [row["content"] for row in core.chat_db.messages_for_round("test")] == ["保留文字"]
        assert [e["message"]["content"] for e in events if e["type"] == "present_segment"] == ["保留文字"]
        assert not any(e["type"] in {"play", "playback.error"} for e in events)
        # 关闭朗读属于正常操作，配置失效仍需明确提示。
        assert any(e["type"] == "tts.error" for e in events) == (change == "clear_key")
        if change in {"reenable", "regrant"}:
            # 同轮后续段落同样失去授权。
            await asyncio.wait_for(core.chat.delivery.deliver_say(rt, draft), 5)
            assert len(core.chat_db.messages_for_round("test")) == 2
            assert not backend.requests
            assert not any(e["type"] in {"play", "tts.error", "playback.error"} for e in events)
        if model == "next" and change == "auto_read":
            assert (await core.verify_model("tts"))["ok"]  # 单独授权的验证不依赖自动朗读。
    finally:
        sample.release.set()
        await core.shutdown()


@pytest.mark.parametrize("setting", ["set_auto_read", "set_tts_consent"])
async def test_renewed_permission_only_allows_the_next_round(paths, backend, monkeypatch, setting):
    handler = backend.handler

    async def toggle_before_first_draft(request):
        response = handler(request)
        if request.method == "POST" and backend.requests[-1]["body"].get("stream") and backend.chat_responses:
            toggle = getattr(core, setting)
            await toggle(False)
            await toggle(True)
        return response

    monkeypatch.setattr(timing, "WAIT_AFTER_INPUT", 0.01)
    monkeypatch.setattr(backend, "handler", toggle_before_first_draft)
    backend.chat_responses.extend(["[中性]旧轮次文字。", "[中性]新轮次文字。"])
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.set_tts_consent(True)
        playback = AutoPlayback(core)
        await core.start()
        for text in ("第一条", "第二条"):
            await core.send_text(text)
            await wait_until(lambda: not core.chat.has_unfinished_work())
        shown = [e["message"]["content"] for e in playback.events if e["type"] == "present_segment"]
        assert shown == ["旧轮次文字。", "新轮次文字。"]
        prompts = [r["body"]["input"]["text_prompt"] for r in backend.requests if "SpeechSynthesizer" in r["url"]]
        assert len(prompts) == 1 and "新轮次文字" in prompts[0] and "旧轮次文字" not in prompts[0]
        assert len(playback.plays) == 1
    finally:
        await core.shutdown()


@pytest.mark.parametrize("mobile", [False, True])
@pytest.mark.parametrize("switch_after", [None, 800, 1200])
async def test_profile_maintenance_never_redirects_a_partial_cycle(
    paths, tmp_path, resources_template, backend, monkeypatch, mobile, switch_after,
):
    original = backend.handler

    async def switch_during_response(request):
        response = original(request)
        if backend.requests[-1]["body"]["max_tokens"] == switch_after:
            await core.save_manual_model("function", base_url="https://replacement.invalid/v1", api_key="replacement")
        return response

    monkeypatch.setattr(backend, "handler", switch_during_response)
    session = make_session(tmp_path / "phone", resources_template, backend) if mobile else None
    core = session.core if session else make_core(paths, backend)
    try:
        if session:
            req = dict(**session.envelope(), op_id="create", command="create_profile", args={})
            assert (await session.request("invoke", req))["ok"]
        await core.save_manual_model("function", base_url="https://original.invalid/v1", api_key="original")
        current = "甲" * 99 + "。" + "乙" * 99 + "。"
        core.chat_db.execute("UPDATE user_profile SET description=? WHERE id=1", (current,))
        for i in range(2):
            core.chat_db.add_message(
                id=str(i), role="user", kind="text", content="我喜欢看星星", status="displayed",
                created_at="2026-03-01T16:30:00+00:00",
            )
        core.maintenance.raw_context_limit = 1
        backend.function_responses.extend([
            "摘要", json.dumps({"add": [{"new": "喜欢看星星", "quote": "喜欢看星星"}], "correct": []}),
            '{"order":[0,1,2]}',
        ])
        result = await core.maintenance.run_cycle(force_profile=True)
        expected = {None: [800, 1200, 400], 800: [800], 1200: [800, 1200]}[switch_after]
        assert [r["body"]["max_tokens"] for r in backend.requests] == expected
        assert all(r["url"] == "https://original.invalid/v1/chat/completions" for r in backend.requests)
        assert result["profile_updated"] == (switch_after is None)
        assert core.chat_db.get_profile()["description"] == (current if switch_after else current[:100] + "喜欢看星星")
    finally:
        await core.shutdown()


async def _generate(core):
    stream = core.chat.generator.stream(
        "round", [{"kind": "text", "content": "你会唱什么歌"}], proactive=False,
        cancelled=lambda: False, notify=lambda *args, **kwargs: None,
    )
    return [part async for part in stream]


async def test_index_confirmation_never_moves_to_a_new_binding_before_dispatch(paths, backend):
    core = make_core(paths, backend, index_factory=SQLiteVectorIndex)
    try:
        await configure_one_key(core)
        await core.memory.write_item(kind="chat", source_type="manual", source_id="old", content="旧配置确认的材料")
        events = []
        core.events.subscribe(events.append)
        assert (await core.start_build_index())["started"]
        await core.save_manual_model("embedding", model="changed-before-dispatch")
        await asyncio.wait_for(core._index_task, 5)
        assert not backend.requests
        assert any(event["type"] == "memory.index_error" for event in events)
        assert (await core.start_build_index())["started"]
        await asyncio.wait_for(core._index_task, 5)
        assert [req["body"]["model"] for req in backend.requests] == ["changed-before-dispatch"]
    finally:
        await core.shutdown()


async def test_delete_during_index_build_stops_sending_the_remaining_snapshot(paths, backend):
    core = make_core(paths, backend, index_factory=SQLiteVectorIndex)
    try:
        await configure_one_key(core)
        for n in range(11):
            await core.memory.write_item(kind="chat", source_type="manual", source_id=str(n), content=f"待处理材料{n}")
        last = core.memory_db.all_chunks()[-1]

        def remove_after_first_batch(state):
            if state["processed"] == 10:
                core.memory.delete_item(last["memory_id"])

        with pytest.raises(ModelError, match="有记忆被删除"):
            await core.memory.build_index(progress=remove_after_first_batch)
        assert len(backend.requests) == 1
        assert last["chunk_text"] not in backend.requests[0]["body"]["input"]
    finally:
        await core.shutdown()


@pytest.mark.parametrize("change_binding", [False, True])
async def test_reply_planning_keeps_preferences_and_never_redirects_to_another_binding(
    paths, backend, monkeypatch, change_binding,
):
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.save_preferences({"address": "初始称呼"})
        monkeypatch.setattr(core.singing, "songs", lambda: [{"title": "测试", "song_id": "test"}])
        original = core.client.chat

        async def change_during_plan(*args, **kwargs):
            answer = await original(*args, **kwargs)
            await core.save_preferences({"address": "更新称呼"})
            if change_binding:
                await core.save_manual_model("chat", base_url="https://next.example/v1", model="other", api_key="new")
            return answer

        monkeypatch.setattr(core.client, "chat", change_during_plan)
        backend.function_responses.append('{"kind":"no_sing"}')
        if change_binding:
            with pytest.raises(AdmissionDenied):
                await _generate(core)
            assert len(backend.requests) == 1
        else:
            assert await _generate(core)
            first = backend.requests[-1]["body"]["messages"]
            assert "初始称呼" in str(first) and "更新称呼" not in str(first)
        monkeypatch.setattr(core.client, "chat", original)
        assert await _generate(core)
        last = backend.requests[-1]
        assert "更新称呼" in str(last["body"]["messages"])
        assert last["url"].startswith("https://next.example/") == change_binding
    finally:
        await core.shutdown()


@pytest.mark.parametrize("mobile", [False, True])
@pytest.mark.parametrize(("during", "action"), [
    ("embed", "disable"), ("rerank", "disable"), ("rerank", "delete"), ("chat", "delete"),
])
async def test_changed_recall_does_not_feed_the_next_request(paths, backend, monkeypatch, mobile, during, action):
    core = make_core(paths, backend, admission=(lambda: 1) if mobile else None, index_factory=SQLiteVectorIndex)
    try:
        await configure_one_key(core)
        await core.set_recall_enabled(True)
        marker = "回忆专用标记"
        item, _ = await core.memory.write_item(kind="chat", source_type="manual", source_id="row", content=marker)
        await core.memory.build_index()
        backend.requests.clear()
        monkeypatch.setattr(core.singing, "songs", lambda: [{"title": "测试", "song_id": "test"}])
        backend.function_responses.append('{"kind":"no_sing"}')
        original = getattr(core.client, during)

        async def change_while_awaiting(*args, **kwargs):
            answer = await original(*args, **kwargs)
            if action == "disable":
                await core.set_recall_enabled(False)
            else:
                await core.delete_memory(item)
            return answer

        monkeypatch.setattr(core.client, during, change_while_awaiting)
        assert await _generate(core)
        reranked = [r for r in backend.requests if "rerank" in r["url"]]
        assert len(reranked) == (0 if during == "embed" else 1)
        if reranked:
            assert marker in str(reranked[0]["body"])
        final = backend.requests[-1]["body"]
        assert final["stream"] and marker not in str(final)
    finally:
        await core.shutdown()
