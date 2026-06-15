"""
KnowledgeRetrieval Skill — 知识库向量检索

将用户问题在已索引的知识库中进行向量语义搜索，返回相关文档段落。
"""

import structlog
from langchain_core.tools import tool

from app.contracts import SubQuestion
from app.mcp.skill_base import BaseSkill, SkillTool
from app.safety.enums import ToolRisk

logger = structlog.get_logger(__name__)


@tool
async def search_knowledge_base(query: str, scope_code: str = "") -> str:
    """在知识库中按 scope 搜索，返回结果文本。

    Args:
        query: 搜索查询
        scope_code: 知识域编码（为空时全库搜索）

    Returns:
        搜索结果文本"""
    from app.common.enums import ExecutionMode
    from app.common.tenant import get_current_identity
    from app.config import get_settings
    from app.contracts import ExecutionPlan
    from app.rag.engine import RagRetrievalEngine

    logger.info("skill tool: search_knowledge_base", query=query[:50], scope=scope_code)

    if not query or not query.strip():
        return "查询内容不能为空。"

    if not get_settings().rag.enabled:
        return "RAG 知识检索功能当前已禁用，无法搜索知识库内容。"

    # 与 /api/chat、agent rag_search 共用同一条检索链路：通道并行 → 闸门 → 融合
    # → 精排 → 父块提升。工具层不再单独实例化向量通道。
    tenant_id = get_current_identity().tenant_id
    plan = ExecutionPlan(
        mode=ExecutionMode.RETRIEVAL,
        tenant_id=tenant_id,
        original_question=query,
        rewritten_question=query,
        retrieval_question=query,
        sub_questions=[
            SubQuestion(
                index=0,
                text=query,
                original=query,
                tenant_id=tenant_id,
                scope_code=scope_code or None,
            )
        ],
    )

    try:
        context = await RagRetrievalEngine().retrieve_with_correction(plan)
    except Exception:
        logger.exception("skill search_knowledge_base failed", query=query[:80])
        return "知识库检索失败，请稍后重试。"

    if context.is_empty:
        return "未找到相关知识。"

    lines: list[str] = []
    for sqe in context.sub_question_evidence_list:
        for e in sqe.evidences:
            content = (e.content or "").strip()
            if not content:
                continue
            title = e.title or "未命名文档"
            ref = e.reference_id
            lines.append(f"[{ref}] {title}\n{content}" if ref else f"{title}\n{content}")

    if not lines:
        return "未找到相关知识。"
    return "\n\n---\n\n".join(lines)


@tool
async def rag_search(query: str, doc_ids: list[str] | None = None, top_k: int = 5) -> str:
    """从企业内部知识库中检索相关文档内容。支持基于文档 ID 的定向检索，返回最匹配的原文片段。适用于回答关于内部文档、政策流程、专业知识、技术手册等方面的问题。"""
    from app.agent.tools.rag_search import rag_search as _rag_search_tool

    # 注意：_rag_search_tool 是 @tool 装饰后的 BaseTool 实例，实例本身不可直接调用
    # （会抛 TypeError: 'StructuredTool' object is not callable），必须走 ainvoke。
    result = await _rag_search_tool.ainvoke({"query": query, "doc_ids": doc_ids, "top_k": top_k})
    return str(result)


class KnowledgeRetrievalSkill(BaseSkill):
    name = "knowledge_retrieval"
    description = "在知识库中进行向量语义搜索，检索相关文档内容"
    risk = ToolRisk.LOW
    system_prompt_fragment = (
        "- search_knowledge_base: 在内部知识库中搜索相关信息。"
        "传入 query（搜索内容）和可选的 scope_code（知识域编码）。"
        "当用户询问公司内部文档、制度、规范等内容时，优先使用此工具。\n"
        "- rag_search: 从企业内部知识库中检索相关文档内容。"
        "支持基于文档 ID 的定向检索和 top_k 控制，返回最匹配的原文片段。"
    )

    def get_tools(self) -> list[SkillTool]:
        return [
            SkillTool(
                name="search_knowledge_base",
                fn=search_knowledge_base,
                description="在知识库中搜索相关信息。传入 query 和可选的 scope_code。",
            ),
            SkillTool(
                name="rag_search",
                fn=rag_search,
                description="从企业内部知识库中检索相关文档内容。"
                "支持基于文档 ID 的定向检索和 top_k 控制。",
            ),
        ]
