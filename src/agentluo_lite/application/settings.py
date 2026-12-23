from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from agentluo_lite.infrastructure.events import EventBus
from agentluo_lite.infrastructure.models.config import ModelConfigService


@dataclass
class SettingsActions:
    """编辑当前档案设置，保持配置、主动发言开关与界面通知一致。"""

    config: ModelConfigService
    events: EventBus
    on_proactive: Callable[[bool], None]

    async def save_preferences(self, patch: dict[str, Any]) -> dict[str, Any]:
        prefs = self.config.save_preferences(patch)
        await self.events.emit("settings.updated", settings=self.view())
        return prefs

    def view(self) -> dict[str, Any]:
        return {
            "proactive_enabled": self.config.proactive_enabled(),
            "auto_read": self.config.auto_read(),
            "tts_consent": self.config.tts_consent(),
            "volume": self.config.volume(),
        }

    async def set_proactive(self, enabled: bool) -> dict[str, Any]:
        self.config.set_proactive_enabled(bool(enabled))
        self.on_proactive(bool(enabled))
        await self.events.emit("settings.updated", settings=self.view())
        return self.view()

    async def set_auto_read(self, enabled: bool) -> dict[str, Any]:
        self.config.set_auto_read(bool(enabled))
        await self.events.emit("settings.updated", settings=self.view())
        return self.view()

    async def set_tts_consent(self, consent: bool) -> dict[str, Any]:
        self.config.set_tts_consent(bool(consent))
        await self.events.emit("settings.updated", settings=self.view())
        return self.view()

    async def set_volume(self, volume: float) -> dict[str, Any]:
        self.config.set_volume(volume)
        await self.events.emit("settings.updated", settings=self.view())
        return self.view()

    def models_status(self) -> dict[str, Any]:
        return self.config.status()

    async def emit_models(self) -> None:
        await self.events.emit("settings.updated", settings=self.view())
        await self.events.emit("models.updated", models=self.config.status())

    async def save_one_key(self, api_key: str, workspace_id: str | None = None) -> dict[str, Any]:
        self.config.save_one_key(api_key, workspace_id)
        await self.emit_models()
        return self.config.status()

    async def save_manual_model(self, purpose: str, **fields: Any) -> dict[str, Any]:
        self.config.save_manual(purpose, **fields)
        await self.emit_models()
        return self.config.status()

    async def clear_model_key(self, purpose: str) -> dict[str, Any]:
        self.config.clear_key(purpose)
        await self.emit_models()
        return self.config.status()
