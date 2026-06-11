"""文本规模估算原语（字符口径 token 近似计数）。

跨模块一致优先于与具体 tokenizer 对齐；为什么不在 chat 包里见
docs/engineering-notes.md「app/common/tokens.py」。
"""

from __future__ import annotations

__all__ = ["estimate_cjk_tokens"]


def estimate_cjk_tokens(text: str) -> int:
    """按 CJK 感知口径估算 token 数。空串返回 0，负数份额不会出现。"""
    if not text:
        return 0
    cjk = sum(
        1
        for c in text
        if "\u4e00" <= c <= "\u9fff" or "\u3000" <= c <= "\u303f" or "\uff00" <= c <= "\uffef"
    )
    ascii_ = sum(1 for c in text if c.isascii() and c.isprintable())
    other = len(text) - cjk - ascii_
    return int(cjk / 1.5 + ascii_ / 4 + other / 2)
