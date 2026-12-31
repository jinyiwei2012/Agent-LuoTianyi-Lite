"""手机进程入口。只有专用事件循环能访问 Core。"""
import asyncio
import hashlib
import inspect
import os
import json
import logging
import threading
import uuid
from collections import OrderedDict
from pathlib import Path

from mobile_audio import MobileAudio

from agentluo_lite.infrastructure.platform.paths import InstallPaths
from agentluo_lite.infrastructure.platform.secrets import SecretStore
from agentluo_lite.infrastructure.redaction import redact
from agentluo_lite.infrastructure.storage.vector_index import SQLiteVectorIndex
from agentluo_lite.runtime.commands import COMMANDS
from agentluo_lite.runtime.core import Core

log = logging.getLogger(__name__)
CONFIGURE = {"save_one_key", "save_manual_model"}
PRIVATE = {"set_volume", "set_window_state", "playback_ended", "media_view", "bootstrap"}
FILE_COMMANDS = {"preview_archive", "send_image", "set_avatar", "backup"}
EVENTS = {"present_segment", "message.accepted", "message.updated", "round_finished", "chat.state",
          "chat.error", "tts.error", "playback.error", "settings.updated", "models.updated",
          "memory.index_updated", "memory.index_progress", "memory.index_error", "avatar.updated", "avatar.expression",
          "preferences.updated", "dynamics.checked", "moments.updated", "moments.unread", "cache.cleared"}


class Protector:
    def __init__(self, device):
        self.device = device

    def seal(self, purpose, url, data):
        return bytes(self.device.encrypt(purpose + "|" + url, data))

    def open(self, purpose, url, data):
        return bytes(self.device.decrypt(purpose + "|" + url, data))


