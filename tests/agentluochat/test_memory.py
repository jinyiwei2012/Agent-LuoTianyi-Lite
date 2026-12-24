from __future__ import annotations

import asyncio
import json

import pytest

import agentluo_lite.character.memory.service as memory_module
from tests.agentluochat.conftest import configure_one_key, make_core, wait_until


async def _build(core) -> dict:
    started = await core.start_build_index()
    assert started["started"] is True
    await wait_until(lambda: core._index_task is not None and core._index_task.done(), timeout=30)
    return await core.memory_status()


@pytest.mark.asyncio
async def test_index_lifecycle_recall_and_rerank_change(paths, backend, monkeypatch) -> None:
    monkeypatch.setattr(memory_module, "MAX_TOKENS", 6000)
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        # 索引未启用/未建立时：正本照常写入，但长期回忆明确不可用
        item_id, created = await core.memory.write_item(
            kind="chat", source_type="manual", source_id="fact-1", content="我最喜欢的星星颜色是薄荷青。", speaker="user",
        )
        assert created is True
        await core.memory.write_item(kind="chat", source_type="manual", source_id="fact-2", content="周末我想去图书馆看科幻小说。", speaker="user")
        status = await core.memory_status()
        assert status["state"] == "disabled" and status["counts"]["items"] == 2
        recall = await core.memory.recall("薄荷青")
        assert recall.available is False

        await core.set_recall_enabled(True)
        status = await core.memory_status()
        assert status["state"] == "unbuilt"
        recall = await core.memory.recall("薄荷青")
        assert recall.available is False and "索引" in recall.reason

        built = await _build(core)
        assert built["state"] == "ready", built
        assert built["index"]["total_chunks"] == built["counts"]["chunks"]
        assert built["pending_chunks"] == 0
        # 嵌入请求只包含个人记忆分片，不含曲库
        embed_reqs = [r for r in backend.requests if r["url"].endswith("/embeddings")]
        assert embed_reqs and all(
            "薄荷青" in text or "图书馆" in text
            for r in embed_reqs for text in r["body"]["input"]
        )
        # 召回使用向量 + BM25 + 重排
        backend.rerank_results.append([
            {"index": 1, "relevance_score": 0.99},
            {"index": 0, "relevance_score": 0.5},
        ])
        result = await core.memory.recall("薄荷青")
        assert result.available is True and result.items
        assert result.items[0].id is not None
        rerank_reqs = [r for r in backend.requests if "rerank" in r["url"]]
        assert rerank_reqs and rerank_reqs[-1]["body"]["model"] == "qwen3.7-text-rerank"

        # 仅更换重排模型：无需重建向量索引
        await core.save_manual_model("rerank", model="qwen3.7-text-rerank-pro")
        assert (await core.memory_status())["state"] == "ready"
        changed_embed = [r for r in backend.requests if r["url"].endswith("/embeddings")]
        await core.memory.recall("薄荷青")
        assert len([r for r in backend.requests if r["url"].endswith("/embeddings")]) == len(changed_embed) + 1  # 只有查询向量

        # 更换向量模型：标记不匹配且不可召回，直到用户重建
        await core.save_manual_model("embedding", model="text-embedding-v5")
        status = await core.memory_status()
        assert status["state"] == "mismatch" and status["reason"]
        recall = await core.memory.recall("薄荷青")
        assert recall.available is False

        # 构建失败：保持不可用，不能把不完整索引报成 ready；不自动重试
        backend.fail_embed = True
        started = await core.start_build_index()
        assert started["started"] is True
        await wait_until(lambda: core._index_task is not None and core._index_task.done(), timeout=30)
        status = await core.memory_status()
        assert status["state"] == "mismatch"  # 保留的上一代仍与新模型不匹配。
        assert status["progress"]["status"] == "error" and "失败" in status["progress"]["error"]
        await asyncio.sleep(0.1)
        requests_after_failure = len([r for r in backend.requests if r["url"].endswith("/embeddings")])
        await asyncio.sleep(0.2)
        assert len([r for r in backend.requests if r["url"].endswith("/embeddings")]) == requests_after_failure

        backend.fail_embed = False
        built = await _build(core)
        assert built["state"] == "ready"

        # 索引建立后新增正本：索引仍可用，新条目可被关键词检索；不自动上传
        calls_before = len([r for r in backend.requests if r["url"].endswith("/embeddings")])
        new_id, _ = await core.memory.write_item(
            kind="dynamic_post", source_type="dynamic_post", source_id="post-9", content="新帖里提到了蓝莓气泡水。", speaker="user",
        )
        assert len([r for r in backend.requests if r["url"].endswith("/embeddings")]) == calls_before
        status = await core.memory_status()
        assert status["state"] == "ready" and status["pending_chunks"] == 1
        found = await core.memory.recall("蓝莓气泡水")
        assert found.available is True and any(i.id == new_id for i in found.items)

        # 重建会在完成后补齐新增材料
        built = await _build(core)
        assert built["state"] == "ready" and built["pending_chunks"] == 0

        # 删除条目同步清理向量，不破坏索引
        assert core.memory.delete_item(new_id) is True
        status = await core.memory_status()
        assert status["state"] == "ready", status

        # 重排失败时明确不可用，但仍保留正本
        backend.fail_rerank = True
        failed = await core.memory.recall("薄荷青")
        assert failed.available is False and "检索失败" in failed.reason
        assert (await core.memory_status())["state"] == "ready"
        backend.fail_rerank = False

        # 记忆列表与删除接口
        listed = await core.memory_list()
        assert len(listed["items"]) == 2
        deleted = await core.delete_memory(item_id)
        assert deleted["deleted"] is True
        assert len((await core.memory_list())["items"]) == 1
    finally:
        await core.shutdown()


