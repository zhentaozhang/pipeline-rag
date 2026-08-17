"""查询画像：把"这是哪类问题"变成检索主链路的一等输入。

规则层纯函数，不产生任何 IO。JEV 语义兜底留作扩展点，当前不调用——
检索入口每多一次外部调用，p50 就多一截，而规则层已能覆盖编号型/概念型/多条件型
三类主要分布。

为什么需要：向量/关键词/融合/闸门长期共用全局常量，等于假设三类查询同分布。
画像把参数选择从"全局常量"下移到"单次查询"。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from app.rag.query_tokens import extract_query_tokens

QueryKind = Literal["exact_id", "conceptual", "multi_condition"]

# 精确标识型判据：数字 / 条款号 / 版本 / 编号 / 许可证等闭集信号。
# 与 retrieve_stage 的查询自适应加权共用同一口径——两处判定必须同源，
# 否则"融合偏关键词"和"画像判定"会互相打架。
ID_LIKE_PATTERN = re.compile(
    r"\d|第\s*[0-9一二三四五六七八九十百]+\s*[条点项款]|版本|编号|许可证|"
    r"\bGPL\b|\bMIT\b|\bCVE\b|\bPMP\b"
)

# 条件连接词：命中 2 个以上视为多条件型。单字"和/与"容易误伤（"和平"、"与会"），
# 因此只在整句已无结构信号时才参与计数。
_CONDITION_CONNECTORS = ("并且", "同时", "以及", "另外", "还要", "且", "和", "与")

# 低于该字符数且无结构信号 → 信息不足，值得走改写/HyDE。
_SHORT_QUERY_CHARS = 12


@dataclass(frozen=True)
class QueryProfile:
    """单次查询的画像结果。

    ``confidence`` 是规则置信度（0~1），不是概率校准后的可信度，
    只用于决定"要不要放宽闸门/要不要改写"，不能当作分数参与排序。
    """

    kind: QueryKind = "conceptual"
    structure: dict[str, list[str]] = field(default_factory=dict)
    need_rewrite: bool = False
    need_hop: bool = False
    confidence: float = 0.0

    @property
    def has_structure(self) -> bool:
        return any(self.structure.values())

    def as_trace(self) -> dict[str, object]:
        """落进 channel_trace 的紧凑形态（不含空字段，避免 trace 膨胀）。"""
        payload: dict[str, object] = {"kind": self.kind, "confidence": round(self.confidence, 3)}
        if self.need_rewrite:
            payload["need_rewrite"] = True
        if self.need_hop:
            payload["need_hop"] = True
        for name, values in self.structure.items():
            if values:
                payload[name] = list(values)
        return payload


def _count_connectors(text: str) -> int:
    return sum(text.count(token) for token in _CONDITION_CONNECTORS)


def build_query_profile(text: str) -> QueryProfile:
    """规则画像；空输入返回 conceptual 默认值，绝不抛异常打断检索。"""
    question = (text or "").strip()
    if not question:
        return QueryProfile(kind="conceptual")

    tokens = extract_query_tokens(question)
    structure = {
        "clauses": list(tokens.clauses),
        "subclauses": list(tokens.subclauses),
        "doc_names": list(tokens.doc_names),
        "grades": list(tokens.grades),
        "city_classes": list(tokens.city_classes),
    }
    signal_count = sum(1 for values in structure.values() if values)
    id_like = bool(ID_LIKE_PATTERN.search(question))

    if signal_count or id_like:
        # 结构化字段命中越多，画像越可信：基础 0.5 + 每类信号 0.2，封顶 0.9。
        kind: QueryKind = "exact_id"
        confidence = min(0.9, 0.5 + 0.2 * signal_count)
    elif _count_connectors(question) >= 2:
        kind = "multi_condition"
        confidence = 0.6
    else:
        kind = "conceptual"
        confidence = 0.5 if len(question) < _SHORT_QUERY_CHARS else 0.6

    return QueryProfile(
        kind=kind,
        structure=structure,
        need_rewrite=kind == "conceptual" and len(question) < _SHORT_QUERY_CHARS,
        need_hop=kind == "multi_condition",
        confidence=confidence,
    )
