"""查询归一化：把口语噪声从"送去向量化的文本"里去掉。

只做减法（剥客套前缀、统一数字写法），**不做同义替换**。替换会改变语义位置，
而"按原话召回"正是向量通道相对关键词通道的价值（见 docs/project_deep_dive/04 §6）。
这也是与 HyDE 的边界：归一化是清理，HyDE 是增加视角。
"""

from __future__ import annotations

import re

from app.common.text import normalize_step_numeral

# 只在句首剥离的客套/请求前缀。"请"必须后跟分隔符，
# 否则"请柬""请示"这类实义词会被砍成单字。
_LEADING_NOISE = re.compile(
    r"^(?:(?:请问|麻烦|帮我|帮忙|给我|我想问|想问一下|问一下|想问|你好)[\s，,。:：]*"
    r"|请[\s，,。:：]+)"
)

_WHITESPACE = re.compile(r"\s+")

# 清理后短于该长度视为规则误伤（例如整句就是"请问"），退回原文。
_MIN_KEPT_CHARS = 4


def canonicalize_query(text: str) -> str:
    """返回用于向量化的查询文本；误伤或空输入一律退回原文。"""
    raw = (text or "").strip()
    if not raw:
        return ""

    cleaned = raw
    # 允许多个前缀叠加（"你好，请问帮我…"），但最多剥 3 层，避免把整句吃掉。
    for _ in range(3):
        stripped = _LEADING_NOISE.sub("", cleaned, count=1)
        if stripped == cleaned:
            break
        cleaned = stripped

    cleaned = normalize_step_numeral(cleaned)
    cleaned = _WHITESPACE.sub(" ", cleaned).strip()

    # 过度删减说明规则误伤：宁可不洁，也不丢语义。
    if len(cleaned) < _MIN_KEPT_CHARS:
        return raw
    return cleaned
