from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from agentluo_lite.infrastructure.lifecycle import run_settled
from agentluo_lite.infrastructure.models.client import ModelClient, ModelError, ModelNotReady
from agentluo_lite.infrastructure.models.config import Endpoint, ModelConfigService
from agentluo_lite.infrastructure.platform.paths import ProfilePaths, write_json_atomic
from agentluo_lite.infrastructure.storage.chat_db import ChatDB
from agentluo_lite.infrastructure.storage.chunks import CHUNKER_VERSION, TOKENIZER_VERSION, split_content, tokenize
from agentluo_lite.infrastructure.storage.memory_db import MemoryDB
from agentluo_lite.infrastructure.storage.vector_index import ChromaVectorIndex, IndexCorrupt, VectorIndex
from agentluo_lite.infrastructure.timeutil import now_iso

log = logging.getLogger(__name__)

MAX_ITEMS = 10
MAX_TOKENS = 6000
POOL_SIZE = 30


def _loads(raw: str | None, default: Any) -> Any:
    try:
        return json.loads(raw) if raw else default
    except (TypeError, ValueError):
        return default


@dataclass
class RecallItem:
    id: str
    kind: str
    speaker: str | None
    title: str | None
    content: str
    occurred_at: str
    score: float = 0.0
    sources: list[str] = field(default_factory=list)
    round_id: str | None = None


