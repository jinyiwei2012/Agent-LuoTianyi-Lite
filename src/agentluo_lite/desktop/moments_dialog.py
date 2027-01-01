"""单机动态列表、原帖和评论，以及发布编辑器。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy,
    QVBoxLayout, QWidget,
)

from agentluo_lite.desktop.styles import DIALOG_STYLE, PRIMARY_BUTTON_STYLE, TITLE_STYLE
from agentluo_lite.desktop.widgets import AvatarBadge, ImagePreviewDialog

if TYPE_CHECKING:
    from agentluo_lite.desktop.main_window import MainWindow


REPLY_STATUS = {
    "pending": "等待天依回应",
    "submitted": "回应结果尚未确认，不会自动重试",
    "replied": "天依已回复",
    "ignored": "天依选择不回应",
    "failed": "回应处理失败",
    "not_applicable": "无需回应",
}
MOMENT_STATUS = {
    "pending": "等待写入记忆",
    "written": "已写入记忆",
    "failed": "记忆写入失败",
    "not_applicable": "不写入记忆",
}


def _source_label(source_type: str) -> str:
    labels = {
        "citywalk": "城市漫步",
        "diary": "天依日记",
        "song_learned": "学会新歌",
        "system_notice": "系统通知",
        "post": "生活动态",
        "user_post": "生活动态",
    }
    return labels.get(source_type, source_type or "动态")


def _author(entry: dict) -> str:
    return entry.get("author_name") or {"agent": "天依", "system": "系统"}.get(entry.get("author_type"), "你")


def _time(entry: dict) -> str:
    raw = str(entry.get("created_at") or "-")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw[:16]
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")


def _label(text: str, style: str) -> QLabel:
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(text)
    label.setStyleSheet(style)
    return label


class CommentInput(QPlainTextEdit):
    send_requested = Signal()

    def keyPressEvent(self, event):
        is_enter = event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
        has_shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        if is_enter and not has_shift:
            self.send_requested.emit()
            return
        super().keyPressEvent(event)


class UnreadInbox(QPlainTextEdit):
    """独立于原帖分页，整批回应的正文都在视口中绘制过才确认。"""

    displayed = Signal(int, object)

    def __init__(self) -> None:
        super().__init__()
        self.setAccessibleName("天依的新回应")
        self.setReadOnly(True)
        self.setMaximumHeight(120)
        self._batch: tuple[int, list[str]] | None = None
        self._body_blocks: dict[int, str] = {}
        self._seen: set[str] = set()
        self.hide()

    def show_batch(self, token: int, entries: list[dict[str, Any]]) -> None:
        self._batch = None
        self._body_blocks.clear()
        keys = [entry["key"] for entry in entries]
        self._seen.intersection_update(keys)
        rows = []
        for entry in entries:
            if rows:
                rows.append("")
            source = entry.get("source_type", "")
            title = "天依的回复" if source == "comment" else _source_label(source)
            rows.append(f"{title} · {_time(entry)}")
            # 每一段对应一个 QTextBlock。正文可能跨行，标题和引用都不能代替正文。
            self._body_blocks[len(rows)] = entry["key"]
            content = entry["content"].strip()
            # 空或纯空白正文也必须保留一条可见正文行，避免该条永远无法计入已展示。
            parts = [content or "（无正文）"]
            if entry.get("post_content"):
                parts.append("原帖：" + entry["post_content"])
            if entry.get("parent_content"):
                parts.append("原评论：" + entry["parent_content"])
            rows.extend("\n".join(parts).splitlines())
        self.setPlainText("\n".join(rows))
        if entries:
            self._batch = token, keys
        self.setVisible(bool(entries))

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        if self._batch is None or not self.isVisible() or self.window().isMinimized():
            return
        block = self.firstVisibleBlock()
        while block.isValid():
            origin = self.blockBoundingGeometry(block).translated(self.contentOffset()).topLeft()
            if origin.y() > event.rect().bottom():
                break
            key = self._body_blocks.get(block.blockNumber())
            if key and block.layout().lineCount():
                line = block.layout().lineAt(0).naturalTextRect().translated(origin).toAlignedRect()
                if line.top() >= 0 and line.bottom() < self.viewport().height() and event.region().intersects(line):
                    self._seen.add(key)
            block = block.next()
        # 档案只保存一个已读时间，跳到最末条不能越过中间未展示的回应。
        token, seen_ids = self._batch
        if len(self._seen) == len(seen_ids):
            self._batch = None
            self._seen.clear()
            self.displayed.emit(token, seen_ids)


class ElidedLabel(QLabel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self._full_text = "-"
        self.setWordWrap(False)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

    def set_full_text(self, text: str):
        self._full_text = str(text or "-")
        self._update_elided_text()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_elided_text()

    def _update_elided_text(self):
        width = self.contentsRect().width()
        if width <= 0:
            self.setText(self._full_text)
            return
        self.setText(
            QFontMetrics(self.font()).elidedText(
                self._full_text,
                Qt.TextElideMode.ElideRight,
                width,
            )
        )


class PostSummary(QWidget):
    def __init__(self, post: dict, avatar: QLabel) -> None:
        super().__init__()
        row = QHBoxLayout(self)
        row.setContentsMargins(8, 8, 8, 8)
        row.setSpacing(10)
        row.addWidget(avatar)
        lines = QVBoxLayout()
        lines.setSpacing(4)
        lines.addWidget(_label(_author(post), "font-weight: 600; font-size: 16px; color: #1F3340;"))
        source = _source_label(post.get("source_type"))
        lines.addWidget(_label(f"{source} · {_time(post)}", "font-size: 12px; color: #526470;"))
        preview = ElidedLabel()
        preview.setStyleSheet("color: #304553; font-size: 14px;")
        preview.set_full_text(" ".join(str(post.get("content") or "").split()) or "[图片]")
        lines.addWidget(preview)
        row.addLayout(lines, 1)


class FeedCard(QFrame):
    """原帖和评论共用头像、作者、时间与可选取的正文。"""

    def __init__(self, entry: dict, avatar: QLabel, *, original: bool) -> None:
        super().__init__()
        self.setObjectName("dynamicPostCard" if original else "dynamicCommentCard")
        grid = QGridLayout(self)
        grid.setContentsMargins(10, 10, 10, 10)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(6)
        grid.addWidget(avatar, 0, 0, Qt.AlignmentFlag.AlignTop)
        author = _author(entry)
        if entry.get("parent_comment_id"):
            author = "↳ " + author
        name = _label(author, "font-weight: 600; font-size: 16px; color: #1F3340;")
        name.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        grid.addWidget(name, 0, 1)
        stamp = _label(_time(entry).replace(" ", "\n"), "font-size: 12px; color: #526470;")
        stamp.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(stamp, 0, 2)
        grid.setColumnStretch(1, 1)
        self.body = QVBoxLayout()
        grid.addLayout(self.body, 1, 1, 1, 2)
        self._text(str(entry.get("content") or "-"), "color: #1F3340; font-size: 14px;")
        notes = []
        if entry.get("source_type") == "diary":
            notes.append("私密日记 · 仅自己可读 · 不可评论")
        if entry.get("read_only"):
            notes.append("旧动态 · 已读 · 只读" if original else "旧评论 · 只读")
        elif entry.get("author_type") == "user":
            if entry.get("reply_status"):
                notes.append(REPLY_STATUS.get(entry["reply_status"], entry["reply_status"]))
            if original and entry.get("memory_status"):
                notes.append(MOMENT_STATUS.get(entry["memory_status"], entry["memory_status"]))
            if entry.get("reply_error"):
                notes.append(str(entry["reply_error"])[:120])
        if notes:
            self._text(" · ".join(notes), "color: #526470; font-size: 12px;")

    def _text(self, text: str, style: str) -> None:
        label = _label(text, style)
        label.setWordWrap(True)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.body.addWidget(label)


class MomentsDialog(QDialog):
    def __init__(self, host: "MainWindow") -> None:
        super().__init__(host)
        self.host = host
        self.setWindowTitle("动态")
        self.resize(920, 700)
        self._posts: list[dict[str, Any]] = []
        self._current_post_id: str | None = None
        self._request_seq = 0
        self._inbox_token = 0
        self._detail_seq = 0
        self._invalidated = False
        self._creation_epoch = host.profile_epoch
        self._creation_version = str(getattr(host, "applied_profile_version", "") or "")
        self._drafts: dict[str, str] = {}
        self._sending = False
        self._loading = False
        self._before: tuple[str, str] | None = None
        self.setStyleSheet(DIALOG_STYLE + """
            QListWidget, QScrollArea { background: #FFFFFF; border: 1px solid #DBE7F0; border-radius: 6px; padding: 4px; }
            QListWidget::item { border: none; padding: 0; margin: 3px; border-radius: 4px; }
            QListWidget::item:hover { background: #F2F8FC; }
            QListWidget::item:selected { background: #E6F4FC; }
            QWidget#feed { background: white; }
            QFrame#dynamicPostCard { background: #F2F8FC; border: none; border-radius: 6px; }
            QFrame#dynamicCommentCard { background: transparent; border: none; }
        """)
        self._build_editor()
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)
        top = QHBoxLayout()
        title = QLabel("动态")
        title.setStyleSheet(TITLE_STYLE)
        top.addWidget(title, 1)
        post_btn = QPushButton("发布动态")
        post_btn.setFixedSize(92, 38)
        post_btn.setStyleSheet(PRIMARY_BUTTON_STYLE + "QPushButton { padding: 6px 10px; }")
        post_btn.clicked.connect(self.editor.open)
        top.addWidget(post_btn)
        refresh = QPushButton("刷新")
        refresh.setFixedSize(65, 38)
        refresh.clicked.connect(self.reload)
        top.addWidget(refresh)
        root.addLayout(top)
        self.unread_label = _label("", "color: #A35C00;")
        self.unread_label.setWordWrap(True)
        self.unread_label.hide()
        root.addWidget(self.unread_label)
        self.inbox = UnreadInbox()
        self.inbox.displayed.connect(self._mark_displayed, Qt.ConnectionType.QueuedConnection)
        root.addWidget(self.inbox)
        body = QHBoxLayout()
        body.setSpacing(12)
        root.addLayout(body, 1)

        def panel(title: str, stretch: int) -> QVBoxLayout:
            widget = QWidget()
            layout = QVBoxLayout(widget)
            layout.addWidget(_label(title, "font-weight: 600; font-size: 14px; color: #1F3340; padding: 4px 0;"))
            body.addWidget(widget, stretch)
            return layout

        left = panel("动态列表", 5)
        self.post_list = QListWidget()
        self.post_list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.post_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.post_list.currentRowChanged.connect(self._on_select)
        self.post_list.verticalScrollBar().valueChanged.connect(self._scroll)
        left.addWidget(self.post_list, 1)
        right = panel("详情与评论", 6)
        self.detail = QScrollArea()
        self.detail.setWidgetResizable(True)
        self.detail.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        right.addWidget(self.detail, 1)
        self.comment_input = CommentInput()
        self.comment_input.setFixedHeight(84)
        self.comment_input.setPlaceholderText("给当前动态写一条评论...")
        self.comment_input.send_requested.connect(self._publish_comment)
        right.addWidget(self.comment_input)
        actions = QHBoxLayout()
        self.comment_status = _label("请选择一条动态", "color: #526470;")
        actions.addWidget(self.comment_status, 1)
        self.comment_btn = QPushButton("发送评论")
        self.comment_btn.setStyleSheet(PRIMARY_BUTTON_STYLE)
        self.comment_btn.clicked.connect(self._publish_comment)
        actions.addWidget(self.comment_btn)
        right.addLayout(actions)
        self._set_permission(False, "请选择一条动态")

    def _build_editor(self) -> None:
        self.editor = QDialog(self)
        self.editor.setWindowTitle("发一条动态")
        self.editor.resize(560, 420)
        self.editor.setStyleSheet(DIALOG_STYLE + """
            QPlainTextEdit { padding: 10px; }
            QPlainTextEdit:focus { padding: 9px; }
        """)
        layout = QVBoxLayout(self.editor)
        layout.setContentsMargins(16, 14, 16, 16)
        layout.setSpacing(14)
        header = QHBoxLayout()
        cancel = QPushButton("退出编辑")
        cancel.clicked.connect(self.editor.reject)
        header.addWidget(cancel)
        title = _label("发一条动态", "font-size: 18px; font-weight: 600; color: #1F3340;")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header.addWidget(title, 1)
        self.publish_btn = QPushButton("发布")
        self.publish_btn.setStyleSheet(PRIMARY_BUTTON_STYLE + "QPushButton { font-size: 16px; padding: 8px 10px; }")
        self.publish_btn.clicked.connect(self._publish_post)
        header.addWidget(self.publish_btn)
        layout.addLayout(header)
        self.new_post = QPlainTextEdit()
        self.new_post.setPlaceholderText("分享一点最近发生的事...")
        layout.addWidget(self.new_post, 1)
        layout.addWidget(_label("动态保存在当前本机档案中，天依可以回复。", "color: #526470; font-size: 13px;"))
        self.new_post.setFocus()

    def _avatar(self, entry: dict, size: int) -> AvatarBadge:
        badge = AvatarBadge(_author(entry), size=size, background="#66CCFF" if entry.get("author_type") == "system" else "transparent")
        if entry.get("author_type") == "agent":
            badge.set_image(str(self.host.resources / "gui/tianyi_icon.png"))
        elif entry.get("author_type") != "system":
            badge.set_image(str(self.host.avatar.get("path") or self.host.resources / "gui/user_icon.png"))
        return badge

    def _valid(self) -> bool:
        return (
            not self._invalidated
            and bool(self.host.profile_ready)
            and self.host.profile_epoch == self._creation_epoch
            and str(getattr(self.host, "applied_profile_version", "") or "") == self._creation_version
        )

    def invalidate(self) -> None:
        self.editor.reject()
        self._invalidated = True
        self._request_seq += 1
        self._detail_seq += 1

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self.host.ready or not self._valid():
            if self._invalidated:
                self.hide()
            return
        self.inbox.show_batch(0, [])
        self.unread_label.hide()
        self.reload()

    def _set_unread(self, unread: int) -> None:
        self.unread_label.setText(f"{unread} 条天依的新回应")
        self.unread_label.setVisible(unread > 0)

    def _mark_displayed(self, token: int, seen_ids: list[str]) -> None:
        if not self._valid() or token != self._inbox_token or not self.inbox.isVisible() or self.isMinimized():
            return

        def done(payload):
            if not self._valid() or token != self._inbox_token:
                return
            if not payload or not payload.get("ok"):
                self.unread_label.setText("未能更新已读位置，请点击刷新重试。")
                return
            self.host.refresh_moments_badge(payload)
            unread = int((payload.get("value") or {}).get("unread") or 0)
            self._set_unread(unread)
            if unread and self.isVisible():
                self.reload()

        self.host.call(
            "mark_read", (), {"seen_ids": seen_ids}, done, expected_profile_version=self._creation_version or None,
        )

    def reload(self) -> None:
        self._load_page(None)

    def _scroll(self, value: int) -> None:
        bar = self.post_list.verticalScrollBar()
        if not self._loading and self._before and value >= bar.maximum() - 30:
            self._load_page(self._before)

    def _load_page(self, before: tuple[str, str] | None) -> None:
        if not self._valid():
            return
        self._request_seq += 1
        token = self._request_seq
        if not before:
            self._inbox_token = token
        self._loading = True

        def got(payload):
            if token != self._request_seq or not self._valid():
                return
            if not payload or not payload.get("ok"):
                self._loading = False
                self.unread_label.setText("动态加载失败，请点击刷新重试。")
                self.unread_label.show()
                return
            value = payload.get("value") or {}
            posts = value.get("posts") or []
            self._before = (posts[-1]["created_at"], posts[-1]["id"]) if posts and value.get("has_more") else None
            self.post_list.blockSignals(True)
            if not before:
                self.post_list.clear()
                self._posts.clear()
            selected = 0
            for post in posts:
                if str(post["id"]) == self._current_post_id:
                    selected = len(self._posts)
                self._posts.append(post)
                item = QListWidgetItem()
                item.setSizeHint(QSize(0, 82))
                item.setData(Qt.ItemDataRole.UserRole, post["id"])
                item.setData(Qt.ItemDataRole.AccessibleTextRole, f"{_author(post)} {_time(post)} {post.get('content', '')}")
                self.post_list.addItem(item)
                self.post_list.setItemWidget(item, PostSummary(post, self._avatar(post, 34)))
            if not self._before:
                end = QListWidgetItem("已经到底了")
                end.setFlags(Qt.ItemFlag.NoItemFlags)
                end.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                end.setForeground(QColor("#9AA6B2"))
                end.setSizeHint(QSize(0, 32))
                self.post_list.addItem(end)
            self.post_list.blockSignals(False)
            self._loading = False
            if before:
                return
            self._set_unread(int(value.get("unread") or 0))
            self.inbox.show_batch(token, value.get("inbox") or [])
            if self._posts:
                self.post_list.setCurrentRow(selected)
            else:
                self._detail_seq += 1
                self._current_post_id = None
                self.detail.setWidget(_label("还没有动态，点击「发布动态」分享近况。", "background: white; color: #526470;"))
                self._set_permission(False, "请选择一条动态")

        limit = min(200, max(50, len(self._posts)))
        self.host.call("moments_list", (50, before) if before else (limit,), {"include_inbox": before is None}, got)

    def _set_permission(self, allowed: bool, text: str) -> None:
        self.comment_status.setText(text)
        self.comment_input.setEnabled(allowed)
        self.comment_btn.setEnabled(allowed and not self._sending)

    def _on_select(self, row: int) -> None:
        if not self._valid() or not 0 <= row < len(self._posts):
            return
        post_id = str(self._posts[row]["id"])
        if post_id != self._current_post_id:
            if self._current_post_id:
                self._drafts[self._current_post_id] = self.comment_input.toPlainText()
            self.comment_input.setPlainText(self._drafts.get(post_id, ""))
            self._current_post_id = post_id
            self.detail.setWidget(QWidget())
            self.detail.verticalScrollBar().setValue(0)
        self._set_permission(False, "正在加载…")
        self._detail_seq += 1
        token = self._detail_seq

        def got(payload):
            if token != self._detail_seq or not self._valid():
                return
            if not payload or not payload.get("ok"):
                self._set_permission(False, "读取详情失败，请刷新重试")
                return
            post = payload["value"]
            feed = QWidget()
            feed.setObjectName("feed")
            layout = QVBoxLayout(feed)
            layout.setContentsMargins(9, 9, 9, 9)
            layout.setSpacing(12)
            layout.setAlignment(Qt.AlignmentFlag.AlignTop)
            original = FeedCard(post, self._avatar(post, 36), original=True)
            layout.addWidget(original)
            for index, media_id in enumerate(post.get("image_refs") or [], start=1):
                btn = QPushButton(f"查看动态图片 {index}")
                btn.clicked.connect(lambda _=False, mid=str(media_id): self._open_moment_image(mid))
                original.body.addWidget(btn, 0, Qt.AlignmentFlag.AlignLeft)
            for comment in post.get("comments") or []:
                layout.addWidget(FeedCard(comment, self._avatar(comment, 30), original=False))
            scroll = self.detail.verticalScrollBar()
            position = scroll.value()
            self.detail.setWidget(feed)
            scroll.setValue(position)
            allowed = bool(post.get("allow_comment")) and post.get("source_type") != "diary" and post.get("status") == "published"
            self._set_permission(allowed, "可评论" if allowed else "当前动态不支持评论")

        self.host.call("moment_detail", (post_id,), {}, got)

    def _open_moment_image(self, media_id: str) -> None:
        if not self._valid():
            return

        def got(payload: dict[str, Any]) -> None:
            if not self._valid():
                return
            if payload and payload.get("ok"):
                record = payload.get("value") or {}
                if record.get("available") and record.get("path"):
                    ImagePreviewDialog(str(record["path"]), self).exec()
                else:
                    QMessageBox.information(self, "图片不可用", "这张动态图片的原件缺失，无法预览。")
            else:
                QMessageBox.warning(self, "读取图片失败", str((payload or {}).get("error") or ""))

        self.host.call("media_view", (media_id,), {}, got)

    def _publish_post(self) -> None:
        if not self._valid():
            self.host.set_status("档案正在切换或载入失败，请稍后再试")
            return
        raw_text = self.new_post.toPlainText()
        text = raw_text.strip()
        if not text:
            return

        if not self.publish_btn.isEnabled():
            return
        self.publish_btn.setEnabled(False)

        def done(payload):
            if not self._valid():
                return
            self.publish_btn.setEnabled(True)
            if payload and payload.get("ok"):
                if self.new_post.toPlainText() == raw_text:
                    self.new_post.clear()
                    self.editor.accept()
                self.reload()
            else:
                QMessageBox.warning(self, "发布失败", str((payload or {}).get("error") or ""))

        self.host.call("publish_post", (text,), {}, done)

    def _publish_comment(self) -> None:
        if not self._valid():
            self.host.set_status("档案正在切换或载入失败，请稍后再试")
            return
        if not self._current_post_id or self._sending or not self.comment_input.isEnabled():
            return
        raw_text = self.comment_input.toPlainText()
        text = raw_text.strip()
        if not text:
            return
        post_id = self._current_post_id
        self._sending = True
        self.comment_btn.setEnabled(False)

        def done(payload):
            if not self._valid():
                return
            self._sending = False
            self.comment_btn.setEnabled(self.comment_input.isEnabled())
            if payload and payload.get("ok"):
                if self._current_post_id == post_id:
                    if self.comment_input.toPlainText() == raw_text:
                        self.comment_input.clear()
                elif self._drafts.get(post_id) == raw_text:
                    self._drafts.pop(post_id)
                self.reload()
            else:
                QMessageBox.warning(self, "评论失败", str((payload or {}).get("error") or ""))

        self.host.call("comment", (post_id, text), {}, done)
