"""个人记忆的派生向量索引。名称由构建返回，后续读写必须绑定同一代。"""
from __future__ import annotations

import re
import sqlite3
import threading
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Iterator, Protocol

import numpy as np


class IndexCorrupt(ValueError):
    """已打开但不能信任其中的数据，调用方需要提示重建。"""


class VectorIndex(Protocol):
    def reset(self, name: str) -> str: ...
    def prune(self, keep: str | None) -> None: ...
    def upsert(self, name: str, ids: list[str], vectors: list[list[float]]) -> None: ...
    def query(self, name: str, vector: list[float], limit: int) -> list[str]: ...
    def count(self, name: str) -> int: ...
    def delete(self, name: str, ids: list[str]) -> None: ...
    def close(self) -> None: ...


class ChromaVectorIndex:
    """桌面端保留已有 Chroma 集合名、持久化目录和余弦距离。"""

    def __init__(self, index_root: Path):
        self._directory = index_root / "chroma"
        self._client: Any = None
        self._lock = threading.RLock()

    @contextmanager
    def _opened(self) -> Iterator[Any]:
        # 整个本地操作期间持锁，查询恢复时不能关闭仍在写入或清理的客户端。
        with self._lock:
            if self._client is None:
                import chromadb
                from chromadb.config import Settings

                self._directory.mkdir(parents=True, exist_ok=True)
                self._client = chromadb.PersistentClient(
                    path=str(self._directory),
                    # PersistentClient 仍会从环境选择 API。桌面索引始终使用本机数据库。
                    settings=Settings(
                        chroma_api_impl="chromadb.api.rust.RustBindingsAPI",
                        anonymized_telemetry=False,
                        allow_reset=False,
                        chroma_otel_collection_endpoint="",
                        chroma_otel_granularity=None,
                    ),
                )
            yield self._client

    def reset(self, name: str) -> str:
        generation = f"{name}_{uuid.uuid4().hex}"
        with self._opened() as client:
            client.create_collection(name=generation, metadata={"hnsw:space": "cosine"})
        return generation

    def prune(self, keep: str | None) -> None:
        with self._opened() as client:
            for collection in client.list_collections():
                name = collection.name
                if name != keep and re.fullmatch(r"memory_[0-9a-f]{16}(_[0-9a-f]{32})?", name):
                    client.delete_collection(name)

    def upsert(self, name: str, ids: list[str], vectors: list[list[float]]) -> None:
        with self._opened() as client:
            client.get_collection(name).upsert(ids=ids, embeddings=vectors)

    def query(self, name: str, vector: list[float], limit: int) -> list[str]:
        from chromadb.errors import InternalError

        def search(client: Any) -> list[str]:
            result = client.get_collection(name).query(
                query_embeddings=[vector], n_results=limit, include=["distances"]
            )
            return result["ids"][0]

        with self._opened() as client:
            try:
                return search(client)
            except InternalError as exc:
                # Chroma 1.5.9 清理临时集合后偶发旧集合读句柄失效。只重开同一库并重试
                # 一次本地查询，复用现有向量。重试失败仍交由调用方报告，不重建或外发。
                if "Error creating hnsw segment reader: Nothing found on disk" not in str(exc) or not hasattr(client, "close"):
                    raise
                self.close()
                with self._opened() as reopened:
                    return search(reopened)

    def count(self, name: str) -> int:
        with self._opened() as client:
            return int(client.get_collection(name).count())

    def delete(self, name: str, ids: list[str]) -> None:
        with self._opened() as client:
            client.get_collection(name).delete(ids=ids)

    def close(self) -> None:
        with self._lock:
            if self._client is not None:
                # 早期 Chroma 1.x 客户端没有公开 close。
                if hasattr(self._client, "close"):
                    self._client.close()
                self._client = None


def _unit(vector: list[float]) -> np.ndarray:
    data = np.asarray(vector, dtype=np.float64)
    if data.ndim != 1 or not data.size:
        raise ValueError("向量必须是一维非空数组")
    norm = np.linalg.norm(data)
    if not np.isfinite(norm) or norm == 0:
        raise ValueError("向量范数无效")
    return (data / norm).astype("<f4")


