"""PII 基础契约：实体/结果结构、正则规则表、正则后端检测器（不含编排逻辑）。

拆出是为了断开 presidio_pii ↔ input 的模块环；见
docs/engineering-notes.md「app/safety/pii.py」。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.infra.metrics import INPUT_PII_ANONYMIZED, INPUT_PII_DETECTED
from app.safety.config import SafetySettings


@dataclass
class PiiEntity:
    type: str
    text: str
    start: int
    end: int
    score: float


@dataclass
class PiiResult:
    entities: list[PiiEntity] = field(default_factory=list)
    anonymized_text: str = ""
    has_pii: bool = False


# 中文 PII 正则（公开给 presidio 后端复用，避免两套规则漂移）
CN_PHONE = re.compile(r"1[3-9]\d{9}")
CN_ID_CARD = re.compile(
    r"[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx]"
)
EMAIL = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
IP_ADDRESS = re.compile(
    r"\b(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\.(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\.(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\.(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\b"
)
CREDIT_CARD = re.compile(r"\b(?:\d[ -]*?){13,19}\b")
API_KEY = re.compile(r"(?:sk-|pk-|api[_-]?key)[a-zA-Z0-9_-]{16,}", re.IGNORECASE)

# (实体类型, 正则, 脱敏策略)：策略只有 "mask"（保留首尾）与 "redact"（整体占位）
_PII_RULES: list[tuple[str, re.Pattern, str]] = [
    ("PHONE_CN", CN_PHONE, "mask"),
    ("ID_CARD_CN", CN_ID_CARD, "mask"),
    ("EMAIL", EMAIL, "mask"),
    ("IP_ADDRESS", IP_ADDRESS, "redact"),
    ("CREDIT_CARD", CREDIT_CARD, "mask"),
    ("API_KEY", API_KEY, "redact"),
]

_PII_STRATEGY = {name: strategy for name, _, strategy in _PII_RULES}

# 供 has_pii_signal() 使用的预编译列表（避免调用方每次重建）
PII_PATTERNS: tuple[re.Pattern, ...] = tuple(pattern for _, pattern, _ in _PII_RULES)


def has_pii_signal(text: str) -> bool:
    """规则预筛：文本里是否出现任一类 PII 的字面特征。

    员工手册问答场景绝大多数输入不含 PII，先用正则筛一遍再决定要不要
    调用更重的分析器（Presidio / 语义模型）。
    """
    return any(pattern.search(text) for pattern in PII_PATTERNS)


class PiiDetector:
    """
    PII 检测 + 脱敏 — 正则后端。

    生产默认实现是 PresidioPiiDetector（app/safety/presidio_pii.py），
    本类是它的基类与降级实现（Presidio/spaCy 不可用时退回这里）。
    """

    def __init__(self, settings: SafetySettings | None = None) -> None:
        self._settings = settings
        self._spacy_nlp = None

    async def analyze(self, text: str) -> PiiResult:
        """检测文本中的 PII"""
        if not text or not text.strip():
            return PiiResult()

        entities: list[PiiEntity] = []

        for pii_type, pattern, _ in _PII_RULES:
            for match in pattern.finditer(text):
                entities.append(
                    PiiEntity(
                        type=pii_type,
                        text=match.group(),
                        start=match.start(),
                        end=match.end(),
                        score=0.9,
                    )
                )

        entities.sort(key=lambda e: e.start)
        if entities:
            seen = set()
            for e in entities:
                if e.type not in seen:
                    INPUT_PII_DETECTED.labels(pii_type=e.type).inc()
                    seen.add(e.type)
        return PiiResult(entities=entities, has_pii=len(entities) > 0)

    async def anonymize(self, text: str) -> str:
        """脱敏文本中的 PII"""
        if not text or not text.strip():
            return text

        result = await self.analyze(text)
        if not result.has_pii:
            return text

        seen = set()
        for e in result.entities:
            if e.type not in seen:
                INPUT_PII_ANONYMIZED.labels(pii_type=e.type).inc()
                seen.add(e.type)

        chars = list(text)
        for entity in reversed(result.entities):
            strategy = _PII_STRATEGY.get(entity.type, "mask")
            if strategy == "redact":
                placeholder = f"[{entity.type}]"
                chars[entity.start : entity.end] = list(placeholder)
            else:
                length = entity.end - entity.start
                visible = max(1, length // 4)
                if length <= visible * 2:
                    masked = entity.text[:visible] + "*" * (length - visible)
                else:
                    masked = (
                        entity.text[:visible]
                        + "*" * (length - visible * 2)
                        + entity.text[-visible:]
                    )
                chars[entity.start : entity.end] = list(masked)

        return "".join(chars)
