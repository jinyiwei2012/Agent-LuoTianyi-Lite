"""模型回复与消息元数据的共享文本解析。"""

from __future__ import annotations

import json
import re
from typing import Any

# 模型上下文的工作文本预算。原项目只读原文不受这两个长度限制。
PROFILE_LIMIT = 200
SUMMARY_INPUT_LIMIT = 8000

_FENCE_START = re.compile(r"^```[a-zA-Z]*\s*")
_FENCE_END = re.compile(r"\s*```$")


def strip_code_fence(text: str | None) -> str:
    """去掉模型输出最外层的 Markdown 代码围栏，返回去空白后的正文。

    只处理完整的起始/结束围栏，不触碰正文中间的 ``` 片段。
    """
    value = (text or "").strip()
    if value.startswith("```"):
        value = _FENCE_START.sub("", value)
        value = _FENCE_END.sub("", value)
    return value


def row_meta(row: dict[str, Any]) -> dict[str, Any]:
    """解析消息行的 meta_json；非法或非对象内容视为空对象。"""
    try:
        data = json.loads(row.get("meta_json") or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}
