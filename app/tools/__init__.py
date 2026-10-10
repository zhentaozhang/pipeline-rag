"""通用工具实现：联网搜索、RAG 检索、受限代码执行。

原在 app/agent/tools/，但消费方不止 agent：mcp/skills（knowledge_retrieval）与
executors（rag_stream）也在用。它们都是叶子依赖（common/config/contracts/rag），
单独成包后依赖方向变成单向 agent → mcp → tools，agent 包只剩 graph.py。
"""
