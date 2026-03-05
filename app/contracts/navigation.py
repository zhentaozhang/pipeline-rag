"""导航决策 DTO — 文档图谱导航的结构锚点与动作决策。"""

from __future__ import annotations

from pydantic import BaseModel, Field


class StructureAnchor(BaseModel):
    """大纲/章节导航锚点"""

    root_section_code: str | None = None  # 根章节编码
    root_section_title: str | None = None  # 根章节标题
    target_section_hint: str | None = None  # 目标章节提示
    structure_node_id: str | None = None
    canonical_path: str | None = None
    section_title: str | None = None  # 兼容旧字段
    scope_mode: str | None = None  # 导航范围模式 (NONE/SOFT/GRAPH/GRAPH_UNRESOLVED)

    @property
    def is_empty(self) -> bool:
        return not any(
            [
                self.root_section_code,
                self.root_section_title,
                self.target_section_hint,
                self.structure_node_id,
                self.canonical_path,
            ]
        )


class ItemAnchor(BaseModel):
    """条目导航锚点"""

    item_index: int | None = None


class DocumentNavigationDecision(BaseModel):
    """图谱导航决策"""

    navigation_action: str | None = None  # DocumentNavigationAction 枚举名
    execution_mode: str | None = None  # ExecutionMode 枚举名
    summary_text: str = ""
    structure_anchor: StructureAnchor | None = None
    item_anchor: ItemAnchor | None = None
    action: str | None = None  # 兼容旧字段
    scope_mode: str | None = None  # NavigationScopeMode 枚举名
    query_context_hints: list[str] = Field(default_factory=list)
    soft_section_hints: list[str] = Field(default_factory=list)
