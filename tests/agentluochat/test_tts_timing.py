"""朗读诊断只暴露耗时和关联号，不能改变请求次数或播放终态。"""

import asyncio
import logging
from base64 import b64encode

import httpx
import pytest

import agentluo_lite.interaction.chat.timing as timing
from agentluo_lite.infrastructure.models.client import ModelError
from tests.agentluochat.conftest import AutoPlayback, configure_one_key, make_core, wait_until


def records(caplog):
    return [
        dict(field.split("=", 1) for field in record.message.split()[1:])
        for record in caplog.records if record.message.startswith("tts.timing ")
    ]


@pytest.mark.asyncio
async def test_tts_latency_is_per_segment_and_private(paths, backend, monkeypatch, caplog):
    monkeypatch.setattr(timing, "WAIT_AFTER_INPUT", 0.01)
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.set_tts_consent(True)
        caplog.set_level(logging.INFO, logger="agentluo_lite.infrastructure.tts_timing")
        playback = AutoPlayback(core)
        backend.tts_url += "?signature=private-signature"
        backend.chat_responses.append(["[欣喜]第一段话已经足够长了，", "第二段也要好好说出来。", "第三段收个尾～"])
        await core.start()
        await core.send_text("请勿记录输入")
        await wait_until(lambda: any(e["type"] == "round_finished" for e in playback.events))
        rows = records(caplog)
        assert len(playback.plays) == len(backend.get_requests) == 3
        ids = [event["tts_timing"]["id"] for event in playback.plays]
        assert len(set(ids)) == 3
        for index, trace_id in enumerate(ids, 1):
            stages = [r for r in rows if r["id"] == trace_id]
            assert {r["segment"] for r in stages} == {str(index)}
            assert [r["stage"] for r in stages] == [
                "reference", "encode", "request", "download", "cache_write", "dispatch", "playback",
            ]
            assert stages[-1]["status"] == "completed"
            elapsed = [float(r["elapsed_ms"]) for r in stages]
            assert elapsed == sorted(elapsed)
            assert all(float(r["duration_ms"]) >= 0 for r in stages)
        for secret in ("请勿记录输入", "第一段话", "private-signature", "base64", core.config.endpoint("tts").api_key):
            assert secret not in str(rows)
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_tts_download_failure_keeps_timing_and_does_not_retry(paths, backend, caplog):
    core = make_core(paths, backend)
    try:
        await configure_one_key(core)
        await core.set_tts_consent(True)
        caplog.set_level(logging.INFO, logger="agentluo_lite.infrastructure.tts_timing")
        backend.tts_url = "https://93.184.216.34/not-found"
        with pytest.raises(ModelError, match="404"):
            await core.client.synthesize_tts("你好", b"reference", "audio/wav")
        assert backend.get_requests == [backend.tts_url]
        assert records(caplog)[-1]["stage"] == "download"
        assert records(caplog)[-1]["status"] == "failed"
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_tts_transport_wait_inline_audio_and_cancellation(paths, backend, caplog):
    pending = asyncio.Event()

    async def handle(request):
        trace = request.extensions["trace"]
        await trace("http11.send_request_body.started", {})
        await trace("http11.send_request_body.complete", {})
        if pending.is_set():
            raise asyncio.CancelledError
        await trace("http11.receive_response_headers.complete", {})
        return httpx.Response(200, json={"output": {"audio": {"data": b64encode(backend.tts_audio).decode()}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        core = make_core(paths, backend, http_client=client)
        try:
            await configure_one_key(core)
            await core.set_tts_consent(True)
            caplog.set_level(logging.INFO, logger="agentluo_lite.infrastructure.tts_timing")
            assert await core.client.synthesize_tts("测试", b"reference", "audio/wav") == backend.tts_audio
            request = next(r for r in records(caplog) if r["stage"] == "request")
            assert float(request["send_body_ms"]) >= 0
            assert float(request["wait_headers_ms"]) >= 0
            assert records(caplog)[-1]["stage"] == "inline_decode"
            pending.set()
            with pytest.raises(asyncio.CancelledError):
                await core.client.synthesize_tts("测试", b"reference", "audio/wav")
            assert records(caplog)[-1]["status"] == "cancelled"
            assert "wait_headers_ms" not in records(caplog)[-1]
        finally:
            await core.shutdown()
