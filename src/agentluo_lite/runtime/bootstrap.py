from __future__ import annotations

import json
from typing import TYPE_CHECKING

from agentluo_lite.character.life.diary import DiaryService
from agentluo_lite.character.memory.maintenance import MaintenanceService
from agentluo_lite.character.memory.service import MemoryService
from agentluo_lite.character.skills.singing import SingingService
from agentluo_lite.infrastructure.lifecycle import CoreError
from agentluo_lite.infrastructure.models.client import ModelClient
from agentluo_lite.infrastructure.models.flash import FlashVoice
from agentluo_lite.infrastructure.models.config import ModelConfigService, SettingsStore
from agentluo_lite.infrastructure.platform.paths import ProfilePaths, write_json_atomic
from agentluo_lite.infrastructure.storage.settings_schema import portable_settings, reference_audio_stems, validate_settings
from agentluo_lite.infrastructure.storage.chat_db import ChatDB
from agentluo_lite.infrastructure.storage.media import MediaStore
from agentluo_lite.infrastructure.storage.memory_db import MemoryDB
from agentluo_lite.interaction.chat.service import ChatService
from agentluo_lite.interaction.social.moments import MomentsService
from agentluo_lite.interaction.social.runner import DynamicInteractionRunner
from agentluo_lite.interaction.touch import TouchService
from agentluo_lite.runtime.profile_services import ProfileServices

if TYPE_CHECKING:
    from .core import Core


def _migrate_restored_credentials(profile: ProfilePaths, chat: ChatDB) -> None:
    """旧桌面恢复档曾使用安装级密钥。先原子撤权，最后写标记，失败可重试。"""
    if chat.get_meta("credential_scope") in {"profile", "migrated"}:
        return
    try:
        try:
            settings = json.loads(profile.settings_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            settings = {}
        # 无法读取或撤权时不能用默认设置覆盖原件，也不能提前标记迁移完成。
        validate_settings(settings, reference_stems=reference_audio_stems(profile.settings_file))
        write_json_atomic(profile.settings_file, portable_settings(settings))
    except OSError as exc:
        raise CoreError("旧恢复档授权迁移失败，请检查 settings.json 的读写权限和剩余磁盘空间后重试") from exc
    except (ValueError, OverflowError, RecursionError) as exc:
        raise CoreError("旧恢复档的设置已损坏，请修复 settings.json 或从备份还原该文件后重试") from exc
    chat.set_meta("credential_scope", "migrated")


def build_services(runtime: Core, profile: ProfilePaths) -> ProfileServices:
    """独立装配候选服务图，不修改当前 Core 状态；失败时关闭已建候选资源。"""
    chat_db: ChatDB | None = None
    memory_db: MemoryDB | None = None
    try:
        events = runtime.events.scoped(profile.version) if runtime.admission is not None else runtime.events
        chat_db = ChatDB(profile.chat_db)
        # 双端导入沿用本机预设。整档恢复使用独立密钥目录，切档失败时旧档仍可用。
        secrets = runtime.install_secrets
        voices = runtime.paths.data / "voices"
        if chat_db.get_meta("restored_from_backup") == "1":
            if runtime.restored_secret_factory is None:
                _migrate_restored_credentials(profile, chat_db)
                secrets = runtime.install_secrets.for_profile(profile.version)
            else:
                # Android 旧版已经隔离，不能在升级时清掉本机重配后的授权。
                secrets = runtime.restored_secret_factory(profile.version)
            voices = voices / profile.version
        settings_store = SettingsStore(profile.settings_file)
        config = ModelConfigService(settings_store, secrets)
        memory_db = MemoryDB(profile.memory_db)
        client = ModelClient(
            config,
            exiting=lambda: runtime._exiting,
            admission=(lambda: runtime.admission() if runtime.profile.version == profile.version else None)
            if runtime.admission is not None else None,
            client=runtime._http_client,
            transport=runtime._transport if runtime._http_client is None else None,
            reference_loader=runtime._load_reference,
            flash_voice=FlashVoice(runtime.paths.resources / "tts" / "flash_lively.wav", voices),
        )
        memory = MemoryService(
            profile, chat_db, memory_db, config, client, runtime.paths.index_dir(profile.version),
            index_factory=runtime.index_factory,
        )
        maintenance = MaintenanceService(chat_db, memory, config, client, runtime._prompts())
        media = MediaStore(profile, chat_db)
        singing = SingingService(runtime.paths.resources, chat_db, config, client, runtime._prompts())
        touch_service = TouchService(runtime.paths.resources)
        moments = MomentsService(chat_db, memory, events)
        chat = ChatService(
            profile=profile,
            cache_dir=runtime.paths.cache_dir(profile.version, ""),
            db=chat_db,
            memory=memory,
            maintenance=maintenance,
            config=config,
            client=client,
            prompts=runtime._prompts(),
            media=media,
            singing=singing,
            touch=touch_service,
            events=events,
            tts_reference_loader=runtime._load_reference,
            pause_guard=lambda: runtime._paused or runtime.background_blocked(),
            begin_round=client.begin_operation if runtime.admission is not None else None,
        )
        dynamic = DynamicInteractionRunner(
            chat_db, moments, config, client, runtime._prompts(), events
        )
        diary = DiaryService(
            profile, chat_db, moments, memory, config, client, runtime._prompts(),
            events, clock=runtime._clock,
        )
        return ProfileServices(
            profile=profile,
            settings_store=settings_store,
            config=config,
            chat_db=chat_db,
            memory_db=memory_db,
            client=client,
            memory=memory,
            maintenance=maintenance,
            media=media,
            singing=singing,
            moments=moments,
            chat=chat,
            dynamic=dynamic,
            diary=diary,
        )
    except BaseException:
        # ModelClient 的资源按需创建，同步装配阶段失败时尚无自有连接需要关闭。
        for db in (chat_db, memory_db):
            if db is not None:
                try:
                    db.close()
                except Exception:  # noqa: BLE001
                    pass
        raise
