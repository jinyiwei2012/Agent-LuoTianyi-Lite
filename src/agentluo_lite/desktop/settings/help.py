from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtWidgets import (
    QVBoxLayout,
    QWidget,
)

from .layout import scroll

if TYPE_CHECKING:
    from agentluo_lite.desktop.settings_dialog import SettingsDialog


def build_help_tab(dialog: SettingsDialog) -> None:
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.setSpacing(14)
    topics = (
        ("首次使用", "首次启动可创建空白档案、导入原项目第 2 版完整包或恢复 Lite 备份。无需登录，未配置模型也能管理数据。"),
        ("模型和密钥", "在模型与朗读页选择百炼 OneKey 或详细配置。密钥由 Windows 加密保存在本机。更换服务地址不会带出旧密钥。保存不代表验证通过，验证会发出真实请求并可能计费。"),
        ("聊天与图片", "按回车发送，Shift + 回车换行。选图后立即发送图片，天依理解图片后再答复。\n\n新消息后通常等待约 1 秒。持续输入时会等到最后一次打字后约 10 秒，选图时最多等待约 60 秒。首段显示前，新输入可以取消尚未交付的生成。回复逐段显示，播报失败时保留文字并提示。"),
        ("朗读与点唱", "启用语音合成后，合成服务会收到台词与参考音频，可能计费。关闭自动朗读不影响点唱、触摸预制音和语音回放。歌曲来自随包曲库，缺少片段时无法演唱。"),
        ("动态、日记与托盘", (
            "动态约每 4 分钟检查一次。私密日记按北京时间 22 点、当天正式消息满 50 条时尝试生成，未写成仅次日启动或跨零点补试一次。日记不可评论。\n\n"
            "关闭窗口默认驻留托盘并静音，期间仍可能调用模型并计费。右击系统托盘里的天依图标，选择“退出程序”即可彻底退出。"
            "若希望关闭主窗口时直接退出，请在“设置 → 程序运行 → 关闭主窗口时”选择“退出程序”。"
        )),
        ("本机数据位置", "安装目录下的 data/current 指向当前档案。档案在 data/profiles，密钥在 data/secrets，索引在 data/indexes，缓存和日志分别在 data/cache 和 data/logs。\n\n程序不开启本地服务端口，不提供录音或实时通话。导入的旧通话可以只读查阅。"),
        ("数据发送范围", (
            "以下内容可能发送给各用途配置的模型服务，调用可能计费。\n\n"
            "聊天模型接收消息、偏好、近期对话和选入的记忆。功能模型按任务接收点歌请求、旧对话、画像、动态或评论等材料。\n\n"
            "图片理解服务接收所选图片。语音合成服务接收朗读台词，注册音色或使用旧版 Next 时还会收到随包参考音频。\n\n"
            "文本向量化服务接收查询和待建索引的记忆，可能包含旧对话。重排服务接收查询和候选记忆。\n\n"
            "导入、恢复、预览、查看旧记录和本地播放不调用模型。程序不自动学习、下载、采集外部数据或更新。"
        )),
    )
    for title, text in topics:
        dialog._section(layout, title, text)
    layout.addStretch(1)
    dialog.tabs.addTab(scroll(page), "使用说明")
