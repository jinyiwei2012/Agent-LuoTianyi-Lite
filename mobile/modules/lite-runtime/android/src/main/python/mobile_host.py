"""手机进程入口。只有专用事件循环能访问 Core。"""
import asyncio
import hashlib
import inspect
import os
import json
import logging
import re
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
RETIRED_LIMIT = 256
OP_ORDER = re.compile(r"(\d{1,20})(?:-(\d{1,20}))?\Z")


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
        self.op_generation = 0
        self.native_epoch = 0
        self.client_epoch = ""
        self.seq = 0
        self.requests = OrderedDict()
        self.pending = {}
        self.previews = {}
        self.retired = OrderedDict()
        self.retired_order = {}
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
        return dict(v=1, runtime_id=self.runtime_id, profile_version=self.core.profile.version,
                    op_generation=self.op_generation, client_epoch=self.client_epoch)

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
        if name in {"play", "play_pcm", "play_stop"}:
            await self.audio.consume(event)
        elif name in EVENTS:
            self.publish(name, self.project(event))

    async def attach(self, client_epoch=None):
        async with self.start_lock:
            if client_epoch is not None:
                if not isinstance(client_epoch, str) or len(client_epoch) > 160:
                    return dict(**self.envelope(), error=dict(
                        code="STALE_OPERATION", message="页面操作代次无效，请重新载入。",
                    ))
                native_epoch, separator, _js_epoch = client_epoch.partition(":")
                if not separator or not native_epoch.isdecimal() or len(native_epoch) > 18 or not _js_epoch:
                    return dict(**self.envelope(), error=dict(
                        code="STALE_OPERATION", message="页面操作代次无效，请重新载入。",
                    ))
                native_epoch = int(native_epoch)
                if native_epoch <= 0:
                    return dict(**self.envelope(), error=dict(
                        code="STALE_OPERATION", message="页面操作代次无效，请重新载入。",
                    ))
                if native_epoch < self.native_epoch:
                    return dict(**self.envelope(), error=dict(
                        code="STALE_OPERATION", message="页面操作代次已过期，请重新载入。",
                    ))
                if native_epoch > self.native_epoch:
                    self.native_epoch = native_epoch
                    self.op_generation = native_epoch
                    self.client_epoch = client_epoch
                    self.requests.clear()
                    self.retired.clear()
                    self.retired_order.clear()
                elif client_epoch != self.client_epoch:
                    return dict(**self.envelope(), error=dict(
                        code="STALE_OPERATION", message="页面操作令牌不匹配，请重新载入。",
                    ))
            if self.admission() is not None:
                await self.core.start(check_diary=not self.just_migrated)
        snapshot = self.project(await self.core.bootstrap())
        snapshot["audio"] = self.audio.state()
        cache = self.core.cache
        return dict(**self.envelope(), seq=self.seq, created=self.created,
                    cache_revision=cache.revision, retained_ids=cache.retained_ids, snapshot=snapshot)

    async def visibility(self, enabled):
        await self.core.set_window_state("foreground" if enabled else "tray")
        if enabled:
            await self.attach()

    @staticmethod
    def operation_order(op):
        # 超出长度上限的编号按旧式有界窗口处理，避免大整数解析和内存放大。
        if len(op) > 41:
            return None
        match = OP_ORDER.fullmatch(op)
        if not match:
            return None
        first, second = match.groups()
        if second is None:
            return "step", int(first)
        return "clock", (int(first), int(second))

    def clock_state(self, version):
        state = self.retired_order.get("clock")
        if state is None or state["version"] != version:
            state = {"version": version, "closed": None, "active": [0, 0]}
            self.retired_order["clock"] = state
        return state

    @staticmethod
    def close_clock(state):
        active = state["active"]
        closed = state["closed"]
        if closed is None:
            state["closed"] = [active[0], active[1]]
        else:
            closed[0] = max(closed[0], active[0])
            closed[1] = max(closed[1], active[1])
        state["active"] = [0, 0]

    def operation_token(self, key):
        version, generation, op = key
        parsed = self.operation_order(op)
        if parsed and parsed[0] == "clock":
            return self.clock_state(version)["active"]
        return None

    def retire(self, key, generation=None):
        version, op_generation, op = key
        if version != self.core.profile.version or op_generation != self.op_generation:
            return
        parsed = self.operation_order(op)
        if parsed:
            kind, value = parsed
            if kind == "step":
                current = self.retired_order.get(kind)
                if current is None or current[0] != version or value > current[1]:
                    self.retired_order[kind] = (version, value)
                return
            timestamp, counter = value
            state = self.clock_state(version)
            if generation is state["active"]:
                active = state["active"]
                active[0] = max(active[0], timestamp)
                active[1] = max(active[1], counter)
            else:
                closed = state["closed"]
                if closed is None:
                    state["closed"] = [timestamp, counter]
                else:
                    closed[0] = max(closed[0], timestamp)
                    closed[1] = max(closed[1], counter)
            return
        self.retired[key] = None
        self.retired.move_to_end(key)
        while len(self.retired) > RETIRED_LIMIT:
            self.retired.popitem(last=False)

    def expired(self, key):
        if key in self.retired:
            return True
        version, op_generation, op = key
        if op_generation != self.op_generation:
            return True
        parsed = self.operation_order(op)
        if not parsed:
            return False
        kind, value = parsed
        if kind == "step":
            current = self.retired_order.get(kind)
            return bool(current and current[0] == version and value <= current[1])
        timestamp, counter = value
        state = self.clock_state(version)
        closed = state["closed"]
        if closed and timestamp <= closed[0] and counter <= closed[1]:
            return True
        active = state["active"]
        # 同一 JS 生命周期内计数器单调递增，时间戳回拨不影响新编号判定。
        if counter > active[1]:
            return False
        if timestamp <= active[0]:
            return True
        # 计数器回落且时间戳前进，视为 JS 模块重载，旧代并入封闭水位。
        self.close_clock(state)
        return False

    async def request(self, channel, req):
        op = req["op_id"]
        if not isinstance(op, str) or not op:
            raise ValueError("操作编号无效")
        request_generation = req.get("op_generation")

        def reply(**fields):
            envelope = self.envelope()
            if isinstance(req.get("client_epoch"), str):
                envelope["client_epoch"] = req["client_epoch"]
            if type(request_generation) is int:
                envelope["op_generation"] = request_generation
            return dict(**envelope, op_id=op, **fields)
        current = self.envelope()
        if any(req.get(k) != current[k] for k in ("v", "runtime_id", "profile_version")):
            return reply(ok=False, error=dict(code="STALE_PROFILE", message="档案已更新，请刷新"))
        if type(request_generation) is not int or request_generation != self.op_generation:
            return reply(ok=False, error=dict(code="STALE_OPERATION", message="操作代次已更新，请刷新"))
        if req.get("client_epoch") != self.client_epoch:
            return reply(ok=False, error=dict(code="STALE_OPERATION", message="页面操作代次已更新，请刷新"))
        key = (self.core.profile.version, request_generation, op)
        digest = hashlib.sha256((channel + json.dumps(req, sort_keys=True)).encode()).digest()
        item = self.pending.get(key) or self.requests.get(key)
        if item:
            if item[0] != digest:
                return reply(ok=False, error=dict(code="CONFLICT", message="操作参数冲突"))
            return await asyncio.shield(item[1])
        if self.expired(key):
            return reply(ok=False, error=dict(code="EXPIRED", message="操作已结束，请刷新"))
        token = self.operation_token(key)
        expected = self.core.profile.version
        result = asyncio.get_running_loop().create_future()
        self.pending[key] = digest, result, token
        try:
            try:
                value = await self.execute(channel, req["command"], req["args"])
                if expected != self.core.profile.version and req["command"] != "commit_archive":
                    response = reply(ok=False, error=dict(code="STALE_PROFILE", message="档案已更新，请刷新"))
                elif request_generation != self.op_generation and req["command"] != "commit_archive":
                    response = reply(ok=False, error=dict(code="STALE_OPERATION", message="操作代次已更新，请刷新"))
                else:
                    response = reply(ok=True, result=self.project(value))
            except Exception as exc:
                log.warning("手机命令失败 %s %s", req["command"], type(exc).__name__)
                message = redact(exc).replace(str(self.core.paths.root), "本机目录")
                if channel == "configure" and req["args"].get("api_key"):
                    message = message.replace(req["args"]["api_key"], "***")
                response = reply(ok=False, error=dict(code=type(exc).__name__, message=message[:260]))
            result.set_result(response)
            if request_generation == self.op_generation and req.get("client_epoch") == self.client_epoch:
                self.requests[key] = digest, result, token
                if len(self.requests) > 96:
                    retired_key, entry = self.requests.popitem(last=False)
                    self.retire(retired_key, entry[2])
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
                    result = await self.session.attach(data)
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