async def _wait_index_done(core, timeout: float = 30) -> None:
    await wait_until(lambda: core._index_task is not None and core._index_task.done(), timeout=timeout)


@pytest.mark.asyncio
async def test_crashed_building_meta_reports_interrupted_without_auto_rebuild(paths, backend) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.memory.write_item(kind="chat", source_type="manual", source_id="crash-1", content="崩溃前写入的记忆。", speaker="user")
        await core.set_recall_enabled(True)
        built = await _build(core)
        assert built["state"] == "ready" and built["build_active"] is False
        meta_file = core.paths.index_dir(core.profile.version) / "index_meta.json"
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        meta["status"] = "building"
        meta_file.write_text(json.dumps(meta), encoding="utf-8")

        status = await core.memory_status()
        assert status["state"] == "error" and status["build_active"] is False
        assert "中断" in status["reason"] or "未完成" in status["reason"]
        assert core.memory.recall_status()["state"] == "error"
        embed_calls = len([r for r in backend.requests if r["url"].endswith("/embeddings")])
        # 启动不会自动续跑持久化的 building 状态
        await core.start()
        await asyncio.sleep(0.15)
        status = await core.memory_status()
        assert status["state"] == "error" and status["build_active"] is False
        assert len([r for r in backend.requests if r["url"].endswith("/embeddings")]) == embed_calls
        recall = await core.memory.recall("崩溃前")
        assert recall.available is False and "索引" in recall.reason

        # 取消操作清理孤立的 building 标记，但不发起新构建
        cancelled = await core.cancel_build_index()
        assert cancelled["cancelled"] is True
        assert len([r for r in backend.requests if r["url"].endswith("/embeddings")]) == embed_calls
        persisted = json.loads(meta_file.read_text(encoding="utf-8"))
        assert persisted["status"] == "error" and "中断" in persisted.get("error", "")
        status = await core.memory_status()
        assert status["state"] == "error" and status["build_active"] is False

        # 用户确认后仍可重新建立
        built = await _build(core)
        assert built["state"] == "ready" and built["build_active"] is False
        assert built["index"]["status"] == "ready"
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_live_index_build_reservation_disable_cancel_and_final_status(paths, backend) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.memory.write_item(kind="chat", source_type="manual", source_id="live-1", content="正在建立索引的材料。", speaker="user")
        await core.set_recall_enabled(True)
        entered = asyncio.Event()
        release = asyncio.Event()
        original_embed = core.client.embed
        gate = {"block": True}

        async def controlled_embed(texts, *args, **kwargs):
            if gate["block"]:
                entered.set()
                await release.wait()
            return await original_embed(texts, *args, **kwargs)

        core.client.embed = controlled_embed
        events = []
        core.events.subscribe(lambda event: events.append(event))

        started = await core.start_build_index()
        assert started == {"started": True}
        status = await core.memory_status()
        assert status["build_active"] is True and status["state"] == "building"
        second = await core.start_build_index()
        assert second["started"] is False and "正在建立" in second["message"]
        await asyncio.wait_for(entered.wait(), timeout=3)
        status = await core.memory_status()
        assert status["build_active"] is True and status["state"] == "building"

        # 构建活动期间关闭长期回忆：公开状态显示 disabled，但仍在运行的任务如实标记
        await core.set_recall_enabled(False)
        disabled = await core.memory_status()
        assert disabled["state"] == "disabled" and disabled["build_active"] is True
        assert (await core.memory.recall("正在建立")).available is False
        await core.set_recall_enabled(True)
        assert (await core.memory_status())["state"] == "building"

        cancelled = await core.cancel_build_index()
        assert cancelled["cancelled"] is True
        assert core._index_task is not None and core._index_task.done()
        status = await core.memory_status()
        assert status["build_active"] is False and status["state"] == "error"
        assert "中断" in status["reason"] or "取消" in status["reason"]
        embed_after_cancel = len([r for r in backend.requests if r["url"].endswith("/embeddings")])
        await asyncio.sleep(0.15)
        assert len([r for r in backend.requests if r["url"].endswith("/embeddings")]) == embed_after_cancel
        assert (await core.memory_status())["state"] == "error"

        # 重新开始并完成：最后一次更新事件里 build_active 必须为 False，状态为 ready
        gate["block"] = False
        events.clear()
        restarted = await core.start_build_index()
        assert restarted["started"] is True
        await _wait_index_done(core)
        status = await core.memory_status()
        assert status["state"] == "ready" and status["build_active"] is False
        updates = [event for event in events if event["type"] == "memory.index_updated"]
        assert updates, events
        assert updates[-1]["build_active"] is False and updates[-1]["state"] == "ready"
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_profile_swap_during_build_cancels_old_index_without_stale_events(paths, backend, tmp_path) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.memory.write_item(kind="chat", source_type="manual", source_id="swap-mem", content="旧档案的记忆材料。", speaker="user")
        await core.set_recall_enabled(True)
        backup = await core.backup(str(tmp_path / "mem.zip"))
        preview = await core.preview_archive("lite", backup["path"])
        entered = asyncio.Event()
        release = asyncio.Event()
        original_embed = core.client.embed

        async def blocking_embed(texts, *args, **kwargs):
            entered.set()
            await release.wait()
            return await original_embed(texts, *args, **kwargs)

        core.client.embed = blocking_embed
        events = []
        core.events.subscribe(lambda event: events.append(event))
        old_version = core.profile.version
        old_memory = core.memory
        started = await core.start_build_index()
        assert started["started"] is True
        await asyncio.wait_for(entered.wait(), timeout=3)
        old_task = core._index_task

        result = await core.commit_archive(preview["preview_id"], confirm_replace=True)
        assert result["committed"] is True and result["profile_version"] != old_version
        assert old_task.done(), "旧索引任务必须在切换前取消并等待结束"
        assert core.memory is not old_memory
        status_after = await core.memory_status()
        assert status_after["state"] == "disabled" and status_after["build_active"] is False
        seen_change = False
        for event in events:
            if event["type"] == "profile.changed":
                seen_change = True
                continue
            if seen_change:
                assert not str(event["type"]).startswith("memory.index_"), event
        assert not (core.paths.index_dir(core.profile.version) / "index_meta.json").exists()
        embed_after = len([r for r in backend.requests if r["url"].endswith("/embeddings")])
        await asyncio.sleep(0.15)
        assert len([r for r in backend.requests if r["url"].endswith("/embeddings")]) == embed_after
    finally:
        release.set()
        await core.shutdown()


