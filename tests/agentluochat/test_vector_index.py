"""移动向量索引的用户可见排序、生命周期和跨平台召回行为。"""
import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest

from agentluo_lite.infrastructure.models.client import ModelError
from agentluo_lite.infrastructure.storage.vector_index import ChromaVectorIndex, SQLiteVectorIndex
from tests.agentluochat.conftest import configure_one_key, make_core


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
        assert (await core.memory_status())["index"] == previous
        assert [row.id for row in (await core.memory.recall("蓝莓")).items] == [item]
    finally:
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