class SQLiteVectorIndex:
    """每一代使用独立派生库，旧档的 vectors.sqlite 仍可直接读取。"""

    def __init__(self, index_root: Path):
        self._root = index_root
        self._lock = threading.Lock()

    def _path(self, name: str) -> Path:
        # 只有本程序生成的代次后缀可以参与文件名，旧代次仍须核验库内 metadata。
        if re.fullmatch(r"v2_[0-9a-f]{32}", name):
            return self._root / f"vectors.{name}.sqlite"
        return self._root / "vectors.sqlite"

    def reset(self, name: str) -> str:
        with self._lock:
            self._root.mkdir(parents=True, exist_ok=True)
            prefix = "v2" if (self._root / "vectors.sqlite").exists() else name
            generation = f"{prefix}_{uuid.uuid4().hex}"
            with closing(sqlite3.connect(self._path(generation))) as db, db:
                db.execute("CREATE TABLE metadata (generation TEXT NOT NULL, dimensions INTEGER)")
                db.execute("INSERT INTO metadata VALUES (?, NULL)", (generation,))
                db.execute("CREATE TABLE vectors (id TEXT PRIMARY KEY, data BLOB NOT NULL) WITHOUT ROWID")
        return generation

    def prune(self, keep: str | None) -> None:
        with self._lock:
            active = self._path(keep) if keep else None
            for path in self._root.glob("vectors*.sqlite"):
                if path != active and re.fullmatch(r"vectors(?:\.v2_[0-9a-f]{32})?\.sqlite", path.name):
                    path.unlink(missing_ok=True)

    @contextmanager
    def _open(self, name: str) -> Iterator[tuple[sqlite3.Connection, int | None]]:
        # mode=rw 保证缺失的索引不能被隐式创建成空结果。
        uri = self._path(name).resolve().as_uri() + "?mode=rw"
        with self._lock, closing(sqlite3.connect(uri, uri=True)) as db, db:
            generation, dimensions = db.execute("SELECT generation, dimensions FROM metadata").fetchone()
            if generation != name:
                raise ValueError("向量索引代次不匹配")
            yield db, dimensions

    def upsert(self, name: str, ids: list[str], vectors: list[list[float]]) -> None:
        if not ids or len(ids) != len(vectors):
            raise ValueError("分块与向量数量不一致")
        rows = [_unit(v) for v in vectors]
        with self._open(name) as (db, dimensions):
            if dimensions is None:
                dimensions = rows[0].size
                db.execute("UPDATE metadata SET dimensions=?", (dimensions,))
            if any(row.size != dimensions for row in rows):
                raise ValueError("索引写入维度不匹配")
            db.executemany("INSERT OR REPLACE INTO vectors VALUES (?, ?)",
                           ((key, row.tobytes()) for key, row in zip(ids, rows)))

    def query(self, name: str, vector: list[float], limit: int) -> list[str]:
        query = _unit(vector)
        top: list[tuple[float, str]] = []
        with self._open(name) as (db, dimensions):
            if dimensions is not None and dimensions != query.size:
                raise ValueError("查询向量维度不匹配")
            cursor = db.execute("SELECT id, data FROM vectors")
            while rows := cursor.fetchmany(256):
                if dimensions is None or any(len(blob) != query.nbytes for _, blob in rows):
                    raise IndexCorrupt("索引中的向量长度无效")
                block = np.frombuffer(b"".join(blob for _, blob in rows), dtype="<f4").reshape(len(rows), dimensions)
                norms = np.einsum("ij,ij->i", block, block)
                if not np.allclose(norms, 1, atol=1e-5):
                    raise IndexCorrupt("索引中的向量损坏")
                scores = np.einsum("ij,j->i", block, query, dtype=np.float64)
                top.extend((-float(score), row[0]) for row, score in zip(rows, scores))
                top.sort()
                del top[limit:]
        return [key for _, key in top]

    def count(self, name: str) -> int:
        with self._open(name) as (db, _):
            return db.execute("SELECT COUNT(*) FROM vectors").fetchone()[0]

    def delete(self, name: str, ids: list[str]) -> None:
        with self._open(name) as (db, _):
            db.executemany("DELETE FROM vectors WHERE id=?", ((key,) for key in ids))

    def close(self) -> None:
        """连接随操作关闭，等待并发扫描结束。"""
        with self._lock:
            pass
