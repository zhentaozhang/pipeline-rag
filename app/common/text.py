"""文本原语的唯一实现处：归一化、截断、拼接。

截断保证不超长，max_chars <= 1 返回空串；合并背景与语义差异见
docs/engineering-notes.md「app/common/text.py」。
"""

from __future__ import annotations

import re

__all__ = [
    "clip_head",
    "clip_tail",
    "clip_with_ellipsis",
    "clip_tail_with_ellipsis",
    "first_non_blank",
    "join_non_blank",
    "normalize_comparable_title",
    "normalize_entity_name",
    "normalize_step_numeral",
    "normalize_text",
    "numeric_path_key",
    "safe_text",
]

# ── 中文序号 ────────────────────────────────────────────────────────────────

_NUMERAL_MAP = {
    "零": "0",
    "〇": "0",
    "一": "1",
    "二": "2",
    "三": "3",
    "四": "4",
    "五": "5",
    "六": "6",
    "七": "7",
    "八": "8",
    "九": "9",
    "十": "10",
}


def normalize_step_numeral(text: str) -> str:
    """把"第X步/条/项/点"里的中文数字换成阿拉伯数字。

    只处理个位数与"十"——更复杂的数字（"第二十三步"）在语料里没有出现，
    改成通用解析器会把"第十一步"这类边界判断引进来，收益不抵风险。
    """

    def _cn_to_arabic(m: re.Match) -> str:
        cn = m.group(2)
        suffix = m.group(3)
        arabic = _NUMERAL_MAP.get(cn)
        if arabic:
            return f"第{arabic}{suffix}"
        return str(m.group(0))

    return re.sub(r"(第)([零〇一二三四五六七八九十])(步|个步骤|条|项|点)", _cn_to_arabic, text)


# ── 去噪比较键 ──────────────────────────────────────────────────────────────

# 标点、空白、Markdown 记号都不是语义，比较前全部丢掉。
_NOISE = re.compile(r"[\s>`*#_\-，,。；;：:（）()\u201c\u201d\"'\[\]？！…～%]+")


def normalize_text(text: str | None) -> str:
    """粗粒度去噪 + 小写，用于"这条路线提没提到这个词"这类包含判断。"""
    val = (text or "").strip()
    if not val:
        return ""
    return _NOISE.sub("", val).lower()


# 图谱实体名/结构节点名：只去 Markdown 噪音（不碰标点），否则"RAG（检索增强）"
# 与"RAG"会被判成同一个实体。
_ENTITY_NOISE = re.compile(r"[\s>`*#_\-]+")


def normalize_entity_name(text: str | None) -> str:
    """实体/标题名的比较键：去 Markdown 噪音 + 小写。

    `None` 与空串都返回 `""`——调用方普遍拿结果直接当字典键，不应处理 None。
    """
    if not text:
        return ""
    return _ENTITY_NOISE.sub("", text).lower()


# 标题比较：去掉 Markdown 标题前缀（`## `）、文件名式后缀（`.md` / `.docx`），
# 再去掉全部空白并小写。
_HEADING_PREFIX = re.compile(r"^#+\s*")
_FILE_SUFFIX = re.compile(r"\.[A-Za-z0-9]{1,6}$")
_ALL_WHITESPACE = re.compile(r"\s+")


def normalize_comparable_title(text: str | None) -> str:
    """把文档标题/结构节点标题收敛成可比较的键。

    该逻辑曾在 `app/document/structure/validator.py` 与
    `app/document/structure/extractors` 里各有一份副本（后者用
    `safe_text(text)`，其实现就是 `(text or "").strip()`，与这里的 `strip()` 等价）。
    抽到一处后改口径不会再漏改。
    """
    normalized = (text or "").strip()
    if not normalized:
        return ""
    normalized = _HEADING_PREFIX.sub("", normalized)
    normalized = _FILE_SUFFIX.sub("", normalized)
    normalized = _ALL_WHITESPACE.sub("", normalized)
    return normalized.lower()


# ── 取值与拼接 ──────────────────────────────────────────────────────────────


def safe_text(text: str | None) -> str:
    """`None` → `""`，其余去首尾空白。读外部字段（JSON、DB 可空列）的第一道处理。"""
    return (text or "").strip()


def first_non_blank(primary: str | None, fallback: str) -> str:
    """取第一个非空白值：`primary` 有内容就用它，否则用 `fallback`。"""
    if primary is not None and primary.strip():
        return primary.strip()
    return fallback


def join_non_blank(left: str, right: str) -> str:
    """用空行连接两段非空文本；任一侧为空则只返回另一侧（不留多余空行）。"""
    if not left or not left.strip():
        return safe_text(right)
    if not right or not right.strip():
        return safe_text(left)
    return f"{left.strip()}\n\n{right.strip()}"


def numeric_path_key(numeric_path: list[int] | tuple[int, ...] | None) -> str:
    """把数字层级路径（如 `[1, 2, 3]`）拼成稳定的字符串键 `"1.2.3"`。

    空路径返回空串。用于结构解析时按"章节号"索引标题，与原始文本的缩进/
    编号样式无关 —— 同一份文档无论编号写成 "1.2.3" 还是 "一、（二）、3"，
    归一化成数字路径后都用这个键对齐父子关系。
    """
    if not numeric_path:
        return ""
    return ".".join(str(p) for p in numeric_path)


# ── 截断 ────────────────────────────────────────────────────────────────────


def clip_head(text: str | None, max_chars: int) -> str:
    """保留开头，超长时截断并以省略号收尾，总长度不超过 `max_chars`。"""
    normalized = safe_text(text)
    if len(normalized) <= max_chars:
        return normalized
    if max_chars <= 1:
        return ""
    return normalized[: max_chars - 1] + "…"


def clip_tail(text: str | None, max_chars: int) -> str:
    """保留结尾（最近的内容在尾部），超长时以省略号开头，总长度不超过 `max_chars`。"""
    normalized = safe_text(text)
    if len(normalized) <= max_chars:
        return normalized
    if max_chars <= 1:
        return ""
    start = max(0, len(normalized) - (max_chars - 1))
    return "…" + normalized[start:]


def clip_with_ellipsis(text: str | None, max_chars: int) -> str:
    """截断语义与 `clip_head` 相同，但预算装不下任何字符时仍保留省略号。

    对象是「要展示给模型的对话文本」：省略号本身就是信息。`clip_head` 为严格
    不超预算在 `max_chars <= 1` 时返回空串，渲染侧补一个省略号即可，
    不必为这条差异给公共原语加开关。
    """
    clipped = clip_head(text, max_chars)
    if clipped:
        return clipped
    return "…" if safe_text(text) else ""


def clip_tail_with_ellipsis(text: str | None, max_chars: int) -> str:
    """保留结尾的截断，省略号语义同 `clip_with_ellipsis`。"""
    clipped = clip_tail(text, max_chars)
    if clipped:
        return clipped
    return "…" if safe_text(text) else ""

