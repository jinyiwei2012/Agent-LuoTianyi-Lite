from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from agentluo_lite.infrastructure.storage.archive import ArchiveError, inspect_lite_backup, inspect_upstream_v2
from tests.agentluochat.conftest import AutoPlayback, configure_one_key, make_core, wait_until

OWNER = "src-user"
STAMP = "2026-01-02T03:04:05+00:00"
NAIVE = "2026-01-02T11:04:05"


def _json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def make_v2_payload() -> tuple[dict, dict[str, bytes]]:
    image = b"\x89PNG\r\n\x1a\n" + b"fake-image-bytes"
    audio = b"RIFF" + b"fake-audio-bytes"
    image_sha = hashlib.sha256(image).hexdigest()
    audio_sha = hashlib.sha256(audio).hexdigest()
    ownership = {"owner_character_id": "luotianyi", "subject_user_id": OWNER, "occurred_at": STAMP, "created_at": STAMP}
    payload = {
        "format": "agentluo-data",
        "version": 2,
        "scope": "all",
        "source_user_id": OWNER,
        "exported_at": "2026-02-01T08:00:00+00:00",
        "warnings": ["media media-missing is unavailable"],
        "profile": {"description": "旧画像：喜欢音乐。", "preferences": {"nickname": "阿漂", "speaking_style": "活泼"}},
        "conversations": [
            {"uuid": "conv-1", "user_id": OWNER, "character_id": "luotianyi", "timestamp": NAIVE, "source": "user", "type": "text", "content": "旧消息一", "meta_data": "{}"},
            {"uuid": "conv-2", "user_id": OWNER, "character_id": "luotianyi", "timestamp": NAIVE, "source": "agent", "type": "text", "content": "旧回复一", "meta_data": "{}"},
            {"uuid": "conv-3", "user_id": OWNER, "character_id": "luotianyi", "timestamp": NAIVE, "source": "user", "type": "image", "content": "[图片]", "meta_data": json.dumps({"media_id": "media-img"})},
            {"uuid": "conv-4", "user_id": OWNER, "character_id": "luotianyi", "timestamp": NAIVE, "source": "user", "type": "audio", "content": "", "meta_data": json.dumps({"media_id": "media-aud"})},
            {"uuid": "conv-call", "user_id": OWNER, "character_id": "luotianyi", "timestamp": NAIVE, "source": "user", "type": "call", "content": "[通话]", "meta_data": json.dumps({"call_id": "call-1", "summary": "测试通话概要", "active_duration_ms": 1500, "outcome": "connected", "end_reason": "user_hangup"})},
        ],
        "contexts": [
            {"character_id": "luotianyi", "context_summary": "旧摘要：聊过音乐。", "context_memory_count": 2, "maintenance_entry_id": None, "updated_at": STAMP},
        ],
        "media": [
            {"id": "media-img", "kind": "image", "mime_type": "image/png", "duration_ms": None, "path": "media/media-img/content.bin", "sha256": image_sha},
            {"id": "media-aud", "kind": "audio", "mime_type": "audio/wav", "duration_ms": 1200, "path": "media/media-aud/content.bin", "sha256": audio_sha},
            {"id": "media-missing", "kind": "audio", "mime_type": "audio/mpeg", "duration_ms": None, "path": None, "sha256": None},
        ],
        "memory_objects": [
            {**ownership, "id": "obj-chat", "kind": "chat_round", "source_namespace": "chat_round", "source_record_id": "round-old", "visibility": "user_private"},
            {**ownership, "id": "obj-dyn", "kind": "dynamic_thread", "source_namespace": "dynamic_post", "source_record_id": "post-1", "visibility": "user_private"},
        ],
        "memory_acceptances": [
            {"id": "acc-chat", "owner_character_id": "luotianyi", "source_namespace": "chat_round", "source_record_id": "round-old", "input_kind": "chat_round", "object_id": "obj-chat", "input_hash": "a" * 64, "created_at": STAMP},
            {"id": "acc-post", "owner_character_id": "luotianyi", "source_namespace": "dynamic_post", "source_record_id": "post-1", "input_kind": "dynamic_post", "object_id": "obj-dyn", "input_hash": "b" * 64, "created_at": STAMP},
            {"id": "acc-comment", "owner_character_id": "luotianyi", "source_namespace": "dynamic_comment", "source_record_id": "comment-1", "input_kind": "dynamic_comment", "object_id": "obj-dyn", "input_hash": "c" * 64, "created_at": STAMP},
        ],
        "memories": [
            {
                **ownership, "id": "mem-chat", "object_id": "obj-chat", "acceptance_id": "acc-chat", "content_kind": "user_turn",
                "position": 0, "visibility": "user_private", "content": "我喜欢薄荷味的汽水。", "material_map": [], "reply_to_content_id": None,
            },
            {
                **ownership, "id": "mem-post", "object_id": "obj-dyn", "acceptance_id": "acc-post", "content_kind": "post",
                "position": 0, "visibility": "user_private", "content": "旧帖正文：今天看了星星。",
                "material_map": [{"source_namespace": "dynamic_post", "source_record_id": "post-1", "start": 0, "end": len("旧帖正文：今天看了星星。"), "position": 0}],
                "reply_to_content_id": None,
            },
            {
                **ownership, "id": "mem-comment", "object_id": "obj-dyn", "acceptance_id": "acc-comment", "content_kind": "comment",
                "position": 1, "visibility": "user_character_private", "content": "旧评论：星星很亮。",
                "material_map": [{"source_namespace": "dynamic_comment", "source_record_id": "comment-1", "start": 0, "end": len("旧评论：星星很亮。"), "position": 0}],
                "reply_to_content_id": "mem-post",
            },
        ],
        "chat_rounds": [
            {"round_id": "round-old", "character_id": "luotianyi", "user_id": OWNER, "kind": "chat", "status": "completed", "memory_write_state": "written", "occurred_at": STAMP, "materials_json": json.dumps([{"message_id": "conv-1"}])},
        ],
        "chat_maintenance": [],
        "call_sessions": [
            {
                "call_id": "call-1", "user_id": OWNER, "character_id": "luotianyi", "state": "ended", "outcome": "connected",
                "end_reason": "user_hangup", "requested_at": STAMP, "connected_at": STAMP, "disconnected_at": None,
                "ended_at": "2026-01-02T03:04:07+00:00", "active_duration_ms": 1500, "summary_status": "done",
                "maintenance_status": "done", "conversation_id": None, "maintenance_turn_seq": 0,
                "settlement_input_digest": "d" * 64, "created_at": STAMP, "updated_at": STAMP,
            },
        ],
        "call_maintenance": [],
        "dynamic_posts": [
            {
                "id": "post-1", "author_type": "user", "author_id": OWNER, "owner_user_id": OWNER, "visibility": "private",
                "content": "旧帖正文：今天看了星星。", "image_refs": json.dumps(["media-img"]), "source_type": "user_post", "source_id": None,
                "allow_comment": 1, "memory_policy": "auto", "memory_status": "written", "reply_status": "pending",
                "status": "published", "created_at": STAMP, "updated_at": STAMP,
            },
        ],
        "dynamic_comments": [
            {
                "id": "comment-1", "dynamic_id": "post-1", "author_type": "user", "author_id": OWNER, "owner_user_id": OWNER,
                "parent_comment_id": None, "content": "旧评论：星星很亮。", "memory_policy": "auto", "memory_status": "written",
                "reply_status": "pending", "status": "published", "created_at": STAMP, "updated_at": STAMP,
            },
        ],
        "memory_maintenance": [],
    }
    files = {
        "media/media-img/content.bin": image,
        "media/media-aud/content.bin": audio,
    }
    return payload, files


