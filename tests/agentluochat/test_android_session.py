"""从手机命令通道验证建档、密钥、跨档案保护及重复提交。"""
import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import httpx
import pytest

source = Path(__file__).resolve().parents[2] / "mobile/modules/lite-runtime/android/src/main/python/mobile_host.py"
spec = importlib.util.spec_from_file_location("mobile_host", source)
host = importlib.util.module_from_spec(spec)
sys.path.insert(0, str(source.parent))
try:
    spec.loader.exec_module(host)
finally:
    sys.path.pop(0)


class Device:
    epoch = 1

    def __init__(self):
        self.events = []

    def publish(self, data):
        self.events.append(json.loads(data))

    def stop(self, play_id):
        pass

    def generation(self):
        return self.epoch

    def encrypt(self, binding, data):
        return bytes(reversed(data))

    decrypt = encrypt


def make_session(tmp_path, resources_template, backend):
    return host.Session(tmp_path, resources_template, Device(), transport=httpx.MockTransport(backend.handler))


async def test_reattach_recovers_cache_clear_even_if_event_was_lost(tmp_path, resources_template, backend, monkeypatch):
    session = make_session(tmp_path, resources_template, backend)
    try:
        session.marker.touch()
        initial = await session.attach()
        cache = session.core.chat.tts_cache_dir
        held = cache / "older.wav"
        held.write_bytes(b"held")
        (cache / "other.wav").write_bytes(b"other")
        unlink = Path.unlink

        def locked(path, *args, **kwargs):
            if path == held:
                raise PermissionError
            return unlink(path, *args, **kwargs)

        req = dict(**session.envelope(), op_id="clear", command="clear_cache", args={})
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", locked)
            assert (await session.request("invoke", req))["result"] == {"freed": 5, "failed": 1}
        event = next(e for e in session.device.events if e["type"] == "cache.cleared")
        state = await session.attach()
        assert state["seq"] >= event["seq"]
        assert state["cache_revision"] == event["payload"]["cache_revision"] == initial["cache_revision"] + 1
        assert state["retained_ids"] == event["payload"]["retained_ids"] == ["older"]
        assert str(cache) not in json.dumps(state)
        # 切换失败后页面还属于原档案，重装服务也不能让清理代次倒退。
        core = session.core
        backup = await core.backup(str(tmp_path / "switch.zip"))
        preview = await core.preview_archive("lite", backup["path"])

        def deny_switch(version):
            raise PermissionError

        with monkeypatch.context() as patch:
            patch.setattr(core.paths, "switch_current", deny_switch)
            with pytest.raises(PermissionError):
                await core.commit_archive(preview["preview_id"], confirm_replace=True)
        recovered = await session.attach()
        assert recovered["profile_version"] == state["profile_version"]
        assert recovered["cache_revision"] == state["cache_revision"] and recovered["retained_ids"] == ["older"]
        assert (await session.request("invoke", dict(req, op_id="retry")))["result"]["freed"] == 4
        final = await session.attach()
        assert final["cache_revision"] == state["cache_revision"] + 1 and final["retained_ids"] == []
    finally:
        await session.core.shutdown()


@pytest.mark.asyncio
async def test_creation_and_reopen(tmp_path, resources_template, backend):
    session = make_session(tmp_path, resources_template, backend)
    try:
        snap = await session.attach()
        assert not snap["created"] and "paths" not in snap["snapshot"]
        req = dict(**session.envelope(), op_id="create", command="create_profile", args={})
        assert (await session.request("invoke", req))["result"]["created"]
        secret = "private-test-value"
        save = dict(**session.envelope(), op_id="set", command="save_one_key", args={"api_key": secret})
        assert not (await session.request("invoke", dict(save, op_id="forbidden")))["ok"]
        assert (await session.request("configure", save))["ok"]
        assert secret not in json.dumps(session.device.events)
        assert secret not in json.dumps(await session.attach())
        text = dict(**session.envelope(), op_id="say", command="send_text", args={"text": "你好"})
        assert (await session.request("invoke", text))["ok"]
        assert (await session.request("invoke", text))["ok"]
        assert not (await session.request("invoke", dict(text, args={"text": "重复"})))["ok"]
        for i in range(100):
            check = dict(text, op_id=str(i), command="cache_size", args={})
            assert (await session.request("invoke", check))["ok"]
        assert (await session.request("invoke", text))["error"]["code"] == "EXPIRED"
        assert (await session.request("invoke", dict(text, op_id="0", command="cache_size", args={})))[
            "error"]["code"] == "EXPIRED"
        stale = dict(text, profile_version="p0")
        assert (await session.request("invoke", stale))["error"]["code"] == "STALE_PROFILE"
    finally:
        await session.core.shutdown()
    session = make_session(tmp_path, resources_template, backend)
    try:
        state = await session.attach()
        assert state["created"]
        assert state["snapshot"]["models"]["purposes"]["chat"]["ready"]
        assert [m["content"] for m in state["snapshot"]["history"]["messages"]] == ["你好"]
    finally:
        await session.core.shutdown()


