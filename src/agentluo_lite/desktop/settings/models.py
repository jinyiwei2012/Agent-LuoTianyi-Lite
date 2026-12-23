from __future__ import annotations

from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from agentluo_lite.desktop.styles import PRIMARY_BUTTON_STYLE
from agentluo_lite.infrastructure.models.registry import PURPOSES, purpose_spec

from .layout import scroll

if TYPE_CHECKING:
    from agentluo_lite.desktop.settings_dialog import SettingsDialog


def build_models_tab(dialog: SettingsDialog) -> None:
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.setSpacing(14)
    mode = dialog._section(layout, "配置模式", (
        "OneKey 使用阿里云百炼北京地域的默认模型。详细配置可分别设置六种用途。切换模式不会保存或覆盖配置。\n\n"
        "聊天和功能模型接收消息与选入的记忆，图片理解接收图片，语音合成接收台词与参考音频，向量化和重排接收记忆与查询。\n\n"
        "保存只记录配置。验证会向所选服务发出真实请求，可能计费。失败时不会自动更换服务或密钥。"
    ))
    choices = QHBoxLayout()
    choices.setSpacing(32)
    dialog.one_mode = QRadioButton("OneKey（百炼一键配置）")
    dialog.detail_mode = QRadioButton("详细配置")
    choices.addWidget(dialog.one_mode)
    choices.addWidget(dialog.detail_mode)
    choices.addStretch(1)
    mode.addLayout(choices)

    dialog.one_panel = QWidget()
    one_layout = QVBoxLayout(dialog.one_panel)
    one_layout.setContentsMargins(0, 0, 0, 0)
    one = dialog._section(one_layout, "百炼一键配置", (
        "填写阿里云百炼北京地域的 API Key（服务密钥）。密钥加密保存在本机，保存后不回显。使用语音合成还需填写业务空间编号。\n\n"
        "保存会覆盖六种用途的服务地址和模型名，共用这一把密钥，并清空原有验证状态。切换到详细配置可逐项验证。"
    ))
    form = QFormLayout()
    form.setSpacing(12)
    dialog.one_key = QLineEdit()
    dialog.one_key.setEchoMode(QLineEdit.EchoMode.Password)
    dialog.one_key.setPlaceholderText("输入百炼 API Key")
    form.addRow("API Key", dialog.one_key)
    dialog.one_workspace = QLineEdit()
    dialog.one_workspace.setPlaceholderText("选填，语音合成需要")
    form.addRow("业务空间编号", dialog.one_workspace)
    one.addLayout(form)
    save_one = QPushButton("保存一键配置")
    save_one.setStyleSheet(PRIMARY_BUTTON_STYLE)
    save_one.clicked.connect(dialog._save_one_key)
    actions = QHBoxLayout()
    dialog.one_status = QLabel()
    dialog.one_status.setObjectName("hintLabel")
    actions.addWidget(dialog.one_status, 1)
    actions.addWidget(save_one)
    one.addLayout(actions)
    layout.addWidget(dialog.one_panel)

    dialog.detail_panel = QWidget()
    details = QVBoxLayout(dialog.detail_panel)
    details.setContentsMargins(0, 0, 0, 0)
    details.setSpacing(14)
    layout.addWidget(dialog.detail_panel)
    dialog.one_mode.toggled.connect(dialog.one_panel.setVisible)
    dialog.detail_mode.toggled.connect(dialog.detail_panel.setVisible)
    dialog.detail_panel.hide()
    dialog.one_mode.setChecked(True)
    dialog._model_rows: dict[str, dict[str, Any]] = {}
    for purpose in PURPOSES:
        spec = purpose_spec(purpose)
        description = spec.usage + "\n\n" + (
            "支持 HTTP 或 HTTPS 的 OpenAI 兼容服务地址。" if spec.base_url_editable
            else "只能选择已适配的服务商，保存时自动生成服务地址。"
        )
        if spec.requires_workspace_id:
            description += "请填写百炼业务空间编号。"
        description += "已保存的密钥不会回显，留空沿用原密钥。验证使用已保存的配置，可能计费。"
        box = dialog._section(details, spec.label.split("（")[0], description)
        grid = QGridLayout()
        grid.setSpacing(10)
        grid.setColumnStretch(1, 3)
        grid.setColumnStretch(5, 2)
        box.addLayout(grid)
        grid.addWidget(QLabel("模型"), 1, 4)
        model = QLineEdit()
        grid.addWidget(model, 1, 5)
        base = QLineEdit()
        provider_combo: QComboBox | None = None
        if spec.base_url_editable:
            base.setPlaceholderText("https://…")
            grid.addWidget(QLabel("服务地址"), 1, 0)
            grid.addWidget(base, 1, 1, 1, 3)
            next_row = 2
        else:
            provider_combo = QComboBox()
            grid.addWidget(QLabel("服务商"), 1, 0)
            grid.addWidget(provider_combo, 1, 1, 1, 3)
            base.setReadOnly(True)
            base.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            base.setStyleSheet("background: #EDF2F6; color: #526470;")
            base.setPlaceholderText(
                "保存时由业务空间编号生成" if spec.requires_workspace_id else "由已适配服务决定（保存时生效）"
            )
            grid.addWidget(QLabel("服务地址"), 2, 0)
            grid.addWidget(base, 2, 1, 1, 5)
            next_row = 3
        if spec.requires_workspace_id:
            dialog.tts_workspace = QLineEdit()
            grid.addWidget(QLabel("业务空间编号"), next_row, 0)
            grid.addWidget(dialog.tts_workspace, next_row, 1, 1, 5)
            next_row += 1
        grid.addWidget(QLabel("API Key"), next_row, 0)
        key = QLineEdit()
        key.setEchoMode(QLineEdit.EchoMode.Password)
        grid.addWidget(key, next_row, 1, 1, 5)
        status = QLabel("…")
        status.setWordWrap(True)
        status.setTextFormat(Qt.TextFormat.PlainText)
        row: dict[str, Any] = {"base": base, "model": model, "key": key, "status": status}
        if provider_combo is not None:
            row["provider"] = provider_combo
        next_row += 1
        if purpose == "embedding":
            grid.addWidget(QLabel("向量维度"), next_row, 0)
            extra_widget = QSpinBox()
            extra_widget.setRange(64, 4096)
            extra_widget.setValue(1024)
            grid.addWidget(extra_widget, next_row, 1)
            row["dimensions"] = extra_widget
            next_row += 1
        save_btn = QPushButton("保存")
        save_btn.clicked.connect(lambda _=False, p=purpose: dialog._save_model(p))
        verify_btn = QPushButton("验证（可能计费）")
        verify_btn.clicked.connect(lambda _=False, p=purpose: dialog._verify_model(p))
        clear_btn = QPushButton("清除密钥")
        clear_btn.clicked.connect(lambda _=False, p=purpose: dialog._clear_model_key(p))
        btn_row = QHBoxLayout()
        btn_row.addWidget(status, 1)
        btn_row.addWidget(clear_btn)
        btn_row.addWidget(save_btn)
        btn_row.addWidget(verify_btn)
        box.addLayout(btn_row)
        dialog._model_rows[purpose] = row

    voice = dialog._section(layout, "朗读与音量", (
        "自动朗读需要启用语音合成。首次开启时会请你确认上传授权。\n\n"
        "Flash 首次使用或更换密钥、业务空间时会上传活泼独白注册云端音色，之后按台词流式播放。旧版 Next 每次上传参考音频。验证与朗读均可能计费。"
        "合成音频保存在本机，可在「程序运行」页清理。关闭自动朗读不影响点唱和手动回放。"
    ))
    dialog.tts_consent = QCheckBox("允许上传台词、参考音频及注册百炼音色")
    dialog.auto_read = QCheckBox("自动朗读文字回复")
    voice.addWidget(dialog.tts_consent)
    voice.addWidget(dialog.auto_read)
    vform = QHBoxLayout()
    vform.setSpacing(16)
    vform.addWidget(QLabel("音量"))
    dialog.volume = QSlider(Qt.Orientation.Horizontal)
    dialog.volume.setRange(0, 100)
    vform.addWidget(dialog.volume, 1)
    dialog.volume_label = QLabel("80%")
    vform.addWidget(dialog.volume_label)
    voice.addLayout(vform)
    layout.addStretch(1)
    dialog.tabs.addTab(scroll(page), "模型与朗读")
    dialog.auto_read.toggled.connect(dialog._toggle_auto_read)
    dialog.tts_consent.toggled.connect(dialog._toggle_tts_consent)
    dialog.volume.valueChanged.connect(dialog._volume_moving)
    dialog.volume.sliderReleased.connect(dialog._volume_save)