def package_v2(path: Path, payload: dict, files: dict[str, bytes], *, as_dir: bool = False, tamper_manifest: bool = False) -> Path:
    data = _json_bytes(payload)
    members = {"data.json": data, **files}
    manifest = {
        "format": "agentluo-data", "version": 2, "scope": payload.get("scope", "all"),
        "warnings": payload.get("warnings", []),
        "files": {name: hashlib.sha256(blob).hexdigest() for name, blob in members.items()},
    }
    if tamper_manifest:
        manifest["files"]["data.json"] = "0" * 64
    if as_dir:
        path.mkdir(parents=True, exist_ok=True)
        (path / "manifest.json").write_bytes(_json_bytes(manifest))
        for name, blob in members.items():
            target = path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(blob)
        return path
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", _json_bytes(manifest))
        for name, blob in members.items():
            archive.writestr(name, blob)
    return path


@pytest.mark.asyncio
@pytest.mark.parametrize("summary", [None, "", "天依的摘要"])
async def test_upstream_summary_never_uses_another_character(paths, backend, tmp_path, summary):
    payload, files = make_v2_payload()
    context = payload["contexts"][0]
    payload["contexts"] = [dict(context, character_id="other", context_summary="别人的摘要")]
    if summary is not None:
        payload["contexts"].append(dict(context, context_summary=summary))
    source = package_v2(tmp_path / "characters.zip", payload, files)
    core = make_core(paths, backend)
    try:
        preview = await core.preview_archive("upstream", str(source))
        assert any("天依的上下文摘要" in w for w in preview["warnings"]) == (not summary)
        await core.commit_archive(preview["preview_id"])
        assert core.chat_db.get_imported_context()["summary"] == (summary or "")
        assert core.chat_db.get_context()["summary"] == (summary or "")
        assert "别人的摘要" not in core.maintenance.render_history()
        assert not backend.requests
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_original_profile_and_summary_survive_maintenance_and_restore(paths, backend, tmp_path, monkeypatch):
    payload, files = make_v2_payload()
    profile = "".join(f"{i:02}" + "文" * 17 + "。" for i in range(10)) + "画像尾标" * 5
    summary = "摘" * 8000 + "摘要尾标" * 25
    payload["profile"]["description"] = profile
    payload["contexts"][0]["context_summary"] = summary
    source = package_v2(tmp_path / "long.zip", payload, files)
    originals = {"profile": profile, "summary": summary}
    core = make_core(paths, backend)
    try:
        preview = await core.preview_archive("upstream", str(source))
        assert any("画像" in w and "220" in w and "200" in w for w in preview["warnings"])
        assert any("摘要" in w and "8100" in w and "8000" in w for w in preview["warnings"])
        await core.commit_archive(preview["preview_id"])
        assert not backend.requests
        db = core.chat_db
        assert db.get_imported_context() == originals
        assert db.get_profile()["description"] == profile[:200]
        assert db.get_context()["summary"] == summary[:8000]
        assert "尾标" not in core.maintenance.render_history()
        replies = iter(["no_update", json.dumps({"add": [{"new": "喜欢小狗", "quote": "喜欢小狗"}],
                                                "correct": []}), json.dumps({"order": list(range(11))}), "新摘要" * 201])
        prompts = []

        async def fake_chat(purpose, messages, **kwargs):
            prompts.append(messages[0]["content"])
            return next(replies)

        monkeypatch.setattr(core.client, "chat", fake_chat)
        for i in range(61):
            db.add_message(id=f"new-{i}", role="user", kind="text", content="我喜欢小狗", model_content="我喜欢小狗",
                           status="displayed", created_at="2026-03-01T16:30:00+00:00")
            if i < 4:
                core.maintenance.note_round_completed()
                assert not (await core.maintenance.run_cycle())["profile_updated"]
                assert len(prompts) == int(i == 3)
            if i == 4:
                assert (await core.maintenance.run_cycle())["profile_updated"]
                assert "喜欢小狗" in db.get_profile()["description"]
                assert len(db.get_profile()["description"]) <= 200
        assert await core.maintenance.compact_if_needed()
        assert len(db.get_context()["summary"]) == 600
        assert len(prompts) == 4 and all("尾标" not in text for text in prompts)
        assert db.get_imported_context() == originals
        backup = await core.backup(str(tmp_path / "roundtrip.zip"))
        preview = await core.preview_archive("lite", backup["path"])
        await core.commit_archive(preview["preview_id"], confirm_replace=True)
        assert core.chat_db.get_imported_context() == originals
    finally:
        await core.shutdown()
    reopened = make_core(paths, backend)
    try:
        assert reopened.chat_db.get_imported_context() == originals
        assert "喜欢小狗" in reopened.chat_db.get_profile()["description"]
    finally:
        await reopened.shutdown()