@pytest.mark.asyncio
async def test_retired_ids_are_bounded_and_reject_old_replay(tmp_path, resources_template, backend):
    session = make_session(tmp_path, resources_template, backend)
    try:
        create = dict(**session.envelope(), op_id="create", command="create_profile", args={})
        assert (await session.request("invoke", create))["ok"]
        base = 1767225600000

        def command(seq):
            return dict(**session.envelope(), op_id=f"{base + seq // 50}-{seq}",
                        command="cache_size", args={})

        first = command(1)
        assert (await session.request("invoke", first))["ok"]
        last = first
        for seq in range(2, 1001):
            last = command(seq)
            assert (await session.request("invoke", last))["ok"]
        assert (await session.request("invoke", first))["error"]["code"] == "EXPIRED"
        assert (await session.request("invoke", dict(first, args={"extra": True})))[
            "error"]["code"] == "EXPIRED"
        expected = (await session.request("invoke", last))["result"]
        replay = await session.request("invoke", last)
        assert replay["ok"] and replay["result"] == expected
        conflict = dict(last, args={"extra": True})
        assert (await session.request("invoke", conflict))["error"]["code"] == "CONFLICT"
        assert len(session.retired) <= host.RETIRED_LIMIT
        version = session.envelope()["profile_version"]
        for seq in range(host.RETIRED_LIMIT + 20):
            session.retire((version, session.op_generation, f"legacy-{seq}"))
        assert len(session.retired) == host.RETIRED_LIMIT
    finally:
        await session.core.shutdown()


@pytest.mark.asyncio
async def test_clock_rollback_and_reload_accept_new_ids_and_reject_evicted(tmp_path, resources_template, backend):
    session = make_session(tmp_path, resources_template, backend)
    try:
        create = dict(**session.envelope(), op_id="create", command="create_profile", args={})
        assert (await session.request("invoke", create))["ok"]
        base = 2_000_000_000_000

        def clock(timestamp, counter):
            return dict(**session.envelope(), op_id=f"{timestamp}-{counter}",
                        command="cache_size", args={})

        for counter in range(1, 111):
            assert (await session.request("invoke", clock(base, counter)))["ok"]
        assert (await session.request("invoke", clock(base, 1)))["error"]["code"] == "EXPIRED"
        rolled = base - 1_000_000_000
        assert (await session.request("invoke", clock(rolled, 111)))["ok"]
        assert (await session.request("invoke", clock(base, 1)))["error"]["code"] == "EXPIRED"
        for counter in range(112, 130):
            assert (await session.request("invoke", clock(rolled, counter)))["ok"]
        reload = base + 1_000_000_000
        for counter in range(1, 111):
            assert (await session.request("invoke", clock(reload, counter)))["ok"]
        assert (await session.request("invoke", clock(rolled, 111)))["error"]["code"] == "EXPIRED"
        assert (await session.request("invoke", clock(base, 1)))["error"]["code"] == "EXPIRED"
        assert (await session.request("invoke", clock(reload, 111)))["ok"]
    finally:
        await session.core.shutdown()


