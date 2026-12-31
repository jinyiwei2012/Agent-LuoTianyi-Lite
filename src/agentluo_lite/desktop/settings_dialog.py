"""设置对话框：模型与朗读、偏好与头像、主动发言与长期回忆、档案备份、程序运行与说明。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QObject, QSize, Qt, QThreadPool, Signal, Slot
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QStyle,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from agentluo_lite.desktop.avatar_crop_dialog import AvatarCropDialog, AvatarImageError, load_avatar_image
from agentluo_lite.desktop.styles import PRIMARY_BUTTON_STYLE, SETTINGS_STYLE, TITLE_STYLE
from agentluo_lite.desktop.view_state import memory_live, normalize_memory_state
from agentluo_lite.desktop.widgets import avatar_pixmap
from agentluo_lite.infrastructure.models.registry import PURPOSES, purpose_spec

from .settings.archive import build_archive_tab
from .settings.behaviour import build_behaviour_tab
from .settings.help import build_help_tab
from .settings.models import build_models_tab
from .settings.preferences import build_preferences_tab
from .settings.runtime import build_runtime_tab

log = logging.getLogger(__name__)

STATE_TEXT = {
    "disabled": "长期回忆未启用",
    "unconfigured": "检索模型未配齐",
    "unbuilt": "尚未建立个人索引（需要确认后建立）",
    "building": "索引正在建立中",
    "mismatch": "向量模型/维度已变更，需要重建索引",
    "corrupt": "索引损坏或与正本不一致，需要重建",
    "error": "上次建立失败，需要重新确认建立",
    "ready": "长期回忆可用",
}


@dataclass(frozen=True)
class _ProfileAction:
    callback_epoch: int
    profile_epoch: int | None
    version: str | None


class _AvatarRead(QObject):
    """工作线程只解码 QImage，不持有窗口或操作控件。"""

    finished = Signal(object, object, str)

    def __init__(self, action: _ProfileAction, path: str) -> None:
        super().__init__()
        self.action = action
        self.path = path

    def run(self) -> None:
        try:
            image = load_avatar_image(self.path)
        except AvatarImageError as exc:
            self.finished.emit(self, None, str(exc))
        except Exception as exc:  # noqa: BLE001
            log.warning("头像解码失败：%s", type(exc).__name__)
            self.finished.emit(self, None, "无法解码头像，请尝试其他图片")
        else:
            self.finished.emit(self, image, "")


class SettingsDialog(QDialog):
    def __init__(self, host: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.host = host
        self._callback_epoch = 0
        self._memory_action_seq = 0
        self._cache_request_seq = 0
        self._avatar_read: _AvatarRead | None = None
        self.memory_dialog: Any = None
        self.setWindowTitle("设置")
        self.resize(900, 720)
        self.setStyleSheet(SETTINGS_STYLE)
        self.setModal(False)
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        self.tabs = QTabWidget()
        self.tabs.tabBar().setExpanding(False)
        root.addWidget(self.tabs, 1)
        build_models_tab(self)
        build_preferences_tab(self)
        build_behaviour_tab(self)
        build_archive_tab(self)
        build_runtime_tab(self)
        build_help_tab(self)
        bottom = QHBoxLayout()
        bottom.addStretch(1)
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.close)
        bottom.addWidget(close_btn)
        root.addLayout(bottom)
        self.refresh_from_host()

    def _show_help(self, title: str, text: str) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setFixedWidth(480)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(24, 22, 24, 18)
        layout.setSpacing(20)
        message = QLabel()
        message.setTextFormat(Qt.TextFormat.PlainText)
        message.setText(text)
        message.setWordWrap(True)
        message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(message)
        ok = QPushButton("确定")
        ok.setDefault(True)
        ok.setStyleSheet(PRIMARY_BUTTON_STYLE)
        ok.clicked.connect(dialog.accept)
        layout.addWidget(ok, 0, Qt.AlignmentFlag.AlignRight)
        dialog.open()

    def _section(self, page: QVBoxLayout, title: str, help_text: str) -> QVBoxLayout:
        frame = QFrame()
        frame.setObjectName("settingsSection")
        page.addWidget(frame)
        body = QVBoxLayout(frame)
        body.setContentsMargins(20, 14, 20, 16)
        body.setSpacing(12)
        header = QHBoxLayout()
        header.setSpacing(6)
        heading = QLabel(title)
        heading.setStyleSheet(TITLE_STYLE)
        header.addWidget(heading)
        help_btn = QToolButton()
        help_btn.setAccessibleName(f"{title}的说明")
        help_btn.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_MessageBoxQuestion))
        help_btn.setIconSize(QSize(20, 20))
        help_btn.setFixedSize(28, 28)
        help_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        help_btn.clicked.connect(lambda: self._show_help(title, help_text))
        header.addWidget(help_btn)
        header.addStretch(1)
        body.addLayout(header)
        return body

    # ================================================================== 模型与朗读
    def refresh_models(self) -> None:
        models = self.host.models or {}
        one = models.get("one_key") or {}
        for field in (self.one_workspace, self.tts_workspace):
            if not field.hasFocus():
                field.setText(str(one.get("workspace_id") or ""))
        purposes = models.get("purposes") or {}
        configured = sum(bool(info.get("has_key")) for info in purposes.values())
        self.one_status.setText(f"{configured} / {len(PURPOSES)} 项已保存密钥" if configured else "尚未保存密钥")
        for purpose, row in self._model_rows.items():
            spec = purpose_spec(purpose)
            info = purposes.get(purpose) or {}
            row["base"].setText(str(info.get("base_url") or ""))
            row["model"].setText(str(info.get("model") or ""))
            row["key"].clear()
            row["key"].setPlaceholderText("已保存密钥" if info.get("has_key") else "未填写 API Key")
            if not spec.base_url_editable and "provider" in row:
                combo = row["provider"]
                providers = [
                    item for item in (info.get("providers") or [])
                    if isinstance(item, dict) and item.get("id")
                ]
                combo.blockSignals(True)
                combo.clear()
                for item in providers:
                    combo.addItem(str(item.get("label") or item["id"]), str(item["id"]))
                current = str(info.get("provider") or "")
                index = combo.findData(current)
                if index < 0 and combo.count():
                    index = 0
                combo.setCurrentIndex(index if index >= 0 else -1)
                combo.setEnabled(bool(providers))
                combo.blockSignals(False)
            if info.get("verified") and info.get("ready"):
                mark, color = "✓ 已验证可用", "#2e7d4f"
            elif info.get("ready"):
                mark, color = "● 已保存配置，尚未验证", "#a56718"
            else:
                mark, color = "○ 未就绪：" + str(info.get("reason") or "配置不完整"), "#b24a5a"
            detail = str(info.get("verification_message") or "").strip()
            if detail and info.get("verified") is False:
                mark += f"（上次验证：{detail[:120]}）"
            row["status"].setText(mark)
            row["status"].setStyleSheet(f"color: {color}; font-size: 15px;")
            if purpose == "embedding" and "dimensions" in row:
                extra = info.get("extra") or {}
                try:
                    dims = int(extra.get("dimensions") or 1024)
                except (TypeError, ValueError):
                    dims = 1024
                if not row["dimensions"].hasFocus():
                    row["dimensions"].setValue(dims)
        settings = self.host.boot.get("settings") or {}
        for widget, value in ((self.auto_read, settings.get("auto_read", True)), (self.tts_consent, settings.get("tts_consent", False))):
            widget.blockSignals(True)
            widget.setChecked(bool(value))
            widget.blockSignals(False)
        self.volume.blockSignals(True)
        self.volume.setValue(int(round(float(settings.get("volume", 0.8)) * 100)))
        self.volume.blockSignals(False)
        self.volume_label.setText(f"{self.volume.value()}%")

    def _save_one_key(self) -> None:
        if not self._ensure_profile_ready():
            return
        key = self.one_key.text().strip()
        ws = self.one_workspace.text().strip()
        if not key:
            if (self.host.models or {}).get("purposes", {}).get("chat", {}).get("has_key"):
                QMessageBox.information(self, "提示", "界面不回显已保存密钥；如需重新保存请重新输入 API Key。")
            else:
                QMessageBox.warning(self, "缺少密钥", "请先输入百炼 API Key。")
            return
        if not self.save_one.isEnabled():
            return
        if memory_live(self.host.memory_state or {}):
            QMessageBox.information(self, "索引正在建立", "请等待完成或取消后再使用 OneKey。")
            return
        counts = (self.host.memory_state or {}).get("counts") or {}
        voice = (
            "自动朗读会发送台词，优先复用活泼音色。没有可用绑定时会上传随包独白，在百炼创建并保留音色。"
            if ws else "未填写业务空间编号，本次不开启语音朗读。"
        )
        action = self._profile_action()
        if not self._confirm(
            action, "确认一键启用",
            "将用同一把百炼密钥覆盖六项模型配置，清空验证状态，开启图片理解、主动发言和长期回忆。密钥加密保存在本机。\n\n"
            "聊天、图片和选入的记忆将按需发送到百炼。"
            f"当前档案有 {counts.get('items', 0)} 条个人记忆。若无有效索引，会在后台发送个人记忆和建立期间新增的内容进行向量化。"
            "检索时会发送查询和候选记忆进行重排。\n\n"
            f"{voice}\n\n初始化和后续调用都可能计费，驻留托盘时也可能调用。确定启用吗？",
        ):
            return
        self.save_one.setEnabled(False)
        self.save_one.setText("正在启用…")

        def done(payload):
            self.save_one.setEnabled(True)
            self.save_one.setText("一键启用")
            if payload and payload.get("ok"):
                self.one_key.clear()
                for row in self._model_rows.values():
                    row["key"].clear()
                self._refresh_behaviour()
            else:
                self._error("一键配置未完成", payload)

        self._submit(action, "save_one_key", (key, ws), {"activate": True}, done)

    def _row_payload(self, purpose: str) -> dict[str, Any]:
        spec = purpose_spec(purpose)
        row = self._model_rows[purpose]
        fields: dict[str, Any] = {
            "model": row["model"].text().strip(),
            "api_key": row["key"].text().strip() or None,
        }
        if spec.base_url_editable:
            fields["base_url"] = row["base"].text().strip()
        else:
            combo = row.get("provider")
            provider = str(combo.currentData() or "") if combo is not None else ""
            if provider:
                fields["provider"] = provider
            if purpose == "tts":
                fields["workspace_id"] = self.tts_workspace.text().strip()
        if purpose == "embedding" and "dimensions" in row:
            fields["extra"] = {"dimensions": int(row["dimensions"].value())}
        return fields

    def _save_model(self, purpose: str) -> None:
        if not self._ensure_profile_ready():
            return
        spec = purpose_spec(purpose)
        fields = self._row_payload(purpose)
        if not fields["model"]:
            QMessageBox.warning(self, "缺少模型", "请填写模型名称。")
            return
        if not spec.base_url_editable and not fields.get("provider"):
            QMessageBox.warning(self, "缺少服务商", f"请为{spec.label}选择已适配的服务商。")
            return

        def done(payload):
            if payload and payload.get("ok"):
                self._model_rows[purpose]["key"].clear()
                self._status(f"{spec.label} 配置已保存；验证状态已清空。")
            else:
                self._error("保存失败", payload)

        self._submit(self._profile_action(), "save_manual_model", (purpose,), fields, done)

    def _verify_model(self, purpose: str) -> None:
        if not self._ensure_profile_ready():
            return
        if purpose == "tts" and not self.tts_consent.isChecked():
            QMessageBox.information(self, "尚未授权", "请先允许上传台词和参考音频，再验证语音合成。")
            return
        label = purpose_spec(purpose).label
        action = self._profile_action()
        if not self._confirm(
            action, "验证模型（可能计费）",
            f"将使用已保存的配置向服务商发出一次真实的“{label}”请求来验证可用性，可能产生费用。\n"
            "验证前不会自动换服务、模型或密钥。确定继续吗？",
        ):
            return

        def done(payload):
            if payload and payload.get("ok"):
                value = payload.get("value") or {}
                if value.get("ok"):
                    self._status(f"{label} 验证通过。")
                else:
                    QMessageBox.warning(self, "验证未通过", f"{label}：{value.get('message') or '服务未返回可用结果'}")
            else:
                self._error("验证失败", payload)

        self._submit(action, "verify_model", (purpose,), {}, done)

    def _clear_model_key(self, purpose: str) -> None:
        if not self._ensure_profile_ready():
            return
        label = purpose_spec(purpose).label
        action = self._profile_action()
        if not self._confirm(action, "清除密钥", f"确定清除“{label}”已保存的 API Key 吗？"):
            return
        self._submit(action, "clear_model_key", (purpose,), {}, lambda payload: None if payload and payload.get("ok") else self._error("清除失败", payload))

    def _toggle_auto_read(self, checked: bool) -> None:
        if not self._ensure_profile_ready():
            return
        self._submit(self._profile_action(), "set_auto_read", (bool(checked),), {}, self._on_save_result)

    def _toggle_tts_consent(self, checked: bool) -> None:
        if not self._ensure_profile_ready():
            return
        action = self._profile_action()
        if checked and not self._confirm(
            action, "启用语音合成确认",
            "验证与朗读会上传台词，可能产生费用。Flash 首次使用时会上传随包的活泼独白，在你的百炼空间创建并保留音色。"
            "更换密钥或空间可能重新创建。关闭授权或清理缓存不会删除云端音色。旧版 Next 每次上传参考音频。\n\n确定启用吗？",
        ):
            if self._action_current(action):
                self.tts_consent.blockSignals(True)
                self.tts_consent.setChecked(False)
                self.tts_consent.blockSignals(False)
            return
        self._submit(action, "set_tts_consent", (bool(checked),), {}, self._on_save_result)

    def _volume_moving(self, value: int) -> None:
        self.volume_label.setText(f"{value}%")
        self.host.set_volume_preview(value / 100.0)

    def _volume_save(self) -> None:
        if not self._ensure_profile_ready():
            return
        value = self.volume.value() / 100.0
        self._submit(self._profile_action(), "set_volume", (value,), {}, self._on_save_result)

    # ================================================================== 偏好与头像
    def _refresh_preferences(self) -> None:
        prefs = self.host.boot.get("preferences") or {}
        self.pref_relationship.setCurrentText(str(prefs.get("relationship") or ""))
        self.pref_address.setText(str(prefs.get("address") or ""))
        self.pref_expression.setCurrentText(str(prefs.get("expression") or ""))
        self.pref_personality.setText(str(prefs.get("personality") or ""))
        self.pref_background.setPlainText(str(prefs.get("background") or ""))
        self.refresh_avatar()

    def refresh_avatar(self) -> None:
        avatar = self.host.avatar or {}
        path = str(avatar.get("path") or "")
        pix = avatar_pixmap(path, 80) if avatar.get("configured") else QPixmap()
        if not pix.isNull():
            self.avatar_preview.setPixmap(pix)
        else:
            self.avatar_preview.setPixmap(QPixmap())
            self.avatar_preview.setText("未设置头像")

    def _save_preferences(self) -> None:
        if not self._ensure_profile_ready():
            return
        patch = {
            "relationship": self.pref_relationship.currentText().strip(),
            "address": self.pref_address.text().strip(),
            "expression": self.pref_expression.currentText().strip(),
            "personality": self.pref_personality.text().strip(),
            "background": self.pref_background.toPlainText().strip(),
        }

        def done(payload):
            if payload and payload.get("ok"):
                self.host.boot["preferences"] = payload.get("value") or patch
                self.pref_status.setText("偏好已保存")
            else:
                self._error("保存失败", payload)

        self._submit(self._profile_action(), "save_preferences", (patch,), {}, done)

    def _choose_avatar(self) -> None:
        if not self._ensure_profile_ready() or self._avatar_read is not None:
            return
        action = self._profile_action()
        path, _ = QFileDialog.getOpenFileName(self, "选择头像图片", "", "图片 (*.png *.jpg *.jpeg *.webp *.bmp *.gif)")
        if not path or not self._action_current(action):
            return
        job = _AvatarRead(action, path)
        job.finished.connect(self._avatar_loaded, Qt.ConnectionType.QueuedConnection)
        self._avatar_read = job
        self._update_avatar_buttons()
        QThreadPool.globalInstance().start(job.run)

    def _update_avatar_buttons(self) -> None:
        enabled = self._profile_ready() and self._avatar_read is None
        self.choose_avatar_btn.setEnabled(enabled)
        self.choose_avatar_btn.setText("正在读取图片…" if self._avatar_read else "选择并裁剪头像…")
        self.reset_avatar_btn.setEnabled(enabled)

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        if self._avatar_read is not None:
            self._avatar_read = None
            self._update_avatar_buttons()

    @Slot(object, object, str)
    def _avatar_loaded(self, job: _AvatarRead, image, error: str) -> None:
        if self._avatar_read is not job:
            return
        self._avatar_read = None
        self._update_avatar_buttons()
        action = job.action
        if not self.isVisible() or not self._action_current(action):
            return
        if error:
            self.host.set_status("头像图片未通过校验：" + error)
            QMessageBox.warning(self, "无法选择头像", error)
            return
        crop_dialog = AvatarCropDialog(image, job.path, self)
        image = None
        try:
            result = crop_dialog.exec()
            if not self._action_current(action):
                self.host.set_status("档案已切换，请重新确认")
                return
            if result != QDialog.DialogCode.Accepted:
                self.host.set_status("已取消头像裁剪，现有头像未改变。")
                return
            crop = crop_dialog.crop_spec()
        finally:
            crop_dialog.release_image()
            crop_dialog.hide()
            crop_dialog.setParent(None)
            try:
                from shiboken6 import delete as delete_qt_object

                delete_qt_object(crop_dialog)
            except Exception:  # noqa: BLE001
                crop_dialog.deleteLater()

        def done(payload):
            if payload and payload.get("ok"):
                self.host.avatar = payload.get("value") or {}
                self.refresh_avatar()
                self.host.set_status("头像已更新为裁剪后的方形图片。")
            else:
                self._error("设置头像失败", payload)

        self._submit(action, "set_avatar", (job.path,), {"crop": crop}, done)

    def _reset_avatar(self) -> None:
        if not self._ensure_profile_ready():
            return
        action = self._profile_action()

        def done(payload):
            if payload and payload.get("ok"):
                self.host.avatar = payload.get("value") or {}
                self.refresh_avatar()
            else:
                self._error("恢复默认头像失败", payload)

        self._submit(action, "reset_avatar", (), {}, done)

    # ================================================================== 主动发言与长期回忆
    def _profile_ready(self) -> bool:
        ready = getattr(self.host, "profile_ready", True)
        return bool(ready() if callable(ready) else ready)

    def _ensure_profile_ready(self) -> bool:
        if self._profile_ready():
            return True
        self.host.set_status("档案正在切换或载入失败，请稍后再试")
        return False

    def _profile_action(self) -> _ProfileAction:
        return _ProfileAction(
            self._callback_epoch, getattr(self.host, "profile_epoch", None),
            getattr(self.host, "applied_profile_version", None) or None,
        )

    def _action_current(self, action: _ProfileAction) -> bool:
        return (
            self._profile_ready() and action.callback_epoch == self._callback_epoch
            and action.profile_epoch == getattr(self.host, "profile_epoch", None)
        )

    def _confirm(self, action: _ProfileAction, title: str, message: str) -> bool:
        # 模态弹窗仍会分派 Qt 事件，后台恢复可能已切换档案。
        answer = QMessageBox.question(
            self, title, message, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if not self._action_current(action):
            self.host.set_status("档案已切换，请重新确认")
            return False
        return answer == QMessageBox.StandardButton.Yes

    def _submit(self, action: _ProfileAction, method: str, args: tuple, kwargs: dict, done) -> None:
        def on_result(payload):
            if not self._action_current(action):
                return
            if (payload or {}).get("profile_version", action.version) != action.version:
                return
            done(payload)

        # 档案变更事件可能尚未到达界面，命令始终带确认前的版本交给后台复核。
        if self._action_current(action):
            self.host.call(method, args, kwargs, on_result, expected_profile_version=action.version)

    def _on_save_result(self, payload: dict[str, Any]) -> None:
        if not payload or not payload.get("ok"):
            self._error("保存失败", payload)

    def update_profile_availability(self) -> None:
        ready = self._profile_ready()
        self._update_avatar_buttons()
        self.calls_btn.setEnabled(ready)
        self._refresh_archive()
        refresh_history = getattr(self, "refresh_history_btn", None)
        if refresh_history is not None:
            refresh_history.setEnabled(True)
            refresh_history.setText("刷新历史" if ready else "重试载入档案")
        self.update_memory_ui()

    def invalidate_callbacks(self) -> None:
        """档案切换或重新载入时作废在途界面回调，避免旧任务终态覆盖新状态。"""
        self.pref_status.clear()
        self.cache_label.setText("正在统计…")
        self.one_key.clear()
        self.one_workspace.clear()
        self.tts_workspace.clear()
        self.save_one.setEnabled(True)
        self.save_one.setText("一键启用")
        self._avatar_read = None
        self._callback_epoch += 1
        self._memory_action_seq += 1
        if self.memory_dialog is not None:
            dialog = self.memory_dialog
            self.memory_dialog = None
            invalidate = getattr(dialog, "invalidate", None)
            if callable(invalidate):
                invalidate()
            hide = getattr(dialog, "hide", None)
            if callable(hide):
                hide()
        if hasattr(self, "build_index_btn"):
            self.update_profile_availability()

    def _begin_memory_action(self) -> int:
        self._memory_action_seq += 1
        return self._memory_action_seq

    def _refresh_behaviour(self) -> None:
        settings = self.host.boot.get("settings") or {}
        self.proactive_check.blockSignals(True)
        self.proactive_check.setChecked(bool(settings.get("proactive_enabled", True)))
        self.proactive_check.blockSignals(False)
        state = normalize_memory_state(self.host.memory_state or {})
        enabled = bool(state.get("enabled", False))
        self.recall_check.blockSignals(True)
        self.recall_check.setChecked(enabled)
        self.recall_check.blockSignals(False)
        self.update_memory_ui()

    def update_memory_ui(self) -> None:
        state = normalize_memory_state(self.host.memory_state or {})
        st = str(state.get("state") or "disabled")
        live = memory_live(state)
        counts = state.get("counts") or {}
        label = STATE_TEXT.get(st, st)
        reason = str(state.get("reason") or "")
        text = f"状态：{label}" + (f"（{reason}）" if reason and st not in {"ready", "disabled"} else "")
        text += f"\n正本：{counts.get('items', 0)} 条记忆 / {counts.get('chunks', 0)} 个分片"
        indexed = state.get("indexed_chunks")
        pending = state.get("pending_chunks")
        if st == "ready" and indexed is not None:
            text += f"；已向量化 {indexed} 个分片"
            if pending:
                text += f"，新增 {pending} 个分片待下次重建索引补齐（仍可被关键词检索命中）"
        self.memory_status.setText(text)
        progress = state.get("progress") if isinstance(state.get("progress"), dict) else {}
        if live:
            if str(progress.get("status") or "") == "building":
                phase = "补齐新增" if progress.get("phase") == "catch_up" else "稳定快照"
                self.memory_progress.setText(
                    f"正在建立索引：{progress.get('processed', 0)} / {progress.get('total', 0)}（{phase}）"
                )
            else:
                self.memory_progress.setText("正在建立索引…")
        elif progress.get("status") == "cancelled":
            self.memory_progress.setText("上次建立已取消。")
        elif str(progress.get("status") or "") == "error":
            self.memory_progress.setText(
                "上次建立未完成：" + str(progress.get("error") or reason or "未知原因")
            )
        elif st == "error":
            self.memory_progress.setText("上次建立未完成：" + str(reason or "未知原因"))
        elif str(progress.get("status") or "") == "ready":
            self.memory_progress.setText("上次建立已完成。")
        else:
            self.memory_progress.setText("")
        self.memory_progress.setVisible(bool(self.memory_progress.text()))
        ready = self._profile_ready()
        self.cancel_index_btn.setEnabled(bool(live) and ready)
        self.build_index_btn.setEnabled(bool(state.get("enabled")) and not live and ready)
        self.memory_list_btn.setEnabled(ready)

    def refresh_memory_status(self) -> None:
        self._memory_action_seq += 1
        state = normalize_memory_state(self.host.memory_state or {})
        self.recall_check.blockSignals(True)
        self.recall_check.setChecked(bool(state.get("enabled", False)))
        self.recall_check.blockSignals(False)
        self.update_memory_ui()

    def _toggle_proactive(self, checked: bool) -> None:
        if not self._ensure_profile_ready():
            return
        self._submit(self._profile_action(), "set_proactive", (bool(checked),), {}, self._on_save_result)

    def _toggle_recall(self, checked: bool) -> None:
        if not self._ensure_profile_ready():
            return
        token = self._begin_memory_action()

        def done(payload):
            if token != self._memory_action_seq:
                return
            if not payload or not payload.get("ok"):
                self._error("保存失败", payload)
                return
            value = payload.get("value") or {}
            apply_snapshot = getattr(self.host, "apply_memory_snapshot", None)
            if callable(apply_snapshot):
                apply_snapshot(value)
            else:
                self.host.memory_state = value
                self.host.refresh_memory()

        self._submit(self._profile_action(), "set_recall_enabled", (bool(checked),), {}, done)

    def _build_index(self) -> None:
        if not self._ensure_profile_ready():
            return
        state = normalize_memory_state(self.host.memory_state or {})
        if not state.get("enabled"):
            QMessageBox.information(self, "提示", "请先勾选启用长期回忆。")
            return
        if memory_live(state):
            QMessageBox.information(self, "提示", "索引正在建立中，请等待完成或先取消再重试。")
            return
        counts = state.get("counts") or {}
        action = self._profile_action()
        state_before = dict(state)
        if not self._confirm(
            action, "确认建立索引（可能计费）",
            f"将把当前个人记忆正本（{counts.get('items', 0)} 条，{counts.get('chunks', 0)} 个分片）"
            "以及建立期间新增的个人记忆发给所选向量化服务，并调用重排服务用于后续召回；可能产生费用。\n"
            "只处理本地个人记忆，不上传曲库，不发送密钥到日志。确定现在建立/重建吗？",
        ):
            self.update_memory_ui()
            return
        current_state = normalize_memory_state(self.host.memory_state or {})
        if (
            not current_state.get("enabled")
            or memory_live(current_state)
            or current_state != state_before
        ):
            self.host.set_status("档案已切换，请重新确认")
            self.update_memory_ui()
            return
        token = self._begin_memory_action()
        mark_pending = getattr(self.host, "mark_memory_build_pending", None)
        if callable(mark_pending):
            mark_pending()

        expected_kwargs = {"expected_profile_version": action.version} if action.version else {}

        def done(payload):
            if token != self._memory_action_seq:
                return
            if payload and payload.get("ok") and (payload.get("value") or {}).get("started"):
                self.memory_progress.setText("已开始后台建立索引，期间可以继续聊天。")
            elif payload and payload.get("ok"):
                self.memory_progress.setText(str((payload.get("value") or {}).get("message") or "索引任务状态未变化"))
            else:
                self._error("无法建立索引", payload)
            self.host.refresh_memory()

        self._submit(action, "start_build_index", (), expected_kwargs, done)

    def _cancel_index(self) -> None:
        if not self._ensure_profile_ready():
            return
        state = normalize_memory_state(self.host.memory_state or {})
        if not memory_live(state):
            self.host.set_status("当前没有正在进行的索引建立任务，无需取消。")
            return
        token = self._begin_memory_action()

        def done(payload):
            if token != self._memory_action_seq:
                return
            self.host.refresh_memory()

        self._submit(self._profile_action(), "cancel_build_index", (), {}, done)

    def _open_memory_list(self) -> None:
        from agentluo_lite.desktop.widgets import MemoryListDialog

        if not self._ensure_profile_ready():
            return
        existing = self.memory_dialog
        if existing is not None and isinstance(existing, MemoryListDialog) and existing.is_live():
            existing.show()
            existing.raise_()
            existing.activateWindow()
            return
        if existing is not None:
            existing.invalidate()
            existing.hide()
            self.memory_dialog = None
        profile_epoch = getattr(self.host, "profile_epoch", None)
        get_epoch: Any = None
        if profile_epoch is not None:
            def _get_epoch() -> Any:
                return getattr(self.host, "profile_epoch", None)

            get_epoch = _get_epoch

        def get_version() -> Any:
            return getattr(self.host, "applied_profile_version", "")

        status = getattr(self.host, "set_status", None)
        dialog = MemoryListDialog(
            self,
            call=self.host.call,
            profile_epoch=get_epoch,
            profile_version=get_version,
            profile_ready=self._profile_ready,
            status=status if callable(status) else None,
        )
        self.memory_dialog = dialog
        dialog.accepted.connect(self.host.refresh_memory)
        dialog.show()

    # ================================================================== 档案与备份
    def _open_call_records(self) -> None:
        if not self._ensure_profile_ready():
            return
        handler = getattr(self.host, "open_call_records", None)
        if callable(handler):
            handler()

    def _refresh_history(self) -> None:
        if not self._profile_ready():
            retry = getattr(self.host, "reload_profile", None)
            if callable(retry):
                retry()
            return
        if not self._ensure_profile_ready():
            return
        handler = getattr(self.host, "refresh_local_history", None)
        if callable(handler):
            handler()

    def _refresh_archive(self) -> None:
        boot = self.host.boot or {}
        profile = boot.get("profile") or {}
        paths = boot.get("paths") or {}
        available = bool(profile.get("import_available"))
        self.archive_info.setText(
            f"当前档案：{profile.get('version', '')}\n位置：{paths.get('profile', '')}\n"
            f"原项目导入入口：{'仍可用（档案为空）' if available else '已关闭（已导入/恢复过或已有个人数据）'}"
        )
        self.import_btn.setEnabled(available and self._profile_ready())

    # ================================================================== 程序运行与说明
    def refresh_cache(self) -> None:
        if not self._profile_ready():
            return
        self._cache_request_seq += 1
        request = self._cache_request_seq

        def done(payload):
            if request != self._cache_request_seq:
                return
            if not payload or not payload.get("ok"):
                self.cache_label.setText("无法统计朗读缓存，请稍后重试。")
                return
            size = int(payload.get("value") or 0)
            label = f"{size / 1024 / 1024:.2f} MB" if size >= 1024 * 1024 else f"{size / 1024:.1f} KB"
            self.cache_label.setText(f"当前朗读缓存占用：{label}")

        self._submit(self._profile_action(), "cache_size", (), {}, done)

    def _clear_cache(self) -> None:
        if not self._ensure_profile_ready():
            return
        action = self._profile_action()
        if not self._confirm(action, "清理朗读缓存", "清理后将无法重播这些回复，也不会自动重新合成。确定清理吗？不会删除原图、语音原件、头像、聊天与记忆正本。"):
            return

        def done(payload):
            self.refresh_cache()
            if not payload or not payload.get("ok"):
                self._error("清理朗读缓存失败", payload)
                return
            freed = int((payload.get("value") or {}).get("freed") or 0)
            failed = int((payload.get("value") or {}).get("failed") or 0)
            notice = f"有 {failed} 个文件无法删除，请稍后重试。" if failed else ""
            self._status(f"已清理朗读缓存 {freed / 1024 / 1024:.2f} MB。{notice}")

        self._submit(action, "clear_cache", (), {}, done)

    # ================================================================== 通用
    def refresh_from_host(self) -> None:
        self.refresh_models()
        self._refresh_preferences()
        self._refresh_behaviour()
        self.refresh_cache()
        self.update_profile_availability()

    def _status(self, text: str) -> None:
        self.host.set_status(text)

    def _error(self, title: str, payload: Any) -> None:
        error = str((payload or {}).get("error") or "未知错误")
        self.host.set_status(f"{title}：{error}")
        QMessageBox.warning(self, title, error)
