from __future__ import annotations

import copy
import json

import pytest

from agentluo_lite.infrastructure.storage.archive import ArchiveError, inspect_upstream_v2
from tests.agentluochat.test_archive import make_v2_payload, package_v2


def _payload() -> tuple[dict, dict[str, bytes]]:
    payload, files = make_v2_payload()
    return copy.deepcopy(payload), files


def test_round_materials_must_reference_real_conversation(tmp_path) -> None:
    payload, files = _payload()
    payload["chat_rounds"][0]["materials_json"] = json.dumps([{"message_id": "missing-conv"}])
    with pytest.raises(ArchiveError):
        inspect_upstream_v2(package_v2(tmp_path / "dangling-round-material.zip", payload, files))


def test_round_materials_accept_real_conversation_uuid(tmp_path) -> None:
    payload, files = _payload()
    payload["chat_rounds"][0]["materials_json"] = json.dumps([{"message_id": "conv-1"}, {"message_id": "conv-2"}])
    loaded = inspect_upstream_v2(package_v2(tmp_path / "valid-round-material.zip", payload, files))
    assert loaded["counts"]["chat_rounds"] == 1


def test_chat_round_memory_object_may_predate_missing_chat_round(tmp_path) -> None:
    payload, files = _payload()
    # 原项目格式校验不要求记忆对象必须能在 chat_rounds 中找到对应轮次；例如旧版迁移或清理后
    # 仅保留了记忆对象。Lite 导入只保留正文与来源字段，不依赖聊天轮次表。
    payload["memory_objects"][0]["source_record_id"] = "missing-round"
    loaded = inspect_upstream_v2(package_v2(tmp_path / "orphan-round-object.zip", payload, files))
    assert loaded["counts"]["memory_objects"] == 2


def test_legacy_fact_with_chat_round_namespace_is_not_rejected(tmp_path) -> None:
    payload, files = _payload()
    payload["memory_objects"].append(
        {
            "id": "obj-legacy-chat", "kind": "accepted_fact", "source_namespace": "chat_round",
            "source_record_id": "legacy-round-reference", "owner_character_id": "luotianyi",
            "subject_user_id": "src-user", "visibility": "user_private",
            "occurred_at": None, "created_at": "2026-01-02T03:04:05+00:00",
        }
    )
    loaded = inspect_upstream_v2(package_v2(tmp_path / "legacy-chat-fact.zip", payload, files))
    assert loaded["counts"]["memory_objects"] == 3


def test_dynamic_thread_object_requires_real_post_without_contents(tmp_path) -> None:
    payload, files = _payload()
    # 没有帖子/评论记忆内容时，动态线程对象本身仍必须指向真实私密动态
    payload["memories"] = [row for row in payload["memories"] if row["object_id"] != "obj-dyn"]
    payload["memory_acceptances"] = [row for row in payload["memory_acceptances"] if row["object_id"] != "obj-dyn"]
    payload["memory_objects"][1]["source_record_id"] = "missing-post"
    with pytest.raises(ArchiveError):
        inspect_upstream_v2(package_v2(tmp_path / "dangling-dynamic-object.zip", payload, files))


def test_dynamic_thread_object_requires_private_post_namespace(tmp_path) -> None:
    payload, files = _payload()
    payload["memories"] = [row for row in payload["memories"] if row["object_id"] != "obj-dyn"]
    payload["memory_acceptances"] = [row for row in payload["memory_acceptances"] if row["object_id"] != "obj-dyn"]
    payload["memory_objects"][1]["source_namespace"] = "dynamic_comment"
    with pytest.raises(ArchiveError):
        inspect_upstream_v2(package_v2(tmp_path / "bad-dynamic-namespace.zip", payload, files))


def test_dynamic_thread_acceptance_comment_source_differs_from_object_source(tmp_path) -> None:
    payload, files = _payload()
    # 对象来源是帖子 post-1，但评论接纳记录来源是 comment-1；这是合法注释路径
    obj = next(row for row in payload["memory_objects"] if row["id"] == "obj-dyn")
    acc = next(row for row in payload["memory_acceptances"] if row["id"] == "acc-comment")
    assert obj["source_record_id"] == "post-1" and acc["source_record_id"] == "comment-1"
    loaded = inspect_upstream_v2(package_v2(tmp_path / "comment-source.zip", payload, files))
    assert loaded["counts"]["memory_objects"] == 2


def test_unknown_external_namespace_and_nullable_fields_are_preserved(tmp_path) -> None:
    payload, files = _payload()
    stamp = "2026-01-02T03:04:05+00:00"
    # 未知外部命名空间不得被误当成已知轮次/动态引用拒绝；可空字段继续保持可空
    payload["memory_objects"].append(
        {
            "id": "obj-external", "kind": "external_note", "source_namespace": "external_ns",
            "source_record_id": "external-1", "owner_character_id": "luotianyi", "subject_user_id": "src-user",
            "visibility": "user_private", "occurred_at": None, "created_at": stamp,
        }
    )
    payload["memory_acceptances"].append(
        {
            "id": "acc-external", "owner_character_id": "luotianyi", "source_namespace": "external_ns",
            "source_record_id": "external-1", "input_kind": "external", "object_id": "obj-external",
            "input_hash": "e" * 64, "created_at": stamp,
        }
    )
    payload["memories"].append(
        {
            "id": "mem-external", "object_id": "obj-external", "acceptance_id": "acc-external",
            "content_kind": "note", "position": 0, "owner_character_id": "luotianyi",
            "subject_user_id": "src-user", "visibility": "user_private", "content": "外部记录内容。",
            "material_map": [], "reply_to_content_id": None, "occurred_at": None, "created_at": stamp,
        }
    )
    payload["conversations"][0]["meta_data"] = None
    payload["dynamic_posts"][0]["source_id"] = None
    payload["call_sessions"][0]["outcome"] = None
    payload["call_sessions"][0]["disconnected_at"] = None
    loaded = inspect_upstream_v2(package_v2(tmp_path / "external.zip", payload, files))
    assert loaded["counts"]["memory_objects"] == 3 and loaded["counts"]["memories"] == 4