@pytest.mark.asyncio
async def test_long_numeric_operation_id_uses_bounded_legacy_window(tmp_path, resources_template, backend):
    session = make_session(tmp_path, resources_template, backend)
    try:
        create = dict(**session.envelope(), op_id="create", command="create_profile", args={})
        assert (await session.request("invoke", create))["ok"]
        long_id = "9" * 5000
        assert host.Session.operation_order(long_id) is None
        assert host.Session.operation_order("1-" + "9" * 5000) is None
        req = dict(**session.envelope(), op_id=long_id, command="cache_size", args={})
        response = await session.request("invoke", req)
        assert response["ok"] and response["op_id"] == long_id
        for counter in range(1, 100):
            other = dict(**session.envelope(), op_id=f"1700000000000-{counter}",
                         command="cache_size", args={})
            assert (await session.request("invoke", other))["ok"]
        assert (await session.request("invoke", req))["error"]["code"] == "EXPIRED"
        assert len(session.retired) <= host.RETIRED_LIMIT
    finally:
        await session.core.shutdown()


@pytest.mark.asyncio
async def test_attach_rotates_operation_generation_and_rejects_old_requests(
    tmp_path, resources_template, backend, monkeypatch,
):
    session = make_session(tmp_path, resources_template, backend)
    try:
        session.marker.touch()
        first = await session.attach("1:js-1")
        assert first["op_generation"] == 1
        assert first["client_epoch"] == "1:js-1"
        old = dict(**first, op_id="1700000000000-1", command="cache_size", args={})
        old_response = await session.request("invoke", old)
        assert old_response["ok"]
        # A reconnect within one JS module keeps its operation generation.
        same = await session.attach("1:js-1")
        assert same["op_generation"] == first["op_generation"]
        assert await session.request("invoke", old) == old_response
        await session.visibility(True)
        assert session.envelope()["op_generation"] == first["op_generation"]
        assert await session.request("invoke", old) == old_response
        second = await session.attach("2:js-2")
        assert second["op_generation"] == first["op_generation"] + 1
        assert second["op_generation"] == 2
        assert second["client_epoch"] == "2:js-2"
        stale = await session.request("invoke", old)
        assert stale["error"]["code"] == "STALE_OPERATION"
        fresh = dict(**second, op_id="1000000000000-1", command="cache_size", args={})
        assert (await session.request("invoke", fresh))["ok"]
        assert len(session.retired) == 0
        clock_state = session.retired_order["clock"]
        assert clock_state["version"] == second["profile_version"]
        assert clock_state["closed"] is None

        started = asyncio.Event()
        release = asyncio.Event()

        async def delayed(_channel, command, _args):
            started.set()
            await release.wait()
            return {"command": command}

        monkeypatch.setattr(session, "execute", delayed)
        normal = dict(**session.envelope(), op_id="1700000000000-2", command="cache_size", args={})
        pending = asyncio.create_task(session.request("invoke", normal))
        await asyncio.wait_for(started.wait(), 2)
        prior_generation = normal["op_generation"]
        prior_epoch = normal["client_epoch"]
        await session.attach("3:js-3")
        release.set()
        stale_result = await asyncio.wait_for(pending, 2)
        assert stale_result["error"]["code"] == "STALE_OPERATION"
        assert stale_result["op_generation"] == prior_generation
        assert stale_result["client_epoch"] == prior_epoch
        assert (session.core.profile.version, prior_generation, normal["op_id"]) not in session.requests

        started.clear()
        release.clear()
        archive = dict(**session.envelope(), op_id="1700000000000-3", command="commit_archive", args={})
        committing = asyncio.create_task(session.request("invoke", archive))
        await asyncio.wait_for(started.wait(), 2)
        archive_generation = archive["op_generation"]
        await session.attach("4:js-4")
        release.set()
        archive_result = await asyncio.wait_for(committing, 2)
        assert archive_result["ok"] and archive_result["op_generation"] == archive_generation
        assert (session.core.profile.version, archive_generation, archive["op_id"]) not in session.requests
    finally:
        await session.core.shutdown()


@pytest.mark.asyncio
async def test_native_epoch_order_rejects_delayed_old_attach_without_changing_state(
    tmp_path, resources_template, backend,
):
    session = make_session(tmp_path, resources_template, backend)
    try:
        newest = await session.attach("2:new-context")
        assert newest["op_generation"] == 2 and newest["client_epoch"] == "2:new-context"
        before_requests = dict(session.requests)
        before_retired = dict(session.retired)
        stale = await session.attach("1:old-context")
        assert stale["error"]["code"] == "STALE_OPERATION"
        assert session.envelope()["op_generation"] == 2
        assert session.envelope()["client_epoch"] == "2:new-context"
        assert session.requests == before_requests and session.retired == before_retired
        delayed = await session.attach("3:delayed-context")
        assert delayed["op_generation"] == 3
        stale_old = await session.attach("2:new-context")
        assert stale_old["error"]["code"] == "STALE_OPERATION"
        assert session.envelope()["op_generation"] == 3
        invalid = await session.attach("0:invalid")
        assert invalid["error"]["code"] == "STALE_OPERATION"
        assert session.envelope()["op_generation"] == 3
        assert session.envelope()["client_epoch"] == "3:delayed-context"
    finally:
        await session.core.shutdown()