@dataclass
class RecallResult:
    items: list[RecallItem] = field(default_factory=list)
    available: bool = False
    reason: str = ""
    truncated: bool = False

    @property
    def empty(self) -> bool:
        return not self.items

    def render(self) -> str:
        if not self.available:
            return ""
        if not self.items:
            return "（长期回忆没有找到与当前话题相关的材料）"
        payload = {
            "items": [
                {
                    "kind": item.kind,
                    "speaker": item.speaker,
                    "title": item.title,
                    "content": item.content,
                    "occurred_at": item.occurred_at,
                }
                for item in self.items
            ],
            "source_truncated": bool(self.truncated),
        }
        prefix = "本次长期回忆有截断，仅提供可用片段，不要声称材料完整。" if self.truncated else ""
        return (prefix + "\n" if prefix else "") + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class MemoryService:
    """方案：memory.sqlite 正本 + 平台向量索引 + BM25 + DashScope 重排。"""

    def __init__(
        self,
        profile: ProfilePaths,
        chat_db: ChatDB,
        memory_db: MemoryDB,
        config: ModelConfigService,
        client: ModelClient,
        index_root: Path,
        *,
        index_factory: Callable[[Path], VectorIndex] | None = None,
    ) -> None:
        self.profile = profile
        self.chat_db = chat_db
        self.db = memory_db
        self.config = config
        self.client = client
        self.index_root = Path(index_root)
        self.index_root.mkdir(parents=True, exist_ok=True)
        self._meta_file = self.index_root / "index_meta.json"
        self._index = (index_factory or ChromaVectorIndex)(self.index_root)
        self._build_lock = asyncio.Lock()
        self._build_running = False
        self._deletions = 0
        self._workers: set[asyncio.Future] = set()
        self._build_progress: dict[str, Any] = {"status": "idle", "processed": 0, "total": 0, "error": ""}

    # ------------------------------------------------------------------ 配置与索引状态
    async def _run_settled(self, func, /, *args, **kwargs):
        return await run_settled(func, *args, track=self._workers, **kwargs)

    async def settle_workers(self) -> None:
        """等待所有记忆工作线程真正结束，供关闭数据库/切换档案前结算。"""
        while True:
            pending = [worker for worker in list(self._workers) if not worker.done()]
            if not pending:
                self._index.close()
                return
            for worker in pending:
                while not worker.done():
                    try:
                        await asyncio.shield(worker)
                    except asyncio.CancelledError:
                        continue
                    except BaseException:  # noqa: BLE001
                        break

    def _embedding_cfg(self) -> dict[str, Any]:
        cfg = self.config.model_cfg("embedding")
        return {
            "base_url": str(cfg.get("base_url") or "").rstrip("/"),
            "model": str(cfg.get("model") or ""),
            "dimensions": int(cfg.get("dimensions") or 1024),
        }

    def _config_hash_for(self, cfg: dict[str, Any]) -> str:
        raw = f"{cfg['base_url']}|{cfg['model']}|{cfg['dimensions']}|{CHUNKER_VERSION}|{TOKENIZER_VERSION}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def _config_hash(self) -> str:
        return self._config_hash_for(self._embedding_cfg())

    def _read_meta(self) -> dict[str, Any]:
        try:
            data = json.loads(self._meta_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data:
                return data
        except FileNotFoundError:
            return {}
        except OSError as exc:
            log.warning("读取个人索引元数据失败：%s", type(exc).__name__)
            return {"status": "unreadable"}
        except ValueError as exc:
            log.warning("解析个人索引元数据失败：%s", type(exc).__name__)
        return {"status": "corrupt"}

    def _write_meta(self, meta: dict[str, Any]) -> None:
        write_json_atomic(self._meta_file, meta)

    def recall_status(self, build_active: bool | None = None) -> dict[str, Any]:
        """长期回忆当前状态：disabled / unconfigured / unbuilt / building / mismatch / corrupt / ready。"""
        enabled = bool(self.config.settings.get("memory.recall_enabled", False))
        embedding = self.config.endpoint("embedding")
        rerank = self.config.endpoint("rerank")
        meta = self._read_meta()
        counts = self.db.counts()
        active = self._build_running if build_active is None else bool(build_active)
        base = {
            "enabled": enabled,
            "embedding_ready": embedding.ready,
            "rerank_ready": rerank.ready,
            "embedding_reason": embedding.reason,
            "rerank_reason": rerank.reason,
            "index": meta,
            "counts": counts,
        }
        if not enabled:
            return {**base, "state": "disabled", "reason": "长期回忆未启用"}
        if not embedding.ready:
            return {**base, "state": "unconfigured", "reason": f"文本向量化未就绪：{embedding.reason}"}
        if not rerank.ready:
            return {**base, "state": "unconfigured", "reason": f"检索重排未就绪：{rerank.reason}"}
        if active:
            return {**base, "state": "building", "reason": "索引正在建立中"}
        if not meta:
            return {**base, "state": "unbuilt", "reason": "尚未建立个人记忆索引，需要确认后建立"}
        if meta.get("status") == "unreadable":
            return {**base, "state": "error", "reason": "暂时无法读取个人索引元数据，请检查权限后重试"}
        if meta.get("status") == "corrupt":
            return {**base, "state": "corrupt", "reason": "个人向量索引损坏，需要重新建立"}
        if meta.get("status") == "building":
            return {
                **base,
                "state": "error",
                "reason": "上次索引建立被中断（无活动任务），需要重新确认建立",
            }
        if meta.get("status") != "ready":
            return {**base, "state": "error", "reason": f"索引不可用：{meta.get('error') or '上次建立失败'}"}
        config_hash = meta.get("config_hash")
        if not isinstance(config_hash, str) or not config_hash:
            return {**base, "state": "corrupt", "reason": "向量索引元数据损坏，需要重新建立"}
        if config_hash != self._config_hash():
            return {**base, "state": "mismatch", "reason": "向量模型、维度或分片规则已变更，需要重新建立索引"}
        collection_name = meta.get("collection")
        if not isinstance(collection_name, str) or not collection_name:
            return {**base, "state": "corrupt", "reason": "向量索引元数据损坏，需要重新建立"}
        indexed = meta.get("total_chunks")
        if type(indexed) is not int or indexed < 0:
            return {**base, "state": "corrupt", "reason": "向量索引元数据损坏，需要重新建立"}
        try:
            count = self._index.count(collection_name)
        except Exception:  # noqa: BLE001
            return {**base, "state": "corrupt", "reason": "本地向量索引缺失或损坏，需要重新建立"}
        if count != indexed or indexed > counts["chunks"]:
            return {**base, "state": "corrupt", "reason": "向量索引与记忆正本数量不一致，需要重新建立"}
        # 索引建立后新增的正本条目尚未向量化：不视为损坏；新条目仍可被关键词检索命中，
        # 重建索引时会在稳定快照之后自动补齐。
        pending = counts["chunks"] - indexed
        return {**base, "state": "ready", "reason": "", "pending_chunks": max(0, pending), "indexed_chunks": indexed}

    # ------------------------------------------------------------------ 写入
    async def write_item(
        self,
        *,
        kind: str,
        source_type: str,
        source_id: str,
        content: str,
        speaker: str | None = None,
        title: str | None = None,
        occurred_at: str | None = None,
        history_only: bool = False,
        read_only: bool = False,
        meta: dict[str, Any] | None = None,
    ) -> tuple[str, bool]:
        text = (content or "").strip()
        if not text:
            raise ValueError("记忆内容不能为空")
        chunks = split_content(text)
        return await self._run_settled(
            self.db.write_item,
            {
                "kind": kind,
                "source_type": source_type,
                "source_id": source_id,
                "content": text,
                "speaker": speaker,
                "title": title,
                "occurred_at": occurred_at or now_iso(),
                "history_only": history_only,
                "read_only": read_only,
                "meta": meta or {},
            },
            chunks,
            tokenize,
        )

    async def write_chat_round(self, round_id: str, *, user_rows: Sequence[dict[str, Any]], character_rows: Sequence[dict[str, Any]]) -> dict[str, str]:
        """轮次结束后写入记忆正本；业务库 memory_state 在正本提交后更新（不等待远端向量）。"""
        ids: dict[str, str] = {}
        try:
            if user_rows:
                content = "\n".join(str(r.get("model_content") or r.get("content") or "").strip() for r in user_rows if str(r.get("model_content") or r.get("content") or "").strip())
                if content:
                    item_id, _ = await self.write_item(
                        kind="chat",
                        source_type="chat_round",
                        source_id=f"{round_id}:user",
                        content=content,
                        speaker="user",
                        occurred_at=str(user_rows[-1].get("created_at") or now_iso()),
                        meta={"round_id": round_id},
                    )
                    ids["user"] = item_id
            if character_rows:
                content = "\n".join(str(r.get("content") or "").strip() for r in character_rows if str(r.get("content") or "").strip())
                if content:
                    item_id, _ = await self.write_item(
                        kind="proactive" if not user_rows else "chat",
                        source_type="chat_round",
                        source_id=f"{round_id}:{'proactive' if not user_rows else 'character'}",
                        content=content,
                        speaker="character",
                        occurred_at=str(character_rows[-1].get("created_at") or now_iso()),
                        meta={"round_id": round_id},
                    )
                    ids["character"] = item_id
            self.chat_db.execute(
                "UPDATE rounds SET memory_state=? WHERE id=?",
                ("written" if ids else "none", round_id),
            )
            return ids
        except Exception:
            self.chat_db.execute("UPDATE rounds SET memory_state='failed' WHERE id=?", (round_id,))
            raise

    async def write_dynamic_post(self, post: dict[str, Any]) -> str | None:
        if int(post.get("read_only") or 0) or not str(post.get("content") or "").strip():
            return None
        source_type = "diary" if post.get("source_type") == "diary" else "dynamic_post"
        if post.get("author_type") != "user" and source_type != "diary":
            return None
        kind = "diary" if source_type == "diary" else "dynamic_post"
        item_id, _ = await self.write_item(
            kind=kind,
            source_type=source_type,
            source_id=str(post["id"]),
            content=str(post["content"]),
            speaker=str(post.get("author_type") or "user"),
            occurred_at=str(post.get("created_at") or now_iso()),
            meta={"dynamic_id": post["id"]},
        )
        self.chat_db.execute("UPDATE dynamic_posts SET memory_status='written' WHERE id=?", (post["id"],))
        return item_id

    async def write_dynamic_comment(self, comment: dict[str, Any]) -> str | None:
        if int(comment.get("read_only") or 0) or comment.get("author_type") != "user" or not str(comment.get("content") or "").strip():
            return None
        item_id, _ = await self.write_item(
            kind="dynamic_comment",
            source_type="dynamic_comment",
            source_id=str(comment["id"]),
            content=str(comment["content"]),
            speaker=str(comment.get("author_type") or "user"),
            occurred_at=str(comment.get("created_at") or now_iso()),
            meta={"dynamic_id": comment["dynamic_id"], "parent_comment_id": comment.get("parent_comment_id")},
        )
        self.chat_db.execute("UPDATE dynamic_comments SET memory_status='written' WHERE id=?", (comment["id"],))
        return item_id

    # ------------------------------------------------------------------ 索引建立
    def begin_build(self) -> None:
        """从任务获准时就清空上次进度，不改动已发布的索引。"""
        self._build_progress = {"status": "building", "processed": 0, "total": 0, "error": ""}

    async def build_index(
        self,
        *,
        progress: Callable[[dict[str, Any]], Any] | None = None,
        cancel_event: asyncio.Event | None = None,
        endpoint: Endpoint | None = None,
    ) -> dict[str, Any]:
        """用户确认后建立索引：稳定快照 → 嵌入/写入新集合 → 补齐新增 → 核验 → 切换元数据。"""
        self.begin_build()
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError
            endpoint = endpoint or self.config.endpoint("embedding")
            if not endpoint.ready:
                raise ModelNotReady("文本向量化未就绪，无法建立索引")
            async with self._build_lock:
                self._build_running = True
                try:
                    self.client.check_binding(endpoint)
                    return await self._build_index_locked(
                        progress=progress, cancel_event=cancel_event, endpoint=endpoint
                    )
                finally:
                    self._build_running = False
        except asyncio.CancelledError:
            # 发布指针已切换后只剩清理，此时取消不能撤销成功的构建。
            if self._build_progress["status"] == "building":
                self._build_progress.update(status="cancelled", error="已取消建立索引")
            raise
        except Exception as exc:
            message = self._build_error(exc)
            log.warning("建立长期回忆索引失败：%s", message)
            self._build_progress.update(status="error", error=message)
            if progress is not None:
                try:
                    progress(dict(self._build_progress))
                except Exception:  # noqa: BLE001
                    log.warning("发送索引建立失败进度时出错")
            if isinstance(exc, ModelError):
                raise
            raise ModelError(message) from exc

    @staticmethod
    def _build_error(exc: Exception) -> str:
        return str(exc)[:200] if isinstance(exc, ModelError) else f"索引建立失败（{type(exc).__name__}）"

    async def _build_index_locked(
        self,
        *,
        progress: Callable[[dict[str, Any]], Any] | None,
        cancel_event: asyncio.Event | None,
        endpoint: Endpoint,
    ) -> dict[str, Any]:
        cfg = self._embedding_cfg()
        config_hash = self._config_hash_for(cfg)
        collection_name = f"memory_{config_hash}"
        meta = {
            "status": "building",
            "config_hash": config_hash,
            "collection": collection_name,
            "embedding_provider": cfg["base_url"],
            "embedding_model": cfg["model"],
            "dimensions": cfg["dimensions"],
            "chunker_version": CHUNKER_VERSION,
            "tokenizer_version": TOKENIZER_VERSION,
            "started_at": now_iso(),
            "processed": 0,
            "total": 0,
        }
        # index_meta.json 是唯一的发布指针。已有可用代次时，进度只保存在本次任务中。
        previous = self._read_meta()
        if previous.get("status") == "unreadable":
            # 无法确定哪一代正在使用时，不能覆盖发布指针，也不能清理任何集合。
            raise ModelError("暂时无法读取个人索引元数据，请检查权限后重试")
        active = previous.get("collection") if previous.get("status") == "ready" else None
        if not isinstance(active, str) or not active:
            active = None
            self._write_meta(meta)
        processed_ids: set[str] = set()
        deletions = self._deletions

        def check_snapshot() -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError
            if deletions != self._deletions:
                raise ModelError("构建期间有记忆被删除，已停止使用旧快照，请重新确认建立索引")

        def emit(processed: int, total: int, phase: str) -> None:
            self._build_progress = {
                "status": "building", "processed": processed, "total": total, "error": "", "phase": phase,
            }
            if progress is not None:
                try:
                    progress(dict(self._build_progress))
                except Exception:  # noqa: BLE001
                    pass

        try:
            collection_name = await self._run_settled(self._reset_collection, collection_name)
            meta["collection"] = collection_name
            initial = await self._run_settled(self.db.all_chunks)
            total = len(initial)
            emit(0, total, "snapshot")

            async def embed_batch(batch: list[dict[str, Any]], phase: str) -> None:
                check_snapshot()
                texts = [str(c["chunk_text"]) for c in batch]
                vectors = await self.client.embed(texts, endpoint=endpoint, confirmed=True)
                if len(vectors) != len(batch):
                    raise ModelError("embedding 返回数量与待处理分片不一致")
                for chunk, vector in zip(batch, vectors):
                    if len(vector) != cfg["dimensions"]:
                        raise ModelError("embedding 维度与配置不一致")
                await self._run_settled(
                    self._index.upsert,
                    collection_name,
                    [str(c["id"]) for c in batch],
                    vectors,
                )
                processed_ids.update(str(c["id"]) for c in batch)
                emit(len(processed_ids), max(total, len(processed_ids)), phase)

            # 百炼 text-embedding-v4 单次最多接收 10 条文本。
            batch_size = 10
            for start in range(0, len(initial), batch_size):
                await embed_batch(initial[start : start + batch_size], "snapshot")
            # 补齐构建期间新增的材料（稳定快照之后写入的）
            for _round in range(8):
                current = await self._run_settled(self.db.all_chunks)
                pending = [c for c in current if str(c["id"]) not in processed_ids]
                if not pending:
                    break
                emit(len(processed_ids), len(current), "catch_up")
                for start in range(0, len(pending), batch_size):
                    await embed_batch(pending[start : start + batch_size], "catch_up")
            final_chunks = await self._run_settled(self.db.all_chunks)
            final_ids = {str(c["id"]) for c in final_chunks}
            if final_ids != processed_ids:
                raise ModelError("索引补齐后与记忆正本仍不一致，请重试")
            count = await self._run_settled(self._index.count, collection_name)
            if count != len(final_ids):
                raise ModelError("向量索引核验失败：数量与正本不一致")
            check_snapshot()
            self.client.check_binding(endpoint)
            ready_meta = {
                **meta,
                "status": "ready",
                "built_at": now_iso(),
                "processed": len(processed_ids),
                "total": len(final_ids),
                "total_chunks": len(final_ids),
                "error": "",
            }
            self._write_meta(ready_meta)
            active = collection_name
            self._build_progress = {
                "status": "ready", "processed": len(processed_ids), "total": len(final_ids), "error": "",
            }
            if progress is not None:
                try:
                    progress(dict(self._build_progress))
                except Exception:  # noqa: BLE001
                    pass
            return ready_meta
        except asyncio.CancelledError:
            if active is None:
                self._write_meta({**meta, "status": "error", "error": "索引建立被中断（退出/取消），需要重新确认建立"})
            raise
        except Exception as exc:  # noqa: BLE001
            if active is None:
                self._write_meta({**meta, "status": "error", "error": self._build_error(exc)})
            raise
        finally:
            # 工作线程已结算。清理失败不应撤销已发布代次，下一次显式重建仍会清理。
            try:
                await self._run_settled(self._index.prune, active)
            except Exception as exc:  # noqa: BLE001
                log.warning("清理未使用的向量索引失败：%s", type(exc).__name__)

    def reset_orphaned_build(self) -> bool:
        """把没有活动任务的持久化 building 标记改为可重试的错误状态。"""
        meta = self._read_meta()
        if meta.get("status") != "building":
            return False
        message = "索引建立被中断（无活动任务），需要重新确认建立"
        self._write_meta({**meta, "status": "error", "error": message})
        self._build_progress = {
            "status": "error",
            "processed": int(meta.get("processed") or 0),
            "total": int(meta.get("total") or 0),
            "error": message,
        }
        return True

    def _reset_collection(self, name: str) -> str:
        return self._index.reset(name)

    def build_progress(self) -> dict[str, Any]:
        return dict(self._build_progress)

    # ------------------------------------------------------------------ 召回
    def _bm25_rank(self, query: str, *, exclude_rounds: set[str], exclude_texts: set[str], limit: int) -> list[tuple[str, float]]:
        query_tokens = Counter(tokenize(query))
        if not query_tokens:
            return []
        chunks = self.db.all_chunks()
        docs: list[tuple[dict[str, Any], Counter[str], int]] = []
        for chunk in chunks:
            meta = _loads(chunk.get("meta_json"), {})
            if str(meta.get("round_id") or "") in exclude_rounds:
                continue
            if chunk["chunk_text"] in exclude_texts:
                continue
            counts = Counter(tokenize(chunk["chunk_text"]))
            docs.append((chunk, counts, max(1, int(chunk.get("token_count") or 1))))
        if not docs:
            return []
        total = len(docs)
        avgdl = sum(dl for _, _, dl in docs) / total
        df = {token: sum(1 for _, counts, _ in docs if token in counts) for token in query_tokens}
        best: dict[str, float] = {}
        for chunk, counts, dl in docs:
            score = 0.0
            for token, qtf in query_tokens.items():
                tf = counts.get(token, 0)
                if not tf:
                    continue
                idf = math.log(1 + (total - df[token] + 0.5) / (df[token] + 0.5))
                tf_part = tf * 2.5 / (tf + 1.5 * (0.25 + 0.75 * dl / avgdl))
                score += idf * tf_part * (1 + math.log(qtf))
            if score > 0 and score > best.get(chunk["memory_id"], 0.0):
                best[chunk["memory_id"]] = score
        return sorted(best.items(), key=lambda pair: (-pair[1], pair[0]))[:limit]

    @staticmethod
    def _normalize_query(query: str) -> str:
        return (query or "").strip()

    @staticmethod
    def _chunk_allowed(chunks, exclude_rounds, exclude_texts):
        chunk_by_id = {str(c["id"]): c for c in chunks}

        def allowed(chunk_id: str) -> bool:
            chunk = chunk_by_id.get(chunk_id)
            if chunk is None:
                return False
            meta_j = _loads(chunk.get("meta_json"), {})
            if str(meta_j.get("round_id") or "") in exclude_rounds:
                return False
            if chunk["chunk_text"] in exclude_texts:
                return False
            return True

        return chunk_by_id, allowed

    async def _vector_rank(self, query_vec, meta, chunks, chunk_by_id, allowed, *, limit: int) -> list[tuple[str, float]]:
        n = min(max(limit, 1), len(chunks))
        ids = await self._run_settled(self._index.query, str(meta["collection"]), query_vec, n)
        vector_ids = [i for i in ids if i in chunk_by_id and allowed(i)]
        vector_rank: list[tuple[str, float]] = []
        seen_mem: set[str] = set()
        for chunk_id in vector_ids:
            mem_id = str(chunk_by_id[chunk_id]["memory_id"])
            if mem_id not in seen_mem:
                seen_mem.add(mem_id)
                vector_rank.append((mem_id, 1.0))
            if len(vector_rank) >= limit:
                break
        return vector_rank

    @staticmethod
    def _fuse_ranks(
        vector_rank: list[tuple[str, float]], keyword_rank: list[tuple[str, float]]
    ) -> tuple[dict[str, float], dict[str, list[str]]]:
        k = 60.0
        fused: dict[str, float] = {}
        sources: dict[str, list[str]] = {}
        for source, ranked in (("vector", vector_rank), ("keyword", keyword_rank)):
            for rank, (mem_id, _score) in enumerate(ranked):
                fused[mem_id] = fused.get(mem_id, 0.0) + 1.0 / (k + rank + 1)
                sources.setdefault(mem_id, []).append(source)
        return fused, sources

    def _ranked_candidates(self, fused: dict[str, float], sources: dict[str, list[str]]) -> list[RecallItem]:
        candidates: list[RecallItem] = []
        for mem_id, score in sorted(fused.items(), key=lambda pair: (-pair[1], pair[0])):
            row = self.db.get_item(mem_id)
            if row is None or row["history_only"]:
                continue
            meta_row = _loads(row.get("meta_json"), {})
            candidates.append(
                RecallItem(
                    id=row["id"], kind=row["kind"], speaker=row.get("speaker"), title=row.get("title"),
                    content=row["content"], occurred_at=row["occurred_at"], score=score,
                    sources=sources.get(mem_id, []), round_id=meta_row.get("round_id"),
                )
            )
        return candidates

    def _expand_round_pairs(self, candidates: list[RecallItem], limit: int) -> list[RecallItem]:
        # 同轮补全另一侧（不挤掉直接命中，仅作上下文补充）
        expanded = list(candidates)
        seen_ids = {c.id for c in candidates}
        for item in list(candidates):
            if not item.round_id:
                continue
            row = self.db.get_item(item.id)
            meta_row = _loads(row.get("meta_json") if row else None, {})
            round_id = meta_row.get("round_id")
            if not round_id:
                continue
            for other in self.db.query(
                "SELECT * FROM memory_items WHERE json_extract(meta_json, '$.round_id')=? AND history_only=0",
                (round_id,),
            ):
                if other["id"] not in seen_ids and len(expanded) < limit * 2:
                    seen_ids.add(other["id"])
                    expanded.append(
                        RecallItem(
                            id=other["id"], kind=other["kind"], speaker=other.get("speaker"), title=other.get("title"),
                            content=other["content"], occurred_at=other["occurred_at"], score=0.0,
                            sources=["round_pair"], round_id=round_id,
                        )
                    )
        return expanded

    @staticmethod
    def _rerank_documents(items: list[RecallItem]) -> list[str]:
        return [
            f"{item.speaker or item.kind}：{item.title + '｜' if item.title else ''}{item.content}"
            for item in items
        ]

    async def _rerank_items(self, text: str, items: list[RecallItem], endpoint: Endpoint) -> list[RecallItem]:
        documents = self._rerank_documents(items)
        reranked = await self.client.rerank(text, documents, top_n=len(documents), endpoint=endpoint)
        if len(reranked) != len(documents):
            raise ModelError("重排返回条目不完整")
        return [items[index] for index, _score in reranked]

    def revalidate(self, result: RecallResult) -> RecallResult:
        """重排、点歌等异步步骤后，撤权和已从正本移除的材料即刻生效。"""
        if not result.available:
            return result
        if not self.config.settings.get("memory.recall_enabled", False):
            return RecallResult(available=False, reason="长期回忆未启用")
        current = []
        for item in result.items:
            row = self.db.get_item(item.id)
            if row and not row["history_only"] and all(
                row.get(field) == getattr(item, field) for field in ("kind", "speaker", "title", "content", "occurred_at")
            ):
                current.append(item)
        return RecallResult(items=current, available=True, truncated=result.truncated)

    @staticmethod
    def _select_within_budget(ordered: list[RecallItem]) -> tuple[list[RecallItem], bool]:
        selected: list[RecallItem] = []
        used = 0
        truncated = False
        for item in ordered:
            cost = len(item.content) + len(item.title or "") + 20
            if len(selected) >= MAX_ITEMS or (selected and used + cost > MAX_TOKENS):
                truncated = True
                continue
            selected.append(item)
            used += cost
        return selected, truncated

    async def recall(
        self,
        query: str,
        *,
        exclude_round_ids: Iterable[str] = (),
        exclude_texts: Iterable[str] = (),
        limit: int = POOL_SIZE,
    ) -> RecallResult:
        status = self.recall_status()
        if status["state"] != "ready":
            return RecallResult(available=False, reason=status["reason"])
        text = self._normalize_query(query)
        if not text:
            return RecallResult(available=True)
        exclude_rounds = {str(v) for v in exclude_round_ids if v}
        exclude_set = {str(v) for v in exclude_texts if v}
        meta = self._read_meta()
        embedding = self.config.endpoint("embedding")
        rerank = self.config.endpoint("rerank")
        try:
            chunks = await self._run_settled(self.db.all_chunks)
            if not chunks:
                return RecallResult(available=True)
            query_vec = (await self.client.embed([text], endpoint=embedding))[0]
            chunk_by_id, allowed = self._chunk_allowed(chunks, exclude_rounds, exclude_set)
            vector_rank = await self._vector_rank(
                query_vec, meta, chunks, chunk_by_id, allowed, limit=limit
            )
            keyword_rank = await self._run_settled(
                self._bm25_rank, text, exclude_rounds=exclude_rounds, exclude_texts=exclude_set, limit=limit
            )
            fused, sources = self._fuse_ranks(vector_rank, keyword_rank)
            if not fused:
                return RecallResult(available=True)
            candidates = self._ranked_candidates(fused, sources)
            expanded = self._expand_round_pairs(candidates, limit)
            ordered = await self._rerank_items(text, expanded, rerank)
            selected, truncated = self._select_within_budget(ordered)
            return self.revalidate(RecallResult(items=selected, available=True, truncated=truncated))
        except IndexCorrupt as exc:
            log.warning("长期回忆检索时检测到索引损坏：%s", exc)
            if meta == self._read_meta():
                self._write_meta({**meta, "status": "corrupt"})
            return RecallResult(available=False, reason="个人向量索引损坏，需要重新建立")
        except ModelNotReady as exc:
            return RecallResult(available=False, reason=f"长期回忆未就绪：{exc}")
        except Exception as exc:  # noqa: BLE001
            log.warning("长期回忆检索失败：%s", type(exc).__name__)
            return RecallResult(available=False, reason=f"长期回忆检索失败（{type(exc).__name__}），本轮未使用长期回忆")

    # ------------------------------------------------------------------ 列表/删除
    def list_items(self, *, limit: int = 200, offset: int = 0) -> list[dict[str, Any]]:
        return self.db.list_items(limit=limit, offset=offset)

    def delete_item(self, item_id: str) -> bool:
        chunk_ids = [str(r["id"]) for r in self.db.query("SELECT id FROM memory_chunks WHERE memory_id=?", (item_id,))]
        if not self.db.delete_item(item_id):
            return False
        self._deletions += 1
        meta = self._read_meta()
        if meta.get("status") == "ready" and meta.get("config_hash") == self._config_hash():
            try:
                collection = str(meta.get("collection") or "")
                if chunk_ids:
                    self._index.delete(collection, chunk_ids)
                meta["total_chunks"] = self._index.count(collection)
                self._write_meta(meta)
            except Exception as exc:  # noqa: BLE001
                log.warning("删除记忆时清理向量索引失败：%s", type(exc).__name__)
                self._write_meta({**meta, "status": "error", "error": "向量索引需要重新建立"})
        return True