@pytest.mark.asyncio
async def test_upstream_preview_import_and_no_models_called(paths, backend, tmp_path) -> None:
    core = make_core(paths, backend)
    try:
        # 仅保存过模型配置（无个人交互）仍可导入
        await core.save_one_key("sk-keep-local", "ws-test")
        payload, files = make_v2_payload()
        zip_path = package_v2(tmp_path / "full.zip", payload, files)
        preview = await core.preview_archive("upstream", str(zip_path))
        assert preview["kind"] == "upstream" and preview["scope"] == "all"
        assert preview["counts"]["conversations"] == 5 and preview["counts"]["memories"] == 3
        assert preview["media_missing"] == 1 and preview["warnings"]
        assert backend.requests == []
        # 取消预览不占用导入机会
        core.close_previews()
        preview = await core.preview_archive("upstream", str(zip_path))
        result = await core.commit_archive(preview["preview_id"])
        assert result["committed"] is True and result["kind"] == "upstream"
        assert backend.requests == []
        # 新档案：当前档案名已切换，模型密钥仍在安装级密钥库中
        assert core.paths.active_version() == result["profile_version"]
        assert core.config.endpoint("chat").ready is True
        boot = await core.bootstrap()
        assert boot["profile"]["import_available"] is False

        msgs = core.chat_db.query("SELECT * FROM messages ORDER BY seq")
        assert [m["content"] for m in msgs] == ["旧消息一", "旧回复一", "[图片]", "[语音消息]"]
        assert all(m["read_only"] == 1 and m["status"] == "displayed" for m in msgs)
        # 无时区的旧时间按北京时间解释，统一转为 UTC
        assert msgs[0]["created_at"] == "2026-01-02T03:04:05+00:00"
        img = core.media.view("media-img")
        assert img["available"] is True and Path(img["path"]).is_file()
        assert Path(img["path"]).read_bytes() == files["media/media-img/content.bin"]
        aud = core.media.view("media-aud")
        assert aud["available"] is True and aud["kind"] == "audio"
        missing = core.media.view("media-missing")
        assert missing["available"] is False and missing["status"] == "missing"

        # 旧动态已读、只读、不重新触发回复
        posts = core.chat_db.query("SELECT * FROM dynamic_posts")
        assert len(posts) == 1 and posts[0]["read_only"] == 1 and posts[0]["reply_status"] == "ignored"
        detail_old = await core.moment_detail("post-1")
        assert detail_old["image_refs"] == ["media-img"]
        assert core.moments.unread_count() == 0
        assert core.moments.pending_for_reply(10, 20) == []
        comments = core.chat_db.query("SELECT * FROM dynamic_comments")
        assert len(comments) == 1 and comments[0]["read_only"] == 1

        # 通话记录只读可查概要；不创建任何实时通话入口
        calls = core.chat_db.query("SELECT * FROM call_records")
        assert len(calls) == 1 and calls[0]["id"] == "call-1" and calls[0]["summary"] == "测试通话概要"
        assert calls[0]["duration_ms"] == 1500 and calls[0]["read_only"] == 1 and calls[0]["result"] == "connected"

        # 记忆正本恢复；不调用向量化
        items = {m["content"]: m for m in core.memory.list_items()}
        assert len(items) == 3
        chat_mem = next(m for m in items.values() if "薄荷味" in m["content"])
        assert chat_mem["kind"] == "chat" and chat_mem["read_only"] == 1
        post_mem = next(m for m in items.values() if "今天看了星星" in m["content"])
        assert post_mem["kind"] == "dynamic_post"
        comment_mem = next(m for m in items.values() if "星星很亮" in m["content"])
        assert comment_mem["kind"] == "dynamic_comment"
        assert backend.requests == []

        # 旧帖本身不追评，但用户新发的评论属于新内容，应被正常处理并写入记忆
        await core.comment("post-1", "旧帖下面新留的评论")
        assert {t["kind"] for t in core.moments.pending_for_reply()} == {"comment"}
        backend.function_responses.append(json.dumps({"should_reply": True, "reply": "新评论我也看到啦～"}, ensure_ascii=False))
        counts = await core.dynamic.run_once()
        assert counts["replied"] == 1
        old_posts = core.chat_db.query("SELECT * FROM dynamic_posts WHERE id='post-1'")
        assert old_posts[0]["read_only"] == 1
        new_comments = core.chat_db.query("SELECT * FROM dynamic_comments WHERE author_type='user' AND read_only=0")
        new_comments = [c for c in new_comments if c["content"] == "旧帖下面新留的评论"]
        assert len(new_comments) == 1 and new_comments[0]["reply_status"] == "replied"
        agent = core.chat_db.query("SELECT * FROM dynamic_comments WHERE author_type='agent' AND parent_comment_id=?", (new_comments[0]["id"],))
        assert len(agent) == 1 and "新评论我也看到啦" in agent[0]["content"]
        assert any(m["content"] == "旧帖下面新留的评论" for m in core.memory.list_items())
        import_requests_after = len(backend.requests)
        assert import_requests_after == 1  # 只有这一轮动态回复请求，导入本身没有调用模型

        # 偏好映射：称呼/表达风格；关系缺失留空；摘要与画像保留
        prefs = core.config.preferences()
        assert prefs["address"] == "阿漂" and prefs["expression"] == "活泼" and prefs["relationship"] == ""
        assert "聊过音乐" in core.chat_db.get_context()["summary"]
        assert "旧画像" in core.chat_db.get_profile()["description"]
        assert (await core.memory_status())["state"] == "disabled"
        # 只读旧消息保留在历史视图/记忆正本，但不会作为正式近期上下文再次发给模型
        history_text = core.maintenance.render_history()
        assert "旧消息一" not in history_text and "旧回复一" not in history_text

        # 成功后禁止再次导入（预览与确认均拒绝）
        with pytest.raises(ArchiveError):
            await core.preview_archive("upstream", str(zip_path))
        # 已关闭的旧预览编号也不能绕过
        with pytest.raises(ArchiveError):
            await core.commit_archive(preview["preview_id"])
    finally:
        await core.shutdown()


