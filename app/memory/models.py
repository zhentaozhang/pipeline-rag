"""事实记忆的模型与纯函数（不含 IO）。

这里只有：类目归一、抽取结果解析、命令标签解析，以及一次写入的结果结构。
写在账本里的动作常量已经删掉 —— 写入只有“追加 + 作废”，不再让人或模型选 add/update/delete。
"""

from __future__ import annotations

import json
from dataclasses import dataclass

_CATEGORIES = {"preference", "fact", "identity", "goal"}


@dataclass
class UserFact:
    """一条待写入的用户事实（LLM 抽取的产物，尚未落库）。"""

    content: str
    category: str = "fact"
    # 来源标签：user_stated > tool_output > model_inferred。抽取出来的默认是模型推断。
    source: str = "model_inferred"


@dataclass
class FactWriteResult:
    """一次写入对账本的影响：新增行 / 被作废的旧行 / 命中的重复。"""

    inserted: int = 0
    superseded: int = 0
    duplicates: int = 0


def _norm_category(category: str) -> str:
    c = (category or "fact").strip().lower()
    return c if c in _CATEGORIES else "fact"


def _affected_rows(result: str | None) -> int:
    """解析 asyncpg 风格命令标签（如 'UPDATE 1' / 'DELETE 0'）影响行数。"""
    if not result:
        return 0
    tail = result.split()[-1]
    return int(tail) if tail.isdigit() else 0


def parse_extraction_response(raw: str) -> list[UserFact]:
    """解析抽取 LLM 输出（容忍 code fence / 前后噪声）"""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
    try:
        payload = json.loads(text)
    except ValueError:
        # 尝试截取首个 [ ... ] 数组
        start, end = text.find("["), text.rfind("]")
        if start == -1 or end == -1:
            return []
        try:
            payload = json.loads(text[start : end + 1])
        except ValueError:
            return []
    if not isinstance(payload, list):
        return []
    facts: list[UserFact] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or "").strip()
        if not content or len(content) < 4:
            continue
        facts.append(
            UserFact(content=content, category=_norm_category(str(item.get("category", "fact"))))
        )
    return facts


__all__ = [
    "FactWriteResult",
    "UserFact",
    "_affected_rows",
    "_norm_category",
    "parse_extraction_response",
]
