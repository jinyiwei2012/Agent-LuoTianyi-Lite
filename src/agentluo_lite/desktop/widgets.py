"""界面小部件：消息气泡、可点击图片、归档路径选择与记忆列表。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QIcon, QImageReader, QPixmap, QPixmapCache, QRegion
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMessageBox, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from agentluo_lite.desktop.styles import TOOL_BUTTON_STYLE

log = logging.getLogger(__name__)


def ui_time(view: dict[str, Any]) -> str:
    raw = str(view.get("local_time") or view.get("created_at") or "")
    if "T" in raw:
        raw = raw.split("T", 1)[1]
    return raw[:5]


def _display_pixmap(path: str, *, thumbnail: bool = False) -> QPixmap:
    # 消息和手机头像原件保留相机方向标记，仅在显示副本上应用方向变换。
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    if thumbnail:
        size = reader.size()
        if max(size.width(), size.height()) > 250:
            reader.setScaledSize(size.scaled(250, 250, Qt.AspectRatioMode.KeepAspectRatio))
    return QPixmap.fromImage(reader.read())


def avatar_pixmap(path: str, size: int) -> QPixmap:
    """头像原件有独立的档案路径，复用小尺寸副本，避免每条消息重复解码。"""
    if not path:
        return QPixmap()
    key = f"avatar:{size}:{path}"
    cached = QPixmapCache.find(key)
    if cached is not None:
        return cached
    pix = _display_pixmap(path, thumbnail=True)
    if not pix.isNull():
        side = min(pix.width(), pix.height())
        pix = pix.copy((pix.width() - side) // 2, (pix.height() - side) // 2, side, side)
        pix = pix.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        QPixmapCache.insert(key, pix)
    return pix


class ClickableImage(QLabel):
    clicked = Signal(str)

    def __init__(self, path: str, pixmap: QPixmap, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.path = path
        self.setPixmap(pixmap)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("点击查看原图")
        self.setStyleSheet("border: 1px solid #DBE7F0; border-radius: 8px; padding: 2px; background: #ffffff;")

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.path)
        super().mousePressEvent(event)


class ImagePreviewDialog(QDialog):
    def __init__(self, path: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("查看原图")
        self.resize(900, 680)
        layout = QVBoxLayout(self)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pix = _display_pixmap(path)
        label = QLabel()
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if pix.isNull():
            label.setText("无法显示这张图片")
        else:
            screen = self.screen()
            max_w = int(screen.availableGeometry().width() * 0.82) if screen else 1100
            max_h = int(screen.availableGeometry().height() * 0.78) if screen else 760
            if pix.width() > max_w or pix.height() > max_h:
                pix = pix.scaled(max_w, max_h, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            label.setPixmap(pix)
        scroll.setWidget(label)
        layout.addWidget(scroll, 1)
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        layout.addWidget(close, 0, Qt.AlignmentFlag.AlignRight)


class AvatarBadge(QLabel):
    def __init__(self, text: str, *, background: str, size: int = 34, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._text = text
        self._background = background
        self.setFixedSize(size, size)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setStyleSheet(
            f"background: {background}; color: #ffffff; border-radius: {self.width() // 2}px; font-weight: 600; font-size: 13px;"
        )

    def set_image(self, path: str) -> None:
        pix = avatar_pixmap(path, self.width())
        if pix.isNull():
            self.setPixmap(QPixmap())
            self.setText(self._text)
            return
        self.setPixmap(pix)
        self.setStyleSheet(f"border-radius: {self.width() // 2}px; background: {self._background};")
        self.setMask(QRegion(self.rect(), QRegion.RegionType.Ellipse))


class MessageBubble(QWidget):
    image_clicked = Signal(str)
    voice_play = Signal(str, str)

    def __init__(self, view: dict[str, Any], *, user_avatar: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.message_id = str(view.get("id") or "")
        self.role = str(view.get("role") or "assistant")
        self._outer = QHBoxLayout(self)
        self._outer.setContentsMargins(10, 5, 10, 5)
        self._outer.setSpacing(6)
        self._avatar = AvatarBadge("你", background="#DBE7F0", parent=self)
        self._avatar.hide()
        self._bubble = QFrame()
        self._bubble.setObjectName("bubble")
        self._bubble.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        self._body = QVBoxLayout(self._bubble)
        self._body.setContentsMargins(10, 8, 10, 8)
        self._body.setSpacing(4)
        user = self.role == "user"
        self._background = "#FFFFFF" if user else "#66CCFF"
        self._foreground = "#1F3340" if user else "#FFFFFF"
        self._bubble.setStyleSheet(
            f"#bubble {{ background: {self._background}; border: none; border-radius: 8px; }}"
            f"#bubble QLabel {{ background: transparent; color: {self._foreground}; font-size: 16px; }}"
        )
        self.play = QPushButton(self)
        self.play.setFixedSize(24, 24)
        self.play.setIconSize(QSize(24, 24))
        self.play.setCursor(Qt.CursorShape.PointingHandCursor)
        self.play.setStyleSheet(TOOL_BUTTON_STYLE)
        self.play.clicked.connect(lambda: self.voice_play.emit(self._voice_path, self.message_id))
        self._voice_path = ""
        self.set_playing(False)
        if user:
            self._outer.addStretch(1)
            self._outer.addWidget(self.play)
            self._outer.addWidget(self._bubble)
            self._outer.addWidget(self._avatar, 0, Qt.AlignmentFlag.AlignTop)
            self.set_user_avatar(user_avatar)
        else:
            self._outer.addWidget(self._bubble)
            self._outer.addWidget(self.play)
            self._outer.addStretch(1)
        self.update_view(view)

    def set_playing(self, playing: bool) -> None:
        label = "停止回放" if playing else "回放语音"
        self.play.setAccessibleName(label)
        self.play.setToolTip(label)
        self.play.setIcon(QIcon("gui:stop_agent_msg.png" if playing else "gui:play_agent_msg.png"))

    def set_user_avatar(self, path: str) -> None:
        if self.role == "user":
            self._avatar.set_image(path)
            self._avatar.setVisible(bool(path))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._fit_bubble()

    def _fit_bubble(self) -> None:
        limit = max(120, int(self.width() * 0.6))
        width = 50
        for label in self._bubble.findChildren(QLabel):
            # 已显示的气泡重建内容时，Qt 默认延迟显示新标签，隐藏项不参与换行高度计算。
            label.show()
            label.ensurePolished()
            if label.text():
                fm = label.fontMetrics()
                width = max(width, max(fm.horizontalAdvance(line) for line in label.text().split("\n")) + 23)
            else:
                width = max(width, label.sizeHint().width() + 20)
        self._bubble.setFixedWidth(min(limit, width))
        self._body.invalidate()
        height = self._body.totalHeightForWidth(self._bubble.width())
        self.setFixedHeight(max(36, height, self._body.minimumSize().height()) + 10)

    def _clear(self) -> None:
        while self._body.count():
            item = self._body.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
            elif item.layout() is not None:
                self._clear_layout(item.layout())

    @staticmethod
    def _clear_layout(layout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
            elif item.layout() is not None:
                MessageBubble._clear_layout(item.layout())

    def update_view(self, view: dict[str, Any]) -> None:
        self._clear()
        self._voice_path = ""
        self.play.hide()
        self.setToolTip(ui_time(view))
        kind = str(view.get("kind") or "text")
        content = str(view.get("content") or "")
        meta = view.get("meta") if isinstance(view.get("meta"), dict) else {}
        media = view.get("media") if isinstance(view.get("media"), dict) else None
        if kind == "image":
            self._add_media_image(media, content)
        elif kind == "voice" or (media and media.get("kind") == "audio" and kind != "sing"):
            self._add_voice(content, media)
        elif view.get("replay_path"):
            self._add_voice(content, {"available": True, "path": view["replay_path"], "id": view["id"]})
        else:
            text_label = QLabel(content)
            text_label.setWordWrap(True)
            text_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            text_label.setTextFormat(Qt.TextFormat.PlainText)
            self._body.addWidget(text_label)
            if media and media.get("kind") == "image":
                self._add_media_image(media, "")
        badge_parts: list[str] = []
        if meta.get("no_reply"):
            badge_parts.append("本批没有可回复的内容（未生成回复）")
        if meta.get("unanswered"):
            badge_parts.append("未获答复（已中断）")
        if kind == "image":
            if meta.get("image_status") == "failed":
                badge_parts.append("图片未能识别" + (f"：{meta.get('image_error')}" if meta.get("image_error") else ""))
            elif meta.get("image_status") == "pending":
                badge_parts.append("图片识别中…")
        if view.get("read_only"):
            badge_parts.append("只读旧记录")
        if badge_parts:
            badges = QLabel(" · ".join(badge_parts))
            badges.setWordWrap(True)
            badges.setStyleSheet("font-size: 12px; color: #304553;")
            self._body.addWidget(badges)
        self._fit_bubble()

    def _add_media_image(self, media: dict[str, Any] | None, fallback_text: str) -> None:
        if not media or not media.get("available"):
            label = QLabel("[图片原件缺失，无法预览]")
            label.setStyleSheet("color: #526470; font-size: 13px;")
            self._body.addWidget(label)
            return
        path = str(media.get("path") or "")
        pix = _display_pixmap(path, thumbnail=True)
        if pix.isNull():
            label = QLabel("[图片]（当前无法预览）")
            label.setStyleSheet("color: #526470; font-size: 13px;")
            self._body.addWidget(label)
            return
        pix = pix.scaled(250, 250, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        img = ClickableImage(path, pix)
        img.clicked.connect(self.image_clicked.emit)
        row = QHBoxLayout()
        row.addWidget(img)
        row.addStretch(1)
        self._body.addLayout(row)

    def _add_voice(self, content: str, media: dict[str, Any] | None) -> None:
        label = QLabel(content or "[语音消息]")
        label.setWordWrap(True)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        label.setTextFormat(Qt.TextFormat.PlainText)
        self._body.addWidget(label)
        if media and media.get("available") and media.get("path"):
            self._voice_path = str(media["path"])
            self.play.show()
        else:
            missing = QLabel("语音原件缺失，无法回放")
            missing.setStyleSheet("color: #526470; font-size: 12px;")
            self._body.addWidget(missing)


class HistoryList(QScrollArea):
    load_older = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setObjectName("historyScroll")
        self._container = QWidget()
        self._container.setObjectName("historyContainer")
        self._layout = QVBoxLayout(self._container)
        self._layout.setContentsMargins(10, 8, 10, 8)
        self._layout.setSpacing(0)
        self._older_btn = QPushButton("加载更早消息")
        self._older_btn.clicked.connect(self.load_older.emit)
        self._older_btn.setVisible(False)
        self._layout.addWidget(self._older_btn, 0, Qt.AlignmentFlag.AlignHCenter)
        self._layout.addStretch(1)
        self.setWidget(self._container)
        self._widgets: dict[str, MessageBubble] = {}
        self._views: dict[str, dict[str, Any]] = {}
        self._order: list[str] = []
        self._user_avatar = ""
        self._stick_bottom = True
        self.verticalScrollBar().valueChanged.connect(self._on_scroll_value)

    def _on_scroll_value(self, value: int) -> None:
        bar = self.verticalScrollBar()
        self._stick_bottom = value >= int(bar.maximum()) - 2

    def set_user_avatar(self, path: str) -> None:
        self._user_avatar = path
        for bubble in self._widgets.values():
            bubble.set_user_avatar(path)

    def views(self) -> list[dict[str, Any]]:
        """当前界面顺序的历史视图副本（供快照合并计算）。"""
        return [dict(self._views[mid]) for mid in self._order if mid in self._views]

    def count(self) -> int:
        return len(self._order)

    def _remove_bubble(self, bubble: MessageBubble) -> None:
        self._layout.removeWidget(bubble)
        bubble.setParent(None)
        bubble.deleteLater()

    def _clear_all(self) -> None:
        for bubble in list(self._widgets.values()):
            self._remove_bubble(bubble)
        self._widgets.clear()
        self._views.clear()
        self._order.clear()

    def reset(self, views: list[dict[str, Any]], *, has_more: bool) -> None:
        self._clear_all()
        self._older_btn.setVisible(bool(has_more))
        self._stick_bottom = True
        for view in views:
            mid = str(view.get("id") or "")
            if not mid:
                continue
            bubble = self._insert(view)
            self._widgets[mid] = bubble
            self._views[mid] = dict(view)
            self._order.append(mid)
        self._scroll_to_bottom()

    def _insert(self, view: dict[str, Any], index: int | None = None) -> MessageBubble:
        bubble = MessageBubble(view, user_avatar=self._user_avatar)
        bubble.image_clicked.connect(self._open_image)
        bubble.voice_play.connect(self.voice_requested)
        target = self._layout.count() - 1 if index is None else max(1, min(index, self._layout.count() - 1))
        self._layout.insertWidget(target, bubble)
        return bubble

    def _move_bubble(self, bubble: MessageBubble, target_index: int) -> None:
        current_index = self._layout.indexOf(bubble)
        target = max(1, min(target_index, self._layout.count() - 1))
        if current_index == target:
            return
        self._layout.removeWidget(bubble)
        self._layout.insertWidget(target, bubble)

    def upsert(self, view: dict[str, Any], *, scroll: bool = True) -> None:
        mid = str(view.get("id") or "")
        if not mid:
            return
        if mid in self._widgets:
            if self._views.get(mid) != view:
                self._widgets[mid].update_view(view)
        else:
            self._widgets[mid] = self._insert(view)
            self._order.append(mid)
        self._views[mid] = dict(view)
        if scroll:
            self._stick_bottom = True
            self._scroll_to_bottom()

    def apply_snapshot(
        self,
        views: list[dict[str, Any]],
        *,
        has_more: bool,
        keep_anchor: bool = False,
    ) -> None:
        """以新快照更新历史列表：复用已有气泡，按需更新内容并保持滚动位置。"""
        bar = self.verticalScrollBar()
        old_value = int(bar.value())
        old_max = int(bar.maximum())
        at_bottom = self._stick_bottom or old_value >= old_max - 2
        unique: list[dict[str, Any]] = []
        seen: set[str] = set()
        for view in views:
            mid = str(view.get("id") or "")
            if not mid or mid in seen:
                continue
            seen.add(mid)
            unique.append(view)
        for mid in list(self._order):
            if mid not in seen:
                bubble = self._widgets.pop(mid, None)
                self._views.pop(mid, None)
                if bubble is not None:
                    self._remove_bubble(bubble)
        new_order: list[str] = []
        for index, view in enumerate(unique):
            mid = str(view.get("id") or "")
            bubble = self._widgets.get(mid)
            if bubble is None:
                bubble = self._insert(view, index + 1)
                self._widgets[mid] = bubble
            else:
                if self._views.get(mid) != view:
                    bubble.update_view(view)
                self._move_bubble(bubble, index + 1)
            self._views[mid] = dict(view)
            new_order.append(mid)
        self._order = new_order
        self._older_btn.setVisible(bool(has_more))
        from PySide6.QtCore import QTimer

        def restore(pass_index: int = 0) -> None:
            maximum = int(bar.maximum())
            if keep_anchor:
                bar.setValue(max(0, min(maximum, old_value + (maximum - old_max))))
            elif at_bottom:
                bar.setValue(maximum)
            else:
                bar.setValue(max(0, min(maximum, old_value)))
            if pass_index == 0:
                QTimer.singleShot(0, lambda: restore(1))

        QTimer.singleShot(0, restore)

    def view_of(self, message_id: Any) -> dict[str, Any] | None:
        return self._views.get(str(message_id or ""))

    def _open_image(self, path: str) -> None:
        ImagePreviewDialog(path, self.window()).exec()

    def set_playing(self, mid: str, playing: bool) -> None:
        if mid in self._widgets:
            self._widgets[mid].set_playing(playing)

    def voice_requested(self, path: str, media_id: str) -> None:
        handler = getattr(self.window(), "play_local_voice", None)
        if callable(handler):
            handler(path, media_id)

    def _scroll_to_bottom(self) -> None:
        bar = self.verticalScrollBar()
        from PySide6.QtCore import QTimer

        def stick(pass_index: int = 0) -> None:
            bar.setValue(bar.maximum())
            if pass_index == 0:
                QTimer.singleShot(0, lambda: stick(1))

        QTimer.singleShot(0, stick)


class ArchiveChooseDialog(QDialog):
    def __init__(self, parent: QWidget | None, title: str, *, allow_dir: bool = False) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(620, 150)
        self.path = ""
        layout = QVBoxLayout(self)
        hint = QLabel("请选择归档文件" + ("（ZIP）或已解压的同结构目录" if allow_dir else "（ZIP）") + "：")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        row = QHBoxLayout()
        self.edit = QLineEdit()
        self.edit.setPlaceholderText("归档路径…")
        row.addWidget(self.edit, 1)
        zip_btn = QPushButton("选择 ZIP…")
        zip_btn.clicked.connect(self._browse_zip)
        row.addWidget(zip_btn)
        if allow_dir:
            dir_btn = QPushButton("选择目录…")
            dir_btn.clicked.connect(self._browse_dir)
            row.addWidget(dir_btn)
        layout.addLayout(row)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        ok = QPushButton("确定")
        ok.setDefault(True)
        ok.clicked.connect(self._accept)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(ok)
        buttons.addWidget(cancel)
        layout.addLayout(buttons)

    def _browse_zip(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "选择 ZIP 归档", "", "ZIP 归档 (*.zip);;所有文件 (*)")
        if path:
            self.edit.setText(path)

    def _browse_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择归档目录")
        if path:
            self.edit.setText(path)

    def _accept(self) -> None:
        value = self.edit.text().strip()
        if not value:
            QMessageBox.information(self, "提示", "请先选择归档路径。")
            return
        if not Path(value).exists():
            QMessageBox.warning(self, "路径不存在", "所选的归档文件或目录不存在。")
            return
        self.path = value
        self.accept()


class MemoryListDialog(QDialog):
    def __init__(
        self,
        parent: QWidget,
        *,
        call: Callable[..., None],
        profile_epoch: Callable[[], Any] | None = None,
        profile_version: Callable[[], Any] | None = None,
        profile_ready: Callable[[], bool] | None = None,
        status: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._call = call
        self._profile_epoch = profile_epoch
        self._profile_version = profile_version
        self._profile_ready = profile_ready
        self._status = status
        self._creation_epoch = profile_epoch() if profile_epoch is not None else None
        self._creation_version = str(profile_version() or "") if profile_version is not None else ""
        self._invalidated = False
        self._query_seq = 0
        self._mutation_seq = 0
        self.setWindowTitle("长期记忆列表")
        self.resize(760, 560)
        layout = QVBoxLayout(self)
        self.info = QLabel("正在读取…")
        self.info.setWordWrap(True)
        layout.addWidget(self.info)
        self.list = QListWidget()
        layout.addWidget(self.list, 1)
        row = QHBoxLayout()
        refresh = QPushButton("刷新")
        refresh.clicked.connect(self.reload)
        delete = QPushButton("删除选中记忆")
        delete.clicked.connect(self._delete)
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        row.addWidget(refresh)
        row.addWidget(delete)
        row.addStretch(1)
        row.addWidget(close)
        layout.addLayout(row)
        self._items: list[dict[str, Any]] = []
        self.reload()

    def _ready(self) -> bool:
        if self._profile_ready is None:
            return True
        return bool(self._profile_ready())

    def _lifetime_epoch_ok(self) -> bool:
        if self._profile_epoch is None:
            return True
        return self._profile_epoch() == self._creation_epoch

    def _lifetime_version_ok(self) -> bool:
        if self._profile_version is None:
            return True
        return str(self._profile_version() or "") == self._creation_version

    def is_live(self) -> bool:
        return (
            not self._invalidated
            and self._ready()
            and self._lifetime_epoch_ok()
            and self._lifetime_version_ok()
        )

    def _epoch(self) -> Any:
        return self._profile_epoch() if self._profile_epoch is not None else None

    def invalidate(self) -> None:
        self._invalidated = True
        self._query_seq += 1
        self._mutation_seq += 1

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self.is_live():
            self.hide()

    def hideEvent(self, event) -> None:  # noqa: N802
        self.invalidate()
        super().hideEvent(event)

    def reload(self) -> None:
        self._query_seq += 1
        token = self._query_seq
        if not self.is_live():
            self.info.setText("档案已切换，请重新打开记忆列表")
            return

        def done(payload: dict[str, Any] | None) -> None:
            if token != self._query_seq or not self.is_live():
                return
            self._on_loaded(payload)

        self._call("memory_list", (), {}, done)

    def _on_loaded(self, payload: dict[str, Any] | None) -> None:
        if not payload or not payload.get("ok"):
            self.info.setText("读取失败：" + str((payload or {}).get("error") or ""))
            return
        value = payload.get("value") or {}
        self._items = list(value.get("items") or [])
        self.list.clear()
        for item in self._items:
            kind = item.get("kind") or ""
            local = item.get("local_time") or ""
            text = str(item.get("content") or "")
            snippet = text if len(text) <= 70 else text[:70] + "…"
            entry = QListWidgetItem(f"[{kind}] {local}  {snippet}")
            entry.setData(Qt.ItemDataRole.UserRole, item.get("id"))
            entry.setToolTip(text[:500])
            self.list.addItem(entry)
        status = value.get("status") or {}
        self.info.setText(
            f"共 {len(self._items)} 条记忆正本；索引状态：{status.get('state', '')}。"
            "删除会同时清理正本和已建立的向量索引。"
        )

    def _delete(self) -> None:
        if not self.is_live():
            message = "档案已切换，请重新确认"
            if self._status is not None:
                self._status(message)
            self.info.setText(message)
            return
        current = self.list.currentItem()
        if current is None:
            QMessageBox.information(self, "提示", "请先选中一条记忆。")
            return
        mid = current.data(Qt.ItemDataRole.UserRole)
        if not mid:
            return
        answer = QMessageBox.question(self, "删除记忆", "确定删除选中的记忆吗？该操作会从正本和索引中移除。")
        if answer != QMessageBox.StandardButton.Yes:
            return
        if not self.is_live():
            message = "档案已切换，请重新确认"
            if self._status is not None:
                self._status(message)
            self.info.setText(message)
            return
        self._mutation_seq += 1
        token = self._mutation_seq
        expected_version = self._creation_version or None
        if expected_version is None:
            message = "档案版本未知，请重新打开记忆列表后再删除"
            if self._status is not None:
                self._status(message)
            self.info.setText(message)
            return

        def done(payload: dict[str, Any] | None) -> None:
            if token != self._mutation_seq or not self.is_live():
                return
            self._on_deleted(payload)

        self._call(
            "delete_memory", (mid,), {}, done,
            expected_profile_version=expected_version,
        )

    def _on_deleted(self, payload: dict[str, Any] | None) -> None:
        if payload and payload.get("ok"):
            self.reload()
        else:
            QMessageBox.warning(self, "删除失败", str((payload or {}).get("error") or ""))