@pytest.mark.parametrize("as_dir", [False, True])
def test_large_upstream_data_limit_only_applies_to_root_json(tmp_path, monkeypatch, as_dir):
    from agentluo_lite.infrastructure.storage import archive_support

    payload, files = make_v2_payload()
    size = len(_json_bytes(payload))
    monkeypatch.setattr(archive_support, "MAX_ENTRY_BYTES", 1024)
    monkeypatch.setattr(archive_support, "MAX_DATA_JSON_BYTES", size)
    path = package_v2(tmp_path / "large.zip", payload, files, as_dir=as_dir)
    assert inspect_upstream_v2(path)["counts"]["dynamic_posts"] == 1
    extra = {**files, "media/data.json": b"x" * 1025}
    with pytest.raises(ArchiveError, match="64 MiB"):
        inspect_upstream_v2(package_v2(tmp_path / "extra.zip", payload, extra, as_dir=as_dir))
    monkeypatch.setattr(archive_support, "MAX_DATA_JSON_BYTES", size - 1)
    with pytest.raises(ArchiveError, match="256 MiB"):
        inspect_upstream_v2(path)


def test_upstream_validation_rejects_bad_archives(tmp_path) -> None:
    payload, files = make_v2_payload()
    good_zip = package_v2(tmp_path / "good.zip", payload, files)
    loaded = inspect_upstream_v2(good_zip)
    assert loaded["counts"]["dynamic_posts"] == 1
    # 同结构目录包也接受
    as_dir = package_v2(tmp_path / "good_dir", payload, files, as_dir=True)
    assert inspect_upstream_v2(as_dir)["counts"] == loaded["counts"]

    # 范围不是 all
    bad_scope = json.loads(json.dumps(payload))
    bad_scope["scope"] = "chat"
    with pytest.raises(ArchiveError):
        inspect_upstream_v2(package_v2(tmp_path / "scope.zip", bad_scope, files))
    # 清单与内容不一致
    with pytest.raises(ArchiveError):
        inspect_upstream_v2(package_v2(tmp_path / "manifest.zip", payload, files, tamper_manifest=True))
    # 媒体被篡改
    bad_files = dict(files)
    bad_files["media/media-img/content.bin"] = b"tampered"
    with pytest.raises(ArchiveError):
        inspect_upstream_v2(package_v2(tmp_path / "media.zip", payload, bad_files))
    # 未声明的额外文件
    extra = dict(files)
    extra["media/media-x/content.bin"] = b"extra"
    with pytest.raises(ArchiveError):
        inspect_upstream_v2(package_v2(tmp_path / "extra.zip", payload, extra))
    # 评论父链指向不存在记录
    bad_parent = json.loads(json.dumps(payload))
    bad_parent["dynamic_comments"][0]["parent_comment_id"] = "missing"
    with pytest.raises(ArchiveError):
        inspect_upstream_v2(package_v2(tmp_path / "parent.zip", bad_parent, files))
    # 评论父链成环
    cyclic = json.loads(json.dumps(payload))
    cyclic["dynamic_comments"].append({**cyclic["dynamic_comments"][0], "id": "comment-2", "parent_comment_id": "comment-3"})
    cyclic["dynamic_comments"].append({**cyclic["dynamic_comments"][0], "id": "comment-3", "parent_comment_id": "comment-2"})
    with pytest.raises(ArchiveError):
        inspect_upstream_v2(package_v2(tmp_path / "cycle.zip", cyclic, files))
    # 记忆引用不存在的对象
    bad_mem = json.loads(json.dumps(payload))
    bad_mem["memories"][0]["object_id"] = "missing"
    with pytest.raises(ArchiveError):
        inspect_upstream_v2(package_v2(tmp_path / "mem.zip", bad_mem, files))
    # 旧会话引用不存在的媒体
    bad_media_ref = json.loads(json.dumps(payload))
    bad_media_ref["conversations"][0]["meta_data"] = json.dumps({"media_id": "nope"})
    with pytest.raises(ArchiveError):
        inspect_upstream_v2(package_v2(tmp_path / "ref.zip", bad_media_ref, files))
    # ZIP 滑路径条目
    slip = tmp_path / "slip.zip"
    with zipfile.ZipFile(slip, "w") as archive:
        archive.writestr("manifest.json", "{}")
        archive.writestr("../evil.txt", "x")
    with pytest.raises(ArchiveError):
        inspect_upstream_v2(slip)


