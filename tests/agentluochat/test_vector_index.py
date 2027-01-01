"""移动向量索引的用户可见排序、生命周期和跨平台召回行为。"""
import asyncio
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import httpx
import numpy as np
import pytest

from agentluo_lite.infrastructure.models.client import ModelError
from agentluo_lite.infrastructure.storage.vector_index import ChromaVectorIndex, SQLiteVectorIndex
from tests.agentluochat.conftest import configure_one_key, make_core, wait_until


def test_desktop_index_stays_local_with_chroma_server_environment(tmp_path, monkeypatch):
    # 机器上其他项目配置的 Chroma 服务不能接管本机档案或离线运行检查。
    requests = []

    def no_http(client, request, **kwargs):
        requests.append(request.method)
        raise AssertionError("尝试访问外部 Chroma 服务")

    monkeypatch.setattr(httpx.Client, "send", no_http)
    monkeypatch.setenv("CHROMA_API_IMPL", "chromadb.api.fastapi.FastAPI")
    monkeypatch.setenv("CHROMA_SERVER_HOST", "127.0.0.1")
    monkeypatch.setenv("CHROMA_SERVER_HTTP_PORT", "65533")
    with closing(ChromaVectorIndex(tmp_path)) as index:
        name = index.reset("memory_local")
        index.upsert(name, ["a"], [[1.0, 0.0]])
    with closing(ChromaVectorIndex(tmp_path)) as reopened:
        assert reopened.query(name, [1.0, 0.0], 1) == ["a"]
    assert not requests


@pytest.mark.parametrize("failure", ["once", "persistent", "other"])
def test_chroma_reader_recovery_reopens_existing_collection_at_most_once(tmp_path, monkeypatch, failure):
    from chromadb.api.models.Collection import Collection
    from chromadb.errors import InternalError

    with closing(ChromaVectorIndex(tmp_path)) as index:
        name = index.reset("memory_published")
        index.upsert(name, ["published"], [[1.0, 0.0]])
        query = Collection.query
        clients = []

        def unavailable(collection, *args, **kwargs):
            clients.append(index._client)
            if failure == "other":
                raise InternalError("another failure")
            if failure == "persistent" or len(clients) == 1:
                raise InternalError("Error creating hnsw segment reader: Nothing found on disk")
            return query(collection, *args, **kwargs)

        monkeypatch.setattr(Collection, "query", unavailable)
        if failure == "once":
            assert index.query(name, [1.0, 0.0], 1) == ["published"]
        else:
            with pytest.raises(InternalError):
                index.query(name, [1.0, 0.0], 1)
        if failure == "other":
            assert len(clients) == 1
        else:
            assert len(clients) == 2 and clients[0] is not clients[1]
        assert index.count(name) == 1


def test_exact_cosine_global_top_across_blocks_and_restart(tmp_path):
    rng = np.random.default_rng(512)
    vectors = rng.normal(size=(777, 65))
    vectors[0] = vectors[-1] = vectors[256]
    ids = [f"c{n:04}" for n in range(len(vectors))]
    query = vectors[-1]
    scores = (vectors @ query) / np.linalg.norm(vectors, axis=1) / np.linalg.norm(query)
    expected = [ids[i] for i in sorted(range(len(ids)), key=lambda i: (-scores[i], ids[i]))[:30]]
    index = SQLiteVectorIndex(tmp_path)
    generation = index.reset("memory_a")
    index.upsert(generation, ids[::-1], vectors[::-1].tolist())
    index.close()

    reopened = SQLiteVectorIndex(tmp_path)
    assert reopened.query(generation, query.tolist(), 30) == expected
    reopened.delete(generation, ["c0000"])
    reopened.upsert(generation, ["c0256"], [(-query).tolist()])
    assert reopened.query(generation, query.tolist(), 1) == [ids[-1]]
    assert reopened.count(generation) == len(ids) - 1
    current = reopened.reset("memory_a")
    assert reopened.count(current) == 0
    assert reopened.query(generation, query.tolist(), 1) == [ids[-1]]
    reopened.prune(current)
    with pytest.raises(sqlite3.OperationalError):
        reopened.query(generation, query.tolist(), 1)
    assert reopened.count(current) == 0


