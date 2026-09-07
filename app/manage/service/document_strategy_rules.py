"""切块策略推荐规则（纯计算，不碰数据库，不 import 任何 ORM）。

只产出 StepSpec / Recommendation，落库由 service 侧完成；规则内容见
docs/engineering-notes.md「app/manage/service/document_strategy_rules.py」。
"""

from __future__ import annotations

from dataclasses import dataclass, field

__all__ = [
    "PIPELINE_CHILD",
    "PIPELINE_PARENT",
    "ROLE_ENHANCE",
    "ROLE_FALLBACK",
    "ROLE_OPTIMIZE",
    "ROLE_PRIMARY",
    "SOURCE_SYSTEM_RECOMMEND",
    "STRATEGY_LLM",
    "STRATEGY_RECURSIVE",
    "STRATEGY_SEMANTIC",
    "STRATEGY_STRUCTURE",
    "STRUCTURE_SUITABLE_FILE_TYPES",
    "Recommendation",
    "StepSpec",
    "build_recommendation",
    "should_recommend_llm",
    "should_recommend_semantic",
]

# ── 策略类型 / 角色 / 管道编码（写进 DB 的整型码，不能随意改）──────────────
STRATEGY_STRUCTURE = 1
STRATEGY_RECURSIVE = 2
STRATEGY_SEMANTIC = 3
STRATEGY_LLM = 4

ROLE_PRIMARY = 1
ROLE_FALLBACK = 2
ROLE_OPTIMIZE = 3
ROLE_ENHANCE = 4

PIPELINE_PARENT = "parent"
PIPELINE_CHILD = "child"

SOURCE_SYSTEM_RECOMMEND = 1

# 支持结构切块的文件类型：PDF / DOC / DOCX / MD / HTML
STRUCTURE_SUITABLE_FILE_TYPES = frozenset({1, 2, 3, 5, 6})


@dataclass(frozen=True)
class StepSpec:
    """一条策略步骤的意图。service 侧据此构造 DocumentStrategyStep。"""

    pipeline_type: str
    strategy_type: int
    strategy_role: int
    source_type: int
    recommend_reason: str


@dataclass(frozen=True)
class Recommendation:
    steps: list[StepSpec] = field(default_factory=list)
    reason_text: str = ""

    @property
    def snapshot(self) -> str:
        """形如 PARENT:1,2;CHILD:2 的策略快照，落 plan.strategy_snapshot。"""
        parent = [str(s.strategy_type) for s in self.steps if s.pipeline_type == PIPELINE_PARENT]
        child = [str(s.strategy_type) for s in self.steps if s.pipeline_type == PIPELINE_CHILD]
        return f"PARENT:{','.join(parent)};CHILD:{','.join(child)}"


def should_recommend_llm(
    content_quality_level: int, char_count: int, *, switch_enabled: bool | None = None
) -> bool:
    """低质量文档是否追加 LLM 智能切块；开关失效的旧坑见 docs/engineering-notes.md
    「app/manage/service/document_strategy_rules.py」。"""
    if switch_enabled is None:
        from app.config import get_settings

        switch_enabled = bool(getattr(get_settings().chunk, "recommend_llm_when_low_quality", True))
    if not switch_enabled:
        return False
    return content_quality_level == 1 and char_count >= 500


def should_recommend_semantic(
    *, llm_recommended: bool, char_count: int, heading_count: int
) -> bool:
    """LLM 未入选时的次优主策略：主题边界明确的长文档用语义分块。"""
    return not llm_recommended and char_count >= 1000 and heading_count >= 2


def _has_usable_structure(file_type: int, heading_count: int, max_depth: int) -> bool:
    return file_type in STRUCTURE_SUITABLE_FILE_TYPES and (
        heading_count >= 2 or (max_depth or 0) >= 2
    )


def build_recommendation(
    *,
    content_quality_level: int,
    file_type: int,
    char_count: int,
    heading_count: int,
    max_depth: int,
    llm_switch_enabled: bool | None = None,
) -> Recommendation:
    """按文档特征生成 PARENT + CHILD 双管道的推荐步骤。

    不删除已有方案（版本递增由 service 负责）；这里只回答"这次推荐什么"。
    """
    steps: list[StepSpec] = []
    reasons: list[str] = []

    # ── 父块：有结构信号就结构切，否则递归大粒度 ──
    if _has_usable_structure(file_type, heading_count, max_depth):
        steps.append(
            StepSpec(
                pipeline_type=PIPELINE_PARENT,
                strategy_type=STRATEGY_STRUCTURE,
                strategy_role=ROLE_PRIMARY,
                source_type=SOURCE_SYSTEM_RECOMMEND,
                recommend_reason="检测到文档具有较明显的标题或章节结构，父块优先保留天然章节边界。",
            )
        )
        reasons.append("父块流水线优先采用基于文档结构切块，保留回答阶段需要的大语义单元。")
    else:
        steps.append(
            StepSpec(
                pipeline_type=PIPELINE_PARENT,
                strategy_type=STRATEGY_RECURSIVE,
                strategy_role=ROLE_PRIMARY,
                source_type=SOURCE_SYSTEM_RECOMMEND,
                recommend_reason="未识别出稳定结构时，父块先使用较大粒度的递归分块作为稳定回答单元。",
            )
        )
        reasons.append("父块流水线未命中明显结构信号，默认使用较大粒度递归分块作为回答单元。")

    # ── 子块主策略：LLM 优先，其次语义 ──
    llm_recommended = should_recommend_llm(
        content_quality_level, char_count, switch_enabled=llm_switch_enabled
    )
    semantic_recommended = should_recommend_semantic(
        llm_recommended=llm_recommended, char_count=char_count, heading_count=heading_count
    )
    if llm_recommended:
        steps.append(
            StepSpec(
                pipeline_type=PIPELINE_CHILD,
                strategy_type=STRATEGY_LLM,
                strategy_role=ROLE_PRIMARY,
                source_type=SOURCE_SYSTEM_RECOMMEND,
                recommend_reason=(
                    "文档质量偏低或结构识别不稳定，子块先使用大模型智能切块增强复杂场景。"
                ),
            )
        )
        reasons.append("子块流水线追加大模型智能切块，处理低质量或结构不稳定文本。")
    elif semantic_recommended:
        steps.append(
            StepSpec(
                pipeline_type=PIPELINE_CHILD,
                strategy_type=STRATEGY_SEMANTIC,
                strategy_role=ROLE_PRIMARY,
                source_type=SOURCE_SYSTEM_RECOMMEND,
                recommend_reason="文本主题边界相对明确，子块先使用语义分块优化召回边界。",
            )
        )
        reasons.append("子块流水线优先采用语义分块，优化召回边界和主题完整性。")

    # ── 子块兜底：递归分块永远在最后，负责长度收敛 ──
    steps.append(
        StepSpec(
            pipeline_type=PIPELINE_CHILD,
            strategy_type=STRATEGY_RECURSIVE,
            strategy_role=ROLE_FALLBACK,
            source_type=SOURCE_SYSTEM_RECOMMEND,
            recommend_reason="文档整体较长、存在超长段落，或需要在增强切块后追加长度兜底。",
        )
    )
    reasons.append("子块流水线追加递归分块，控制召回单元长度并作为兜底。")

    return Recommendation(steps=steps, reason_text="；".join(reasons))
