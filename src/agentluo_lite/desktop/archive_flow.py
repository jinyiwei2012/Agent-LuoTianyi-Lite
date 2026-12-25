from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable

from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QMessageBox,
)

from agentluo_lite.desktop.widgets import ArchiveChooseDialog

if TYPE_CHECKING:
    from .main_window import MainWindow

COUNT_LABELS = {
    "conversations": "旧消息", "media": "媒体记录", "dynamic_posts": "旧动态", "dynamic_comments": "旧评论",
    "memories": "记忆内容", "memory_objects": "记忆对象", "call_sessions": "通话记录", "chat_rounds": "旧轮次",
    "contexts": "上下文摘要", "files": "备份文件",
}


class ArchiveFlow:
    """在同一窗口中完成档案选择、预览确认、提交和结果反馈。"""

    def __init__(self, window: MainWindow) -> None:
        self.window = window
        self._epoch = window.profile_epoch
        self._version = window.applied_profile_version or None

    @staticmethod
    def _preview_text(preview: dict[str, Any]) -> str:
        kind = str(preview.get("kind") or "")
        lines: list[str] = []
        if kind == "upstream":
            lines.append("类型：原项目 v2 完整个人归档（scope=all）")
            lines.append(f"导出时间：{preview.get('exported_at') or '未知'}")
        else:
            lines.append("类型：AgentluoChat-Lite 整档备份")
            lines.append(f"备份时间：{preview.get('exported_at') or '未知'}")
        lines.append(f"来源：{preview.get('path', '')}")
        counts = preview.get("counts") or {}
        if counts:
            lines.append("内容数量：")
            for key, value in counts.items():
                lines.append(f"  · {COUNT_LABELS.get(key, key)}：{value}")
        if preview.get("media_missing"):
            lines.append(f"缺失媒体：{preview.get('media_missing')} 项（将保留占位，无法回放/预览）")
        warnings = preview.get("warnings") or []
        if warnings:
            lines.append("归档警告：")
            for warning in warnings[:8]:
                lines.append(f"  - {str(warning)[:160]}")
            if len(warnings) > 8:
                lines.append(f"  … 另有 {len(warnings) - 8} 条警告")
        return "\n".join(lines)

    def _do_preview(self, kind: str, path: str, on_previewed: Callable[[dict[str, Any]], None]) -> None:
        if not self.window.profile_current(self._epoch):
            return
        self.window.set_status("正在只读校验归档并生成预览…（不会调用模型）")

        def got(payload: dict[str, Any]) -> None:
            if not self.window.profile_current(self._epoch):
                return
            if not payload or not payload.get("ok"):
                self.window.set_status("归档预览失败：" + str((payload or {}).get("error") or ""))
                QMessageBox.warning(self.window, "归档预览失败", str((payload or {}).get("error") or "无法读取该归档"))
                return
            on_previewed(payload.get("value") or {})

        self.window.call("preview_archive", (kind, path), {}, got, expected_profile_version=self._version)

    def _choose_archive(self, title: str, *, allow_dir: bool = False) -> str:
        dialog = ArchiveChooseDialog(self.window, title, allow_dir=allow_dir)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return ""
        return dialog.path

    def import_upstream_flow(self) -> None:
        if self.window._quitting or not self.window._ready:
            return
        if not self.window._profile_ready:
            self.window.set_status("档案正在切换或载入失败，请先在设置中点击“重试载入档案”")
            return
        if not bool((self.window.boot.get("profile") or {}).get("import_available")):
            QMessageBox.information(self.window, "入口已关闭", "当前档案已有个人交互，或已经导入/恢复过档案，不能再导入原项目数据。")
            return
        path = self._choose_archive("选择原项目 v2 完整归档（ZIP 或已解压目录）", allow_dir=True)
        if not path:
            return
        self._do_preview("upstream", path, self._confirm_import_preview)

    def _confirm_import_preview(self, preview: dict[str, Any]) -> None:
        text = self._preview_text(preview) + (
            "\n\n导入会创建一份全新的本地档案并切换过去；旧消息、旧动态只读，旧帖已读且不重新触发回复；"
            "旧通话只保留只读记录；不调用模型，不消耗密钥额度。\n"
            "导入成功后原项目导入入口将关闭。确认导入吗？"
        )
        answer = QMessageBox.question(self.window, "确认导入原项目归档", text)
        if not self.window.profile_current(self._epoch):
            return
        if answer != QMessageBox.StandardButton.Yes:
            self.window.set_status("已取消导入。")
            return
        preview_id = str(preview.get("preview_id") or "")
        self.window.set_status("正在导入并校验归档…")

        def done(payload: dict[str, Any]) -> None:
            if payload and payload.get("ok"):
                value = payload.get("value") or {}
                self._completed(value, "导入完成", f"已导入到新档案：{value.get('profile_version', '')}。\n可在历史消息与动态中查看旧记录。")
            elif self.window.profile_current(self._epoch):
                self.window.set_status("导入失败：" + str((payload or {}).get("error") or ""))
                QMessageBox.warning(self.window, "导入失败", str((payload or {}).get("error") or "归档未导入，当前档案未改变"))

        self.window.call("commit_archive", (preview_id,), {}, done, expected_profile_version=self._version)

    def restore_lite_flow(self) -> None:
        if self.window._quitting or not self.window._ready:
            return
        if not self.window._profile_ready:
            self.window.set_status("档案正在切换或载入失败，请先在设置中点击“重试载入档案”")
            return
        path = self._choose_archive("选择 Lite 整档备份（ZIP）")
        if not path:
            return
        self._do_preview("lite", path, self._confirm_restore_preview)

    def _confirm_restore_preview(self, preview: dict[str, Any]) -> None:
        text = self._preview_text(preview) + (
            "\n\n恢复会用备份整档替换当前档案（聊天、记忆正本、动态与已读、头像、偏好与非敏感设置），不会合并；"
            "当前档案中晚于备份的内容不会出现在新档案里。即使在本机恢复，也要重新配置模型密钥和音色，"
            "按需重新授权朗读、主动发言和长期回忆，确认后重建索引。不会恢复朗读缓存。\n"
            "恢复失败会保留当前档案。确认整档替换吗？"
        )
        answer = QMessageBox.warning(
            self.window, "确认整档恢复", text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        )
        if not self.window.profile_current(self._epoch):
            return
        if answer != QMessageBox.StandardButton.Yes:
            self.window.set_status("已取消恢复。")
            return
        preview_id = str(preview.get("preview_id") or "")
        self.window.set_status("正在恢复整档备份…")

        def done(payload: dict[str, Any]) -> None:
            if payload and payload.get("ok"):
                value = payload.get("value") or {}
                self._completed(
                    value, "恢复完成",
                    f"已从备份恢复到新档案：{value.get('profile_version', '')}。\n请重新配置模型，按需授权并重建长期回忆索引。",
                )
            elif self.window.profile_current(self._epoch):
                self.window.set_status("恢复失败：" + str((payload or {}).get("error") or ""))
                QMessageBox.warning(self.window, "恢复失败", str((payload or {}).get("error") or "恢复未完成，当前档案未改变"))

        self.window.call(
            "commit_archive", (preview_id,), {"mode": "replace", "confirm_replace": True}, done,
            expected_profile_version=self._version,
        )

    def _completed(self, value: dict[str, Any], title: str, message: str) -> None:
        # 成功回执属于原档案，但它引发的 profile.changed 可能已经先到。
        if self.window._quitting:
            return
        if self.window.profile_current(self._epoch):
            self.window.reload_profile()
        elif self.window.profile_ready and self.window.applied_profile_version != value.get("profile_version"):
            return
        QMessageBox.information(self.window, title, message)

    def create_backup_flow(self) -> None:
        if self.window._quitting or not self.window._ready:
            return
        if not self.window._profile_ready:
            self.window.set_status("档案正在切换或载入失败，请先在设置中点击“重试载入档案”")
            return
        default_name = "agentluo-lite-backup.zip"
        path, _ = QFileDialog.getSaveFileName(self.window, "保存 Lite 整档备份", default_name, "Lite 备份 (*.zip)")
        if not path or not self.window.profile_current(self._epoch):
            return
        if not path.lower().endswith(".zip"):
            path += ".zip"
        self.window.set_status("正在创建整档备份（短暂暂停新交互，快照后即恢复）…")

        def done(payload: dict[str, Any]) -> None:
            if not self.window.profile_current(self._epoch):
                return
            if payload and payload.get("ok"):
                saved = str((payload.get("value") or {}).get("path") or path)
                self.window.set_status(f"整档备份已创建：{saved}")
                QMessageBox.information(self.window, "备份完成", f"整档备份已保存到：\n{saved}\n\n备份不包含密钥、朗读缓存、索引、日志与随包资源。")
            else:
                self.window.set_status("创建备份失败：" + str((payload or {}).get("error") or ""))
                QMessageBox.warning(self.window, "创建备份失败", str((payload or {}).get("error") or ""))

        self.window.call("backup", (path,), {}, done, expected_profile_version=self._version)