def test_index_rejects_invalid_vectors_and_damaged_storage(tmp_path):
    index = SQLiteVectorIndex(tmp_path)
    version = index.reset("memory_b")
    index.upsert(version, ["first"], [[1, 0]])
    for malformed in ([0, 0], [1, float("nan")], [2, float("inf")], [1, 0, 0]):
        with pytest.raises(ValueError):
            index.upsert(version, ["second"], [malformed])
    assert index.count(version) == 1
    with closing(sqlite3.connect(tmp_path / "vectors.sqlite")) as db, db:
        db.execute("UPDATE vectors SET data=zeroblob(8)")
    with pytest.raises(ValueError, match="损坏"):
        index.query(version, [1, 0], 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", [ChromaVectorIndex, SQLiteVectorIndex])
async def test_shared_recall_and_deletion_with_fixed_candidates(paths, backend, factory):
    core = make_core(paths, backend, index_factory=factory)
    try:
        await configure_one_key(core)
        await core.set_recall_enabled(True)
        question = "想吃什么？"
        backend.embed_vectors[question] = [1, 0, 0, 0]
        rows = ["昨天提过的话题。", "我最喜欢小笼包。"] + [f"第{i}次听歌。" for i in range(11)]
        ids = []
        for n, text in enumerate(rows):
            backend.embed_vectors[text] = [1, n / 10, 0, 0]
            key, _ = await core.memory.write_item(
                kind="chat", source_type="manual", source_id=str(n), content=text,
                meta={"round_id": f"r{n}"},
            )
            ids.append(key)

        await core.memory.build_index()
        batches = [r["body"]["input"] for r in backend.requests if r["url"].endswith("/embeddings")]
        assert list(map(len, batches)) == [10, 3]
        recalled = await core.memory.recall(question, exclude_round_ids=["r0"], limit=3)
        assert recalled.available
        assert [item.id for item in recalled.items] == ids[1:3]
        assert recalled.items[0].sources == ["vector"]
        await core.delete_memory(ids[1])
        recalled = await core.memory.recall(question, exclude_round_ids=["r0"], limit=3)
        assert [item.id for item in recalled.items] == ids[2:4]
        assert (await core.memory_status())["indexed_chunks"] == 12
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_damaged_mobile_index_never_degrades_to_keyword_only(paths, backend):
    core = make_core(paths, backend, index_factory=SQLiteVectorIndex)
    try:
        await configure_one_key(core)
        await core.set_recall_enabled(True)
        await core.memory.write_item(kind="chat", source_type="manual", source_id="1", content="最喜欢紫藤花。")
        await core.memory.build_index()
        root = core.paths.index_dir(core.profile.version)
        with closing(sqlite3.connect(root / "vectors.sqlite")) as db, db:
            db.execute("UPDATE vectors SET data=zeroblob(length(data))")
        result = await core.memory.recall("紫藤花")
        assert not result.available and "损坏" in result.reason
        assert (await core.memory_status())["state"] == "corrupt"
        (root / "index_meta.json").write_text("{", encoding="utf8")
        assert (await core.memory_status())["state"] == "corrupt"
        await core.memory.build_index()
        assert (await core.memory.recall("紫藤花")).available
    finally:
        await core.shutdown()


@pytest.mark.parametrize("factory", [ChromaVectorIndex, SQLiteVectorIndex])
async def test_unreadable_index_pointer_preserves_published_generation(paths, backend, factory, monkeypatch):
    core = make_core(paths, backend, index_factory=factory)
    try:
        await configure_one_key(core)
        await core.set_recall_enabled(True)
        item, _ = await core.memory.write_item(kind="chat", source_type="manual", source_id="a", content="蓝莓酸奶")
        previous = await core.memory.build_index()
        backend.requests.clear()
        read_text = Path.read_text

        def deny_pointer(path, *args, **kwargs):
            if path == core.memory._meta_file:
                raise PermissionError("暂时不能读取")
            return read_text(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_text", deny_pointer)
            assert (await core.memory_status())["state"] == "error"
            with pytest.raises(ModelError, match="暂时无法读取"):
                await core.memory.build_index()
        assert not backend.requests
        status = await core.memory_status()
        assert status["index"] == previous
        assert status["progress"]["status"] == "error" and "无法读取" in status["progress"]["error"]
        assert [row.id for row in (await core.memory.recall("蓝莓")).items] == [item]
    finally:
        await core.shutdown()


@pytest.mark.parametrize("stop", ["cancel", "binding", "lock"])
async def test_rebuild_reports_current_attempt_before_first_batch(paths, backend, stop):
    core = make_core(paths, backend, index_factory=SQLiteVectorIndex)
    try:
        await configure_one_key(core)
        await core.set_recall_enabled(True)
        await core.memory.write_item(kind="chat", source_type="manual", source_id="a", content="蓝莓酸奶")
        published = await core.memory.build_index()
        backend.requests.clear()
        events = []
        core.events.subscribe(events.append)
        # 旧索引的可用性和本次构建结果要分别呈现，即使尚未执行第一批。
        assert (await core.start_build_index())["started"]
        progress = (await core.memory_status())["progress"]
        assert progress["status"] == "building" and progress["processed"] == 0
        snapshot = (await core.bootstrap())["memory"]["recall"]
        assert snapshot["build_active"] and snapshot["progress"] == progress
        if stop == "binding":
            await core.save_manual_model("embedding", model="changed-before-dispatch")
            await asyncio.wait_for(core._index_task, 5)
            event_type, state, result = "memory.index_error", "mismatch", "error"
        else:
            if stop == "lock":
                async with core.memory._build_lock:
                    await asyncio.sleep(0)
                    await asyncio.wait_for(core.cancel_build_index(), 5)
            else:
                await core.cancel_build_index()
            event_type, state, result = "memory.index_updated", "ready", "cancelled"
        status = await core.memory_status()
        assert not backend.requests and not status["build_active"]
        assert status["state"] == state and status["index"] == published
        assert status["progress"]["status"] == result and status["progress"]["error"]
        assert (await core.bootstrap())["memory"]["recall"] == status
        terminal = [e for e in events if e["type"] == event_type]
        assert terminal[-1]["progress"] == status["progress"] and not terminal[-1]["build_active"]
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_cancel_during_published_prune_reports_not_cancelled_while_real_cancel_does(paths, backend):
    core = make_core(paths, backend, index_factory=SQLiteVectorIndex)
    try:
        await configure_one_key(core)
        await core.set_recall_enabled(True)
        await core.memory.write_item(
            kind="chat", source_type="manual", source_id="prune-1", content="蓝莓酸奶"
        )
        original_prune = core.memory._index.prune
        prune_entered = threading.Event()
        release_prune = threading.Event()

        def delayed_prune(collection):
            prune_entered.set()
            assert release_prune.wait(5)
            return original_prune(collection)

        core.memory._index.prune = delayed_prune
        try:
            assert (await core.start_build_index())["started"] is True
            await wait_until(prune_entered.is_set, timeout=5)
            assert core.memory.build_progress()["status"] == "ready"
            build = core._index_build
            assert build is not None
            cancel_task = asyncio.create_task(core.cancel_build_index())
            await wait_until(lambda: build.cancel.is_set(), timeout=5)
            release_prune.set()
            result = await asyncio.wait_for(cancel_task, 5)
            assert result == {"cancelled": False}
            status = await core.memory_status()
            assert status["state"] == "ready" and status["build_active"] is False
            assert status["progress"]["status"] == "ready"
            assert (await core.memory.recall("蓝莓酸奶")).available
        finally:
            release_prune.set()
            core.memory._index.prune = original_prune

        entered = asyncio.Event()
        release = asyncio.Event()
        original_embed = core.client.embed

        async def blocking_embed(texts, *args, **kwargs):
            entered.set()
            await release.wait()
            return await original_embed(texts, *args, **kwargs)

        core.client.embed = blocking_embed
        try:
            assert (await core.start_build_index())["started"] is True
            await asyncio.wait_for(entered.wait(), 5)
            result = await asyncio.wait_for(core.cancel_build_index(), 5)
            assert result == {"cancelled": True}
            status = await core.memory_status()
            assert status["state"] == "ready" and status["build_active"] is False
            assert status["progress"]["status"] == "cancelled"
            core.client.embed = original_embed
            assert (await core.memory.recall("蓝莓酸奶")).available
        finally:
            release.set()
            core.client.embed = original_embed
    finally:
        release_prune.set()
        await core.shutdown()


@pytest.mark.parametrize("factory", [ChromaVectorIndex, SQLiteVectorIndex])
async def test_failed_cancelled_or_unpublished_rebuild_keeps_verified_index(paths, backend, factory, monkeypatch):
    core = make_core(paths, backend, index_factory=factory)
    try:
        await configure_one_key(core)
        await core.set_recall_enabled(True)
        item_id, _ = await core.memory.write_item(kind="chat", source_type="manual", source_id="a", content="蓝莓酸奶")
        first = await core.memory.build_index()
        await core.memory.write_item(kind="chat", source_type="manual", source_id="b", content="新材料")

        async def check_original():
            status = await core.memory_status()
            assert status["state"] == "ready" and status["index"] == first
            assert status["indexed_chunks"] == 1 and status["pending_chunks"] == 1
            assert item_id in [row.id for row in (await core.memory.recall("蓝莓")).items]

        backend.fail_embed = True
        with pytest.raises(ModelError):
            await core.memory.build_index()
        backend.fail_embed = False
        await check_original()

        cancel = asyncio.Event()
        with pytest.raises(asyncio.CancelledError):
            await core.memory.build_index(
                cancel_event=cancel,
                progress=lambda state: cancel.set() if state["processed"] else None,
            )
        await check_original()

        def fail_publish(meta):
            raise OSError("模拟发布索引元数据失败")

        with monkeypatch.context() as patch:
            patch.setattr(core.memory, "_write_meta", fail_publish)
            with pytest.raises(ModelError):
                await core.memory.build_index()
        await check_original()
        await core.shutdown()
        core = make_core(paths, backend, index_factory=factory)
        await check_original()
        second = await core.memory.build_index()
        assert second["collection"] != first["collection"] and second["total_chunks"] == 2
        await core.shutdown()
        core = make_core(paths, backend, index_factory=factory)
        assert (await core.memory_status())["indexed_chunks"] == 2
        assert (await core.memory.recall("蓝莓")).available
    finally:
        await core.shutdown()