@pytest.mark.asyncio
@pytest.mark.parametrize("comment", [False, True])
async def test_dynamic_unknown_outcome_is_not_resubmitted_on_restart(tmp_path, resources_template, backend, comment):
    received = asyncio.Event()
    marker = "待确认的私密内容"

    async def handler(request):
        backend.function_responses.append('{"should_reply": false, "reply": ""}')
        response = backend.handler(request)
        if marker in str(json.loads(request.content)):
            received.set()
            await asyncio.Event().wait()
        return response

    session = host.Session(
        tmp_path, resources_template, Device(), transport=httpx.MockTransport(handler), dynamic_interval=0.02,
    )
    try:
        create = dict(**session.envelope(), op_id="create", command="create_profile", args={})
        assert (await session.request("invoke", create))["ok"]
        await session.core.save_one_key("test-only")
        post = await session.core.publish_post("原帖" if comment else marker)
        if comment:
            await session.core.comment(post["id"], marker)
        await asyncio.wait_for(received.wait(), 5)
    finally:
        await session.core.shutdown()

    session = make_session(tmp_path, resources_template, backend)
    core = session.core
    try:
        await session.attach()
        detail = await core.moment_detail(post["id"])
        assert (detail["comments"][0] if comment else detail)["reply_status"] == "submitted"
        previous_calls = len(backend.requests)
        assert previous_calls == (2 if comment else 1)
        await core.dynamic.run_once()
        assert len(backend.requests) == previous_calls

        # 未获前台准入的另一条请求仍可在新一轮前台检查中处理。
        new_post = await core.publish_post("尚未发出的内容")
        session.device.epoch = -1
        assert (await core.dynamic.run_once())["skipped"] == 1
        assert (await core.moment_detail(new_post["id"]))["reply_status"] == "pending"
        assert len(backend.requests) == previous_calls
        session.device.epoch = 2
        core.client.begin_operation()
        backend.function_responses.append('{"should_reply": false, "reply": ""}')
        assert (await core.dynamic.run_once())["ignored"] == 1
        assert len(backend.requests) == previous_calls + 1
        assert marker not in str(backend.requests[-1]["body"])
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_mobile_chat_and_picture(tmp_path, resources_template, backend):
    from PIL import Image
    from .conftest import wait_until
    session = make_session(tmp_path, resources_template, backend)
    session.device.imageUri = lambda path: "content://test/photo"
    session.device.filePath = lambda token: str(tmp_path / "picked")
    Image.new("RGB", (30, 20), "pink").save(tmp_path / "picked", "PNG")
    backend.chat_responses.append("[中性]一起吃小笼包！")

    async def command(name, **args):
        channel = "configure" if name in host.CONFIGURE else "invoke"
        res = await session.request(channel, dict(**session.envelope(), op_id=name, command=name, args=args))
        assert res["ok"], res
        return res["result"]

    try:
        await command("create_profile")
        await command("save_one_key", api_key="test-local", activate=True)
        await command("save_preferences", patch={"address": "小伙伴"})
        await command("input_state", state="picker_open")
        await command("send_image", file="fixture")
        await command("send_text", text="今天吃什么？")
        await wait_until(lambda: any(e["type"] == "round_finished" for e in session.device.events))
        state = (await session.attach())["snapshot"]
        rows = state["history"]["messages"]
        assert [row["role"] for row in rows] == ["user", "user", "assistant"]
        assert rows[0]["media"]["uri"] == "content://test/photo"
        assert rows[0]["round_id"] == rows[1]["round_id"]
        assert "小笼包" in rows[-1]["content"]
        assert state["settings"]["proactive_enabled"] and not state["settings"]["auto_read"]
        assert state["preferences"]["address"] == "小伙伴"
    finally:
        await session.core.shutdown()