@pytest.mark.asyncio
async def test_restart_inside_old_cancelled_event_keeps_new_build_and_ignores_stale_progress(
    paths, backend
) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.memory.write_item(
            kind="chat", source_type="manual", source_id="restart-1", content="重启索引材料。", speaker="user"
        )
        await core.set_recall_enabled(True)
        a_entered = asyncio.Event()
        b_entered = asyncio.Event()
        calls = {"n": 0}
        original_embed = core.client.embed

        async def blocking_embed(texts, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                a_entered.set()
                await asyncio.Event().wait()
            if calls["n"] == 2:
                b_entered.set()
                await asyncio.Event().wait()
            return await original_embed(texts, *args, **kwargs)

        core.client.embed = blocking_embed
        captured: dict = {}
        original_build = core.memory.build_index

        async def capture_build(*, progress=None, cancel_event=None, endpoint=None):
            captured["progress"] = progress
            return await original_build(progress=progress, cancel_event=cancel_event, endpoint=endpoint)

        core.memory.build_index = capture_build
        restart = {"started": None}
        events = []

        async def collect(event):
            events.append(event)
            if (
                event["type"] == "memory.index_updated"
                and restart["started"] is None
                and "progress" in captured
            ):
                captured["progress"](
                    {"status": "building", "processed": 123, "total": 999, "error": "", "phase": "stale"}
                )
                restart["started"] = await core.start_build_index()

        core.events.subscribe(collect)
        await core.start_build_index()
        await wait_until(a_entered.is_set, timeout=15)
        cancelled = await asyncio.wait_for(core.cancel_build_index(), timeout=10)
        assert cancelled["cancelled"] is True
        assert restart["started"] is not None and restart["started"]["started"] is True
        await wait_until(b_entered.is_set, timeout=10)
        status = await core.memory_status()
        assert status["build_active"] is True and status["state"] == "building"
        third = await core.start_build_index()
        assert third["started"] is False and "正在建立" in third["message"]
        await asyncio.sleep(0.05)
        assert not [
            event
            for event in events
            if event["type"] == "memory.index_progress" and event.get("processed") == 123
        ]
        await asyncio.wait_for(core.cancel_build_index(), timeout=5)
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_index_build_freezes_embedding_endpoint_across_batches(paths, backend) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        for index in range(17):
            await core.memory.write_item(
                kind="chat", source_type="manual", source_id=f"freeze-{index}",
                content=f"分片材料{index}。", speaker="user",
            )
        await core.set_recall_enabled(True)
        old_model = core.config.model_cfg("embedding")
        calls: list[dict] = []
        original_embed = core.client.embed

        async def controlled_embed(texts, *args, endpoint=None, **kwargs):
            calls.append({"count": len(texts), "endpoint": getattr(endpoint, "model", None)})
            result = await original_embed(texts, *args, endpoint=endpoint, **kwargs)
            if len(calls) == 1:
                await core.save_manual_model("embedding", model="text-embedding-v5")
            return result

        core.client.embed = controlled_embed
        started = await core.start_build_index()
        assert started["started"] is True
        await _wait_index_done(core)
        assert [call["count"] for call in calls] == [10, 7]
        assert all(call["endpoint"] == old_model["model"] for call in calls)
        embed_requests = [r for r in backend.requests if r["url"].endswith("/embeddings")]
        # 已冻结的第二批不得转用新配置，旧绑定已变更时也不得再外发。
        assert len(embed_requests) == 1 and embed_requests[0]["body"]["model"] == old_model["model"]
        assert not any(r["body"]["model"] == "text-embedding-v5" for r in embed_requests)
        assert (await core.memory_status())["state"] == "error"
        await core.save_manual_model(
            "embedding",
            base_url=old_model["base_url"],
            model=old_model["model"],
            extra={"dimensions": int(old_model.get("dimensions") or 1024)},
        )
        status = await _build(core)
        assert status["state"] == "ready" and status["build_active"] is False
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_empty_ready_index_and_invalid_metadata_types_return_error_without_auto_rebuild(
    paths, backend
) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.set_recall_enabled(True)
        started = await core.start_build_index()
        assert started["started"] is True
        await _wait_index_done(core)
        status = await core.memory_status()
        assert status["state"] == "ready", status
        assert status["build_active"] is False
        assert status["index"]["total_chunks"] == 0 and status["indexed_chunks"] == 0
        meta_file = core.paths.index_dir(core.profile.version) / "index_meta.json"
        good = json.loads(meta_file.read_text(encoding="utf-8"))
        embed_before = len([r for r in backend.requests if r["url"].endswith("/embeddings")])
        for bad in ("17", None, True, -1, [], {}, 999):
            broken = json.loads(json.dumps(good))
            broken["total_chunks"] = bad
            meta_file.write_text(json.dumps(broken, ensure_ascii=False), encoding="utf-8")
            status = await core.memory_status()
            assert status["state"] in {"corrupt", "error"}, (bad, status)
            assert status["build_active"] is False
            boot = await core.bootstrap()
            assert boot["memory"]["recall"]["state"] in {"corrupt", "error"}
            recall = await core.memory.recall("任何材料")
            assert recall.available is False
        for field, bad in (("collection", 123), ("config_hash", ["x"])):
            broken = json.loads(json.dumps(good))
            broken[field] = bad
            meta_file.write_text(json.dumps(broken, ensure_ascii=False), encoding="utf-8")
            status = await core.memory_status()
            assert status["state"] in {"corrupt", "error"}, (field, status)
            await core.bootstrap()
        await asyncio.sleep(0.1)
        assert len([r for r in backend.requests if r["url"].endswith("/embeddings")]) == embed_before
        assert (await core.memory_status())["state"] in {"corrupt", "error"}
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_index_corruption_detected_and_excluded_from_round(paths, backend) -> None:
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.memory.write_item(kind="chat", source_type="manual", source_id="f1", content="紫藤花在五月开放。", speaker="user")
        await core.set_recall_enabled(True)
        built = await _build(core)
        assert built["state"] == "ready"
        # 模拟向量索引与正本不一致：不静默重建，不返回部分结果
        meta_file = core.paths.index_dir(core.profile.version) / "index_meta.json"
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        meta["total_chunks"] = 99
        meta_file.write_text(json.dumps(meta), encoding="utf-8")
        status = await core.memory_status()
        assert status["state"] == "corrupt" and "不一致" in status["reason"], status
        recall = await core.memory.recall("紫藤花")
        assert recall.available is False and "索引" in recall.reason
        # 清理索引相关元数据后被视为未建立
        meta_file.unlink()
        assert (await core.memory_status())["state"] == "unbuilt"
    finally:
        await core.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace", ["ws-test", ""])
async def test_confirmed_onekey_initializes_and_reuses_index_and_voice(paths, backend, monkeypatch, workspace):
    core = make_core(paths, backend)
    original = core.client._request_json
    registrations = []

    async def request(ep, url, payload, **kwargs):
        if ep.purpose == "tts":
            registrations.append(url)
            return {"output": {"voice_id": "test-lively"}}
        return await original(ep, url, payload, **kwargs)

    monkeypatch.setattr(core.client, "_request_json", request)
    try:
        await core.set_proactive(False)
        await core.set_auto_read(False)
        for n in range(13):
            backend.embed_vectors[f"第{n}个薄荷青的星星。"] = [1.0] * 1024
            await core.memory.write_item(
                kind="chat", source_type="manual", source_id=str(n), content=f"第{n}个薄荷青的星星。"
            )
        await core.save_one_key("sk-test", workspace, activate=True)
        assert core.config.proactive_enabled()
        assert core.config.auto_read() == core.config.tts_consent() == bool(workspace)
        assert core.config.endpoint("image").ready
        assert core.config.endpoint("tts").ready == bool(workspace)
        await wait_until(lambda: core._index_task.done(), timeout=30)
        status = await core.memory_status()
        assert status["state"] == "ready" and status["indexed_chunks"] == 13
        batches = [r["body"]["input"] for r in backend.requests if r["url"].endswith("/embeddings")]
        assert sum(map(len, batches)) == 13 and max(map(len, batches)) <= 10
        task = core._index_task
        count = len(backend.requests)
        await core.save_one_key("sk-test", workspace, activate=True)
        assert core._index_task is task and len(backend.requests) == count
        assert len(registrations) == int(bool(workspace))
        backend.embed_vectors["薄荷青"] = [1.0] * 1024
        recall = await core.memory.recall("薄荷青")
        assert recall.available and recall.items
    finally:
        await core.shutdown()
