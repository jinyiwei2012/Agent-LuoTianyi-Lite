from __future__ import annotations

from typing import TYPE_CHECKING

from agentluo_lite.character.life.diary import DiaryService
from agentluo_lite.character.memory.maintenance import MaintenanceService
from agentluo_lite.character.memory.service import MemoryService
from agentluo_lite.character.skills.singing import SingingService
from agentluo_lite.infrastructure.models.client import ModelClient
from agentluo_lite.infrastructure.models.flash import FlashVoice
from agentluo_lite.infrastructure.models.config import ModelConfigService, SettingsStore
from agentluo_lite.infrastructure.platform.paths import ProfilePaths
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


def build_services(runtime: Core, profile: ProfilePaths) -> ProfileServices:
    """独立装配候选服务图，不修改当前 Core 状态；失败时关闭已建候选资源。"""
    chat_db: ChatDB | None = None
    memory_db: MemoryDB | None = None
    try:
        settings_store = SettingsStore(profile.settings_file)
        config = ModelConfigService(settings_store, runtime.secrets)
        chat_db = ChatDB(profile.chat_db)
        memory_db = MemoryDB(profile.memory_db)
        client = ModelClient(
            config,
            client=runtime._http_client,
            transport=runtime._transport if runtime._http_client is None else None,
            reference_loader=runtime._load_reference,
            flash_voice=FlashVoice(runtime.paths.resources / "tts" / "flash_lively.wav", runtime.paths.data / "voices"),
        )
        memory = MemoryService(
            profile, chat_db, memory_db, config, client, runtime.paths.index_dir(profile.version)
        )
        maintenance = MaintenanceService(chat_db, memory, config, client, runtime._prompts())
        media = MediaStore(profile, chat_db)
        singing = SingingService(runtime.paths.resources, chat_db, config, client, runtime._prompts())
        touch_service = TouchService(runtime.paths.resources)
        moments = MomentsService(chat_db, memory, runtime.events)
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
            events=runtime.events,
            tts_reference_loader=runtime._load_reference,
            pause_guard=lambda: runtime._paused,
        )
        dynamic = DynamicInteractionRunner(
            chat_db, moments, config, client, runtime._prompts(), runtime.events
        )
        diary = DiaryService(
            profile, chat_db, moments, memory, config, client, runtime._prompts(),
            runtime.events, clock=runtime._clock,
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
