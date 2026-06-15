"""FastMCP Server —— 对外 MCP 工具协议服务（独立进程入口）。

只做协议适配，工具实现统一委托 SkillRegistry；分工见
docs/engineering-notes.md「app/mcp/server.py」。
"""

from typing import Any, Literal

import structlog
from fastmcp import FastMCP

logger = structlog.get_logger(__name__)

# 创建 FastMCP 实例
mcp: FastMCP = FastMCP(
    name="pipeline-rag-mcp",
    instructions="Pipeline RAG MCP Server，提供知识库查询、文档检索等工具能力。",
)


async def _invoke_skill_tool(tool_name: str, args: dict[str, Any]) -> str:
    """调用 SkillRegistry 中注册的工具。

    工具实现可能是 langchain BaseTool（需 ainvoke）或普通协程函数（需直接调用），
    此处统一分发；失败时返回可读文本而非抛异常，避免污染 MCP 客户端。
    """
    from app.mcp.skill_registry import SkillRegistry

    entry = SkillRegistry.resolve(tool_name)
    if entry is None:
        available = ", ".join(sorted(SkillRegistry.list_tools().keys()))
        return f"未注册工具 {tool_name}。当前可用工具：{available}"

    fn = entry.fn
    try:
        if hasattr(fn, "ainvoke"):
            result = await fn.ainvoke(args)
        elif hasattr(fn, "invoke"):
            result = fn.invoke(args)
        else:
            result = await fn(**args)
    except Exception as exc:
        logger.warning("mcp tool execution failed", tool=tool_name, error=str(exc), exc_info=True)
        return f"工具 {tool_name} 执行失败：{exc}"
    return str(result)


# ── 工具定义（实现统一委托给 SkillRegistry）───────────────────────────────────


@mcp.tool()
async def search_knowledge_base(query: str, scope_code: str = "") -> str:
    """在知识库中按 scope 搜索，返回结果文本。

    Args:
        query: 搜索查询
        scope_code: 知识域编码（为空时全库搜索）

    Returns:
        搜索结果文本"""
    logger.info("mcp tool: search_knowledge_base", query=query[:50], scope=scope_code)
    return await _invoke_skill_tool(
        "search_knowledge_base", {"query": query, "scope_code": scope_code}
    )


@mcp.tool()
async def get_document_structure(doc_id: str) -> str:
    """取文档的章节导航树。

    Args:
        doc_id: 文档 ID

    Returns:
        文档层级结构 JSON"""
    logger.info("mcp tool: get_document_structure", doc_id=doc_id)
    return await _invoke_skill_tool("get_document_structure", {"doc_id": doc_id})


@mcp.tool()
async def rag_search(query: str, top_k: int = 5) -> str:
    """检索知识库原文片段。

    Args:
        query: 检索查询语句
        top_k: 返回的最大结果条数

    Returns:
        检索到的文档片段文本"""
    logger.info("mcp tool: rag_search", query=query[:50], top_k=top_k)
    return await _invoke_skill_tool("rag_search", {"query": query, "top_k": top_k})


def list_registered_tools() -> dict[str, str]:
    """返回 SkillRegistry 中已注册的工具（名称 → 描述），便于运维核对。"""
    from app.mcp.skill_registry import SkillRegistry

    SkillRegistry.discover()
    return SkillRegistry.list_tools()


# ── MCP Server 启动入口（独立进程模式）───────────────────────────────────────


def run_mcp_server(transport: Literal["stdio", "sse"] = "stdio") -> None:
    """
    启动 MCP Server。
    transport: "stdio"（默认）| "sse"
    """
    from app.mcp.skill_registry import SkillRegistry

    SkillRegistry.discover()
    logger.info(
        "starting mcp server",
        transport=transport,
        skill_tools=sorted(SkillRegistry.list_tools().keys()),
    )
    mcp.run(transport=transport)


if __name__ == "__main__":
    run_mcp_server()