class Session:
    def __init__(self, root, resources, device, **options):
        self.device = device
        self.runtime_id = uuid.uuid4().hex
        self.seq = 0
        self.cache_revision = 0
        self.requests = OrderedDict()
        self.pending = {}
        self.previews = {}
        self.retired = set()
        paths = InstallPaths(Path(root), resources=resources)
        self.just_migrated = False
        self.marker = paths.data / "onboarded"
        protector = Protector(device)
        self.core = Core(
            paths, secret_store=SecretStore(paths.secrets_dir, protector=protector),
            restored_secret_factory=lambda version: SecretStore(paths.secrets_dir / version, protector=protector),
            index_factory=SQLiteVectorIndex, admission=self.admission, **options,
        )
        self.audio = MobileAudio(self.core, device, self.publish)
        self.core.events.subscribe(self.event)
        self.start_lock = asyncio.Lock()

    def admission(self):
        generation = self.device.generation()
        return generation if generation >= 0 and self.created else None

    @property
    def created(self):
        return self.marker.is_file() or not self.core.chat_db.import_available()

    def envelope(self):
        return dict(v=1, runtime_id=self.runtime_id, profile_version=self.core.profile.version)

    def project(self, value):
        if isinstance(value, list):
            return [self.project(item) for item in value]
        if not isinstance(value, dict):
            return value
        omit = {"paths", "path", "url", "rel_path", "replay_path", "audio_path", "api_key", "token", "target_path"}
        data = {k: self.project(v) for k, v in value.items() if k not in omit}
        if value.get("path") and value.get("available", value.get("configured")) and (
                value.get("configured") or str(value.get("mime_type", "")).startswith("image/")):
            data["uri"] = str(self.device.imageUri(value["path"]))
        if "replay_path" in value:
            media = value.get("media") or {}
            data["replay"] = bool(value["replay_path"] or (
                media.get("available") and str(media.get("mime_type", "")).startswith("audio/")))
        return data

    def publish(self, name, payload):
        self.seq += 1
        self.device.publish(json.dumps(dict(**self.envelope(), seq=self.seq, type=name, payload=payload)))

    async def event(self, event):
        name = event["type"]
        if event.get("profile_version", self.core.profile.version) != self.core.profile.version:
            return
        if name == "cache.cleared":
            self.cache_revision += 1
        if name in {"play", "play_pcm", "play_stop"}:
            await self.audio.consume(event)
        elif name in EVENTS:
            self.publish(name, self.project(event))

    async def attach(self):
        async with self.start_lock:
            if self.admission() is not None:
                await self.core.start(check_diary=not self.just_migrated)
        snapshot = self.project(await self.core.bootstrap())
        snapshot["audio"] = self.audio.state()
        return dict(**self.envelope(), seq=self.seq, created=self.created,
                    cache_revision=self.cache_revision, snapshot=snapshot)

    async def visibility(self, enabled):
        await self.core.set_window_state("foreground" if enabled else "tray")
        if enabled:
            await self.attach()

    async def request(self, channel, req):
        op = req["op_id"]
        if not isinstance(op, str) or not op:
            raise ValueError("操作编号无效")
        def reply(**fields):
            return dict(**self.envelope(), op_id=op, **fields)
        if any(req.get(k) != v for k, v in self.envelope().items()):
            return reply(ok=False, error=dict(code="STALE_PROFILE", message="档案已更新，请刷新"))
        key = (self.core.profile.version, op)
        digest = hashlib.sha256((channel + json.dumps(req, sort_keys=True)).encode()).digest()
        item = self.pending.get(key) or self.requests.get(key)
        if item:
            if item[0] != digest:
                return reply(ok=False, error=dict(code="CONFLICT", message="操作参数冲突"))
            return await asyncio.shield(item[1])
        if key in self.retired:
            return reply(ok=False, error=dict(code="EXPIRED", message="操作已结束，请刷新"))
        expected = self.core.profile.version
        result = asyncio.get_running_loop().create_future()
        self.pending[key] = digest, result
        try:
            try:
                value = await self.execute(channel, req["command"], req["args"])
                if expected != self.core.profile.version and req["command"] != "commit_archive":
                    response = reply(ok=False, error=dict(code="STALE_PROFILE", message="档案已更新，请刷新"))
                else:
                    response = reply(ok=True, result=self.project(value))
            except Exception as exc:
                log.warning("手机命令失败 %s %s", req["command"], type(exc).__name__)
                message = redact(exc).replace(str(self.core.paths.root), "本机目录")
                if channel == "configure" and req["args"].get("api_key"):
                    message = message.replace(req["args"]["api_key"], "***")
                response = reply(ok=False, error=dict(code=type(exc).__name__, message=message[:260]))
            result.set_result(response)
            self.requests[key] = digest, result
            if len(self.requests) > 96:
                self.retired.add(self.requests.popitem(last=False)[0])
            return response
        finally:
            self.pending.pop(key, None)

    async def execute(self, channel, command, args):
        if not isinstance(args, dict) or (channel == "configure") != (command in CONFIGURE):
            raise ValueError("无效命令通道")
        if command == "create_profile":
            self.marker.touch()
            return await self.attach()
        if command == "discard_preview":
            self.discard(args["preview_id"])
            return {}
        if command == "commit_archive":
            preview_id = args["preview_id"]
            if preview_id not in self.previews:
                raise ValueError("预览已失效")
            self.device.stop("")
            try:
                result = await self.core.commit_archive(preview_id, confirm_replace=args.get("confirm_replace") is True)
                self.just_migrated = True
                for item in list(self.previews):
                    self.discard(item)
                return result
            finally:
                self.discard(preview_id)
        if command == "replay":
            return await self.audio.replay(args["message_id"])
        if command == "silence_round":
            if args["round_id"] and args["round_id"] == self.core.chat.active_round:
                return await self.core.stop_playback()
            return {"ok": False}
        if command == "stop_playback":
            return await self.audio.stop(args["play_id"])
        if command not in COMMANDS or command in PRIVATE:
            raise ValueError("此操作未开放")
        if not self.created and command not in {"commit_archive", "preview_archive"}:
            raise ValueError("请先创建本机档案")
        self.core.client.begin_operation()
        if command in FILE_COMMANDS:
            return await self.file_command(command, args)
        result = COMMANDS[command](self.core, **args)
        return await result if inspect.isawaitable(result) else result


    def discard(self, preview_id):
        path = self.previews.pop(preview_id, None)
        if path:
            Path(path).unlink(missing_ok=True)

    async def file_command(self, command, args):
        if command == "backup":
            token = str(uuid.uuid4())
            path = str(self.device.filePath(token))
            await self.core.backup(path)
            return {"export": token}
        path = str(self.device.filePath(args["file"]))
        keep = False
        try:
            if command == "preview_archive":
                result = await self.core.preview_archive(kind=args["kind"], path=path)
                self.previews[result["preview_id"]] = path
                keep = True
                return result
            if command == "send_image":
                return await self.core.send_image(path)
            return await self.core.set_avatar(path)
        finally:
            if not keep and os.path.exists(path):
                os.unlink(path)


class Host:
    def __init__(self, root, device):
        import agentluo_lite
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True, name="lite-python")
        self.thread.start()

        async def create():
            return Session(root, Path(agentluo_lite.__file__).parent / "resources", device)
        self.session = asyncio.run_coroutine_threadsafe(create(), self.loop).result()

    def submit(self, channel, data, completion):
        async def dispatch():
            try:
                if channel == "attach":
                    result = await self.session.attach()
                else:
                    result = await self.session.request(channel, json.loads(data))
                completion.complete(json.dumps(result))
            except Exception as exc:
                log.error("手机运行时异常 %s", type(exc).__name__)
                completion.fail("无法完成本机操作，请重新打开应用")
        asyncio.run_coroutine_threadsafe(dispatch(), self.loop)

    def audio(self, play_id, status, position, level):
        asyncio.run_coroutine_threadsafe(self.session.audio.signal(play_id, status, position, level), self.loop)

    def visibility(self, enabled):
        asyncio.run_coroutine_threadsafe(self.session.visibility(enabled), self.loop)
