from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path

import pytest
from PIL import Image

import agentluo_lite.interaction.chat.timing as chat_module
from tests.agentluochat.conftest import AutoPlayback, configure_one_key, make_core, wait_until


def _png(path: Path, color=(120, 180, 240)) -> Path:
    Image.new("RGB", (32, 24), color).save(path, format="PNG")
    return path


async def _wait_idle(core, timeout: float = 8.0) -> None:
    await wait_until(lambda: core.chat._current is None and not core.chat._pending and not core.chat._image_tasks, timeout=timeout)


@pytest.mark.asyncio
async def test_failed_image_alone_does_not_grant_proactive_turn(paths, backend, tmp_path, monkeypatch):
    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.02)
    monkeypatch.setattr(chat_module, "PROACTIVE_IDLE", 0.03)
    monkeypatch.setattr(chat_module, "PROACTIVE_HALF_LIFE", 0.03)
    monkeypatch.setattr(chat_module, "PROACTIVE_THRESHOLD", 0.5)
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.set_proactive(True)
        await core.start()
        backend.function_responses.append(RuntimeError("vision down"))
        await core.send_image(str(_png(tmp_path / "failed.png")))
        await _wait_idle(core)
        await asyncio.sleep(0.35)
        assert len(backend.requests) == 1
        assert not backend.requests[0]["body"].get("stream")
        assert not core.chat_db.query("SELECT id FROM messages WHERE role='assistant'")
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_image_message_describe_original_preserved_and_failed_image_excluded(paths, backend, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.08)
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.start()
        original = _png(tmp_path / "photo.png")
        original_bytes = original.read_bytes()
        # 表示成功
        backend.function_responses.append("一张蓝色的方形图片。")
        backend.chat_responses.append("[欣喜]我看到一张蓝色的小图片啦～")
        sent = await core.send_image(str(original))
        await _wait_idle(core)
        rows = core.chat_db.query("SELECT * FROM messages ORDER BY seq")
        user, assistant = rows[0], rows[1]
        assert user["kind"] == "image" and assistant["role"] == "assistant" and "蓝色" in assistant["content"]
        meta = json.loads(user["meta_json"])
        assert meta["image_status"] == "described" and meta["image_description"] == "一张蓝色的方形图片。"
        assert "一张图片" in user["model_content"] and "蓝色" in user["model_content"]
        original_record = core.media.view(sent["media_id"])
        assert Path(original_record["path"]).read_bytes() == original_bytes
        # 图片理解请求使用压缩副本 data URL，聊天请求携带图片描述但不重复上传原图
        reqs = [r for r in backend.requests if r["url"].endswith("/chat/completions")]
        image_req = reqs[0]
        assert image_req["body"]["model"] == "qwen3-vl-plus"
        content = image_req["body"]["messages"][0]["content"]
        assert any(part.get("type") == "image_url" and str(part.get("image_url", {}).get("url", "")).startswith("data:image/") for part in content)
        chat_req = reqs[1]
        assert chat_req["body"]["stream"] is True
        prompt = json.dumps(chat_req["body"]["messages"], ensure_ascii=False)
        assert "一张蓝色的方形图片" in prompt
        persona = json.loads((paths.resources / "persona" / "persona.json").read_text(encoding="utf-8"))
        system = chat_req["body"]["messages"][0]["content"]
        assert "".join(persona["character_persona"]) in system
        assert "".join(persona["speaking_style"]) in system

        # 失败图片：只有失败图片时不生成回复、不写助手消息、不调用聊天模型
        backend.function_responses.append(RuntimeError("vision down"))
        await core.send_image(str(original))
        await _wait_idle(core)
        rows = core.chat_db.query("SELECT * FROM messages ORDER BY seq")
        image_rows = [r for r in rows if r["kind"] == "image"]
        assert len(image_rows) == 2
        last = image_rows[-1]
        meta = json.loads(last["meta_json"])
        assert meta["image_status"] == "failed" and meta.get("no_reply") is True
        assert len([r for r in rows if r["role"] == "assistant"]) == 1
        stream_reqs = [r for r in backend.requests if r["url"].endswith("/chat/completions") and r["body"].get("stream")]
        assert len(stream_reqs) == 1

        # 失败图片与文字同批：排除失败图片描述，仍正常回答文字
        backend.function_responses.append(RuntimeError("vision down again"))
        backend.chat_responses.append("[温柔]图片没看清，不过你的文字我看到啦～")
        await core.send_image(str(original))
        await core.send_text("图片看不清也没关系")
        await _wait_idle(core)
        stream_reqs = [r for r in backend.requests if r["url"].endswith("/chat/completions") and r["body"].get("stream")]
        assert len(stream_reqs) == 2
        prompt = json.dumps(stream_reqs[-1]["body"]["messages"], ensure_ascii=False)
        assert "图片看不清也没关系" in prompt and "vision down" not in prompt
        rows = core.chat_db.query("SELECT * FROM messages ORDER BY seq")
        assistant_rows = [r for r in rows if r["role"] == "assistant"]
        assert len(assistant_rows) == 2 and "文字我看到啦" in assistant_rows[-1]["content"]
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_typing_window_delays_and_cancels_pre_delivery(paths, backend, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.05)
    monkeypatch.setattr(chat_module, "WAIT_AFTER_TYPING", 0.5)
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        backend.chat_responses.append("[欣喜]等你想好再回复也没关系呀～")
        await core.start()
        await core.send_text("第一句")
        await core.input_state("typing")
        await asyncio.sleep(0.15)
        assert len(core.chat_db.query("SELECT * FROM messages WHERE role='assistant'")) == 0
        # 新输入会清除打字等待并重新计算 1 秒/本次缩短后的等待
        await core.send_text("第二句")
        await _wait_idle(core)
        rows = core.chat_db.query("SELECT * FROM messages WHERE role='assistant'")
        assert len(rows) == 1
        assert rows[0]["content"].startswith("等你想好")
        stream_reqs = [r for r in backend.requests if r["url"].endswith("/chat/completions") and r["body"].get("stream")]
        assert len(stream_reqs) == 1
        prompt = json.dumps(stream_reqs[0]["body"]["messages"], ensure_ascii=False)
        assert "第一句" in prompt and "第二句" in prompt
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_stop_playback_and_tray_keep_text_but_silence_remaining_audio(paths, backend, monkeypatch) -> None:
    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.05)
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.set_tts_consent(True)
        playback = AutoPlayback(core, status=lambda event: None)  # 全部手动控制播放结束
        await core.start()
        backend.chat_responses.append(["[欣喜]第一段话已经足够长了，", "第二段也要好好说出来。", "第三段收个尾～"])
        await core.send_text("请讲三段话")
        await wait_until(lambda: len(playback.plays) == 1)
        # 停止：声音停止、余下文字继续交付且不再合成或播放
        await core.stop_playback()
        await wait_until(lambda: core.chat._current is None and len(core.chat_db.query("SELECT * FROM messages WHERE role='assistant'")) == 3)
        round_row = core.chat_db.query_one("SELECT * FROM rounds ORDER BY created_at DESC LIMIT 1")
        assert round_row["status"] == "completed" and round_row["memory_state"] == "written"
        assert len(playback.plays) == 1
        tts_count = len([r for r in backend.requests if "SpeechSynthesizer" in r["url"]])
        assert tts_count == 1
        played = [e for e in playback.events if e["type"] == "play"]
        stopped = [e for e in playback.events if e["type"] == "play_stop"]
        assert len(played) == 1 and len(stopped) == 1

        # 驻留托盘：第一段播放中入托盘 → 停音，余下文字继续显示；回前台不补播
        playback2 = AutoPlayback(core, status=lambda event: None)
        backend.chat_responses.append(["[温柔]驻留前第一段话已经足够长了，", "驻留后这一段只显示文字。"])
        await core.send_text("再来两段")
        await wait_until(lambda: len(playback2.plays) == 1)
        await core.set_window_state("tray")
        await wait_until(lambda: core.chat._current is None and len(core.chat_db.query("SELECT * FROM messages WHERE role='assistant'")) == 5)
        assert len(playback2.plays) == 1
        assert any(e["type"] == "tray_notify" for e in playback2.events)
        # 托盘触摸只做视觉反馈，不出声；回到前台空闲触摸触发预制音频播放事件
        touch_tray = await core.touch("头")
        assert touch_tray["sound"] is False
        assert any(e["type"] == "avatar.expression" for e in playback2.events)
        assert not any(e["type"] == "play" and e.get("kind") == "touch" for e in playback2.events)
        await core.set_window_state("foreground")
        await asyncio.sleep(0.15)
        assert len(playback2.plays) == 1
        touch_ok = await core.touch("手")
        assert touch_ok["sound"] is True
        await wait_until(lambda: any(e["type"] == "play" and e.get("kind") == "touch" for e in playback2.events))
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_same_touch_uses_full_voice_catalog_with_matching_expression_without_key(paths, backend, monkeypatch):
    core = make_core(paths, backend)
    try:
        await core.start()
        playback = AutoPlayback(core, status=lambda _: None)
        manifest = json.loads((paths.resources / "prepared_speech/manifest.json").read_text(encoding="utf-8"))
        expected = {item["audio_path"]: item["expression"] for item in manifest}
        # 固定抽样顺序，确保即使连续点击同一个部位也能听到清单中的每条语音。
        choices = iter(range(len(expected)))
        monkeypatch.setattr("agentluo_lite.interaction.touch.choice", lambda pool: pool[next(choices)])
        for _ in expected:
            assert (await core.touch("头"))["sound"]
        await wait_until(lambda: len(playback.plays) == len(expected))
        assert {Path(event["audio_path"]).name: event["expression"] for event in playback.plays} == expected
        faces = [e["expression_id"] for e in playback.events if e["type"] == "avatar.expression"]
        assert faces == [event["expression"] for event in playback.plays]
        assert not backend.requests
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_proactive_single_opportunity_half_life_and_switch(paths, backend, monkeypatch) -> None:
    now = datetime.fromisoformat("2027-01-01T23:59:00+08:00")
    monkeypatch.setattr("agentluo_lite.character.cognition.generation.beijing_now", lambda: now)
    monkeypatch.setattr(chat_module, "WAIT_AFTER_INPUT", 0.03)
    monkeypatch.setattr(chat_module, "PROACTIVE_IDLE", 0.05)
    monkeypatch.setattr(chat_module, "PROACTIVE_HALF_LIFE", 0.05)
    monkeypatch.setattr(chat_module, "PROACTIVE_THRESHOLD", 0.5)
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        backend.chat_responses.append("[欣喜]普通回复已经足够长了。")
        backend.chat_responses.append("[温柔]在忙吗？记得休息一下呀～")
        await core.start()
        await core.send_text("你好")
        await wait_until(lambda: len(core.chat_db.query("SELECT * FROM messages WHERE role='assistant'")) == 2, timeout=6)
        proactive_events = [r for r in backend.requests if r["url"].endswith("/chat/completions") and r["body"].get("stream")]
        assert len(proactive_events) == 2
        assert "元旦" not in json.dumps(proactive_events[0]["body"]["messages"], ensure_ascii=False)
        prompt = json.dumps(proactive_events[1]["body"]["messages"], ensure_ascii=False)
        assert "主动" in prompt or "沉默" in prompt
        assert "2027-01-01 23:59" in prompt and "元旦" in prompt
        # 一次主动发言后机会已用完：即使再等待多个半衰期也不会二次主动
        await asyncio.sleep(0.45)
        assert len(core.chat_db.query("SELECT * FROM messages WHERE role='assistant'")) == 2
        assert len([r for r in backend.requests if r["url"].endswith("/chat/completions") and r["body"].get("stream")]) == 2

        # 新输入恢复一次机会；关闭开关会取消机会，重开不会重建，直到再有新输入
        backend.chat_responses.append("[欣喜]第二轮普通回复已经足够长了。")
        await core.send_text("再聊一句")
        await wait_until(lambda: core.chat._current is None and len(core.chat_db.query("SELECT * FROM messages WHERE role='assistant'")) == 3)
        await core.set_proactive(False)
        await asyncio.sleep(0.25)
        assert len(core.chat_db.query("SELECT * FROM messages WHERE role='assistant'")) == 3
        await core.set_proactive(True)
        await asyncio.sleep(0.25)
        assert len(core.chat_db.query("SELECT * FROM messages WHERE role='assistant'")) == 3
        assert core.chat._proactive_opportunity is False
        # 新输入再次恢复一次机会
        now = datetime.fromisoformat("2027-01-02T00:00:00+08:00")
        backend.chat_responses.append("[欣喜]第三轮普通回复已经足够长了。")
        backend.chat_responses.append("[喜欢]今天也要开开心心的呀～")
        await core.send_text("最后一句")
        await wait_until(lambda: len(core.chat_db.query("SELECT * FROM messages WHERE role='assistant'")) == 5, timeout=6)
        chats = [r for r in backend.requests if r["body"].get("stream")]
        assert len(chats) == len(backend.requests) == 5
        after_midnight = json.dumps(chats[-1]["body"]["messages"], ensure_ascii=False)
        assert "2027-01-02 00:00" in after_midnight and "元旦" not in after_midnight
    finally:
        await core.shutdown()