@pytest.mark.asyncio
async def test_upstream_rejects_second_import_after_personal_data(paths, backend, tmp_path) -> None:
    core = make_core(paths, backend)
    try:
        await core.start()
        await core.send_text("先聊一句")
        payload, files = make_v2_payload()
        zip_path = package_v2(tmp_path / "full.zip", payload, files)
        with pytest.raises(ArchiveError):
            await core.preview_archive("upstream", str(zip_path))
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_lite_backup_restore_roundtrip_and_bad_archive(paths, backend, tmp_path, monkeypatch) -> None:
    import agentluo_lite.interaction.chat.timing as chat_module

    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.05)
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.set_tts_consent(True)
        await core.start()
        # 产生一条带 TTS 缓存的正式回复
        playback = AutoPlayback(core, status="completed")
        backend.chat_responses.append("[温柔]备份前的回复已经足够长了。")
        await core.send_text("备份前的消息")
        await wait_until(lambda: core.chat._current is None and len(core.chat_db.query("SELECT * FROM messages WHERE role='assistant'")) == 1)
        assert len(playback.plays) == 1
        tts_cache = core.cached_tts_path(playback.plays[0]["message_id"])
        assert tts_cache and Path(tts_cache).is_file()
        # 偏好、头像、动态、记忆索引一并存在
        await core.save_preferences({"relationship": "家人", "address": "阿漂", "expression": "俏皮活泼", "personality": "爱唱歌", "background": "湖畔长大"})
        from PIL import Image

        avatar = tmp_path / "avatar.png"
        Image.new("RGB", (16, 16), (240, 170, 200)).save(avatar, format="PNG")
        await core.set_avatar(str(avatar))
        post = await core.publish_post("动态也要备份")
        await core.comment(post["id"], "评论也要备份")
        await core.memory.write_item(kind="chat", source_type="manual", source_id="keep-1", content="备份中的记忆：薄荷汽水。", speaker="user")
        await core.set_recall_enabled(True)
        await wait_until(lambda: True)
        # 构建索引（派生数据，不应进入备份）
        started = await core.start_build_index()
        assert started["started"] is True
        await wait_until(lambda: core._index_task is not None and core._index_task.done(), timeout=30)
        assert (await core.memory_status())["state"] == "ready"
        backup_path = tmp_path / "backup.zip"
        result = await core.backup(str(backup_path))
        assert Path(result["path"]).is_file()
        with zipfile.ZipFile(backup_path) as archive:
            names = set(archive.namelist())
            raw = b"".join(archive.read(n) for n in names)
        assert {"manifest.json", "chat.sqlite", "memory.sqlite", "settings.json"} <= names
        assert any(n.startswith("media/") for n in names)
        assert not any(n.startswith(("secrets", "cache", "indexes", "logs", "resources")) for n in names)
        assert b"sk-test-key" not in raw and b"secrets.json" not in raw
        manifest = inspect_lite_backup(backup_path)["manifest"]
        assert manifest["format"] == "agentluo-lite-backup" and manifest["version"] == 1
        assert "secrets" not in json.dumps(manifest) and "sk-test-key" not in json.dumps(manifest)

        # 修改当前档案，随后恢复到备份时点
        version_before = core.profile.version
        await core.save_preferences({"relationship": "自由", "address": "新称呼"})
        await core.publish_post("备份之后的新动态")
        await core.memory.write_item(kind="chat", source_type="manual", source_id="late-1", content="备份后写入的记忆。", speaker="user")
        await core.set_avatar(str(avatar))
        # 损坏的备份：预览即拒绝，当前档案不变
        bad = tmp_path / "bad.zip"
        with zipfile.ZipFile(backup_path) as src, zipfile.ZipFile(bad, "w") as dst:
            for item in src.infolist():
                blob = src.read(item.filename)
                if item.filename == "settings.json":
                    blob += b" "
                dst.writestr(item, blob)
        with pytest.raises(ArchiveError):
            await core.preview_archive("lite", str(bad))
        assert core.paths.active_version() == version_before
        with pytest.raises(ArchiveError):
            await core.preview_archive("upstream", str(package_v2(tmp_path / "v2.zip", *make_v2_payload())))

        preview = await core.preview_archive("lite", str(backup_path))
        assert preview["kind"] == "lite" and preview["counts"]["files"] >= 4
        tts_calls = len([r for r in backend.requests if "SpeechSynthesizer" in r["url"]])
        embed_calls_before = len([r for r in backend.requests if r["url"].endswith("/embeddings")])
        # 必须明确确认整档替换
        with pytest.raises(ArchiveError):
            await core.commit_archive(preview["preview_id"])
        restored = await core.commit_archive(preview["preview_id"], confirm_replace=True)
        assert restored["committed"] is True and restored["kind"] == "lite"
        assert restored["profile_version"] != version_before
        assert core.paths.active_version() == restored["profile_version"]

        # 偏好、消息、动态、头像、记忆恢复到备份时点；备份后数据消失
        prefs = core.config.preferences()
        assert prefs["relationship"] == "家人" and prefs["address"] == "阿漂"
        msgs = core.chat_db.query("SELECT * FROM messages ORDER BY seq")
        assert [m["content"] for m in msgs if m["role"] == "user"] == ["备份前的消息"]
        assert len([m for m in msgs if m["role"] == "assistant"]) == 1
        posts = core.chat_db.query("SELECT * FROM dynamic_posts ORDER BY created_at")
        assert [p["content"] for p in posts] == ["动态也要备份"]
        assert len(core.chat_db.query("SELECT * FROM dynamic_comments")) == 1
        assert core.avatar_info()["configured"] is True
        memories = [m["content"] for m in core.memory.list_items()]
        assert "备份中的记忆：薄荷汽水。" in memories
        assert not any("备份后写入" in m for m in memories)
        assert "备份前的消息" in memories
        # 恢复不触发任何模型调用
        assert len([r for r in backend.requests if "SpeechSynthesizer" in r["url"]]) == tts_calls
        # 即使同机恢复，也要重新配置和授权。仍需另行确认重建。
        assert (await core.memory_status())["state"] == "disabled"
        assert not core.config.endpoint("chat").ready
        await configure_one_key(core)
        await core.set_recall_enabled(True)
        status = await core.memory_status()
        assert status["state"] == "unbuilt" and "确认" in status["reason"]
        assert len([r for r in backend.requests if r["url"].endswith("/embeddings")]) == embed_calls_before
        # 恢复后不能凭旧档案再次导入原项目
        assert core.chat_db.import_available() is False
        # 朗读缓存排除在备份外：恢复出的档案初始无旧缓存
        assert core.cached_tts_path(playback.plays[0]["message_id"]) == ""
        # 手动重建后回忆可用
        built = await core.start_build_index()
        assert built["started"] is True
        await wait_until(lambda: core._index_task is not None and core._index_task.done(), timeout=30)
        assert (await core.memory_status())["state"] == "ready"
        found = await core.memory.recall("薄荷汽水")
        assert found.available and found.items
        # 清理缓存不损坏原件
        await core.clear_cache()
        assert core.avatar_info()["configured"] is True and Path(core.avatar_info()["path"]).is_file()
        assert core.cached_tts_path(playback.plays[0]["message_id"]) == ""
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_v050_preferences_survive_import_and_reject_silent_truncation(paths, backend, tmp_path):
    core = make_core(paths, backend)
    try:
        data, files = make_v2_payload()
        prefs = data["profile"]["preferences"]
        prefs.update({"#sym:personality_text": "耐心，细致", "custom_context": "甲" * 401})
        bad = package_v2(tmp_path / "long.zip", data, files)
        with pytest.raises(ArchiveError, match="400"):
            await core.preview_archive("upstream", str(bad))
        prefs["custom_context"] = "一起学琴\n一起旅行"
        good = package_v2(tmp_path / "ok.zip", data, files)
        preview = await core.preview_archive("upstream", str(good))
        await core.commit_archive(preview["preview_id"])
        saved = (await core.bootstrap())["preferences"]
        assert saved["personality"] == "耐心，细致"
        assert saved["background"] == prefs["custom_context"]
        with pytest.raises(ValueError, match="400"):
            await core.save_preferences({"relationship": "搭档", "background": "甲" * 401})
        assert (await core.bootstrap())["preferences"] == saved
    finally:
        await core.shutdown()
