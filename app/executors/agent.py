"""
ReAct Agent 执行器（LangGraph）
使用 LangGraph StateGraph 构建 ReAct 循环，支持 Tavily 联网搜索等工具调用。
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import nullcontext

import structlog

from app.common.enums import ExecutionMode
from app.common.jinja import jinja_env
from app.common.sse import SSEEventType, sse_event
from app.config import get_settings
from app.contracts import ExecutionPlan
from app.executors.base import ConversationExecutor
from app.safety.output import OutputFilter, SafetyMessages

logger = structlog.get_logger(__name__)
settings = get_settings()


class ReactAgentExecutor(ConversationExecutor):
    """
    核心执行器：驱动对话智能体。
    基于 ReAct 模式（Reasoning + Acting），具备多步推理和工具调用能力。
    """

    mode = ExecutionMode.REACT_AGENT

    async def execute(self, plan: ExecutionPlan) -> AsyncIterator[str]:
        from langchain_core.messages import HumanMessage, SystemMessage

        from app.agent.graph import build_react_graph
        from app.observability import SpanKind

        tracer = self.task.tracer

        logger.debug("react agent executor", conversation_id=self.task.conversation_id)

        yield sse_event(SSEEventType.THINKING, "当前问题进入开放式 Agent 自主执行阶段。")
        self.task.thinking_steps.append("当前问题进入开放式 Agent 自主执行阶段。")

        if self.task.debug_trace is not None:
            self.task.debug_trace.retrieval_notes.append(
                "当前问题走 ReactAgent 执行路径，由 Agent 自主决定是否调用联网搜索或其他工具。"
            )
        from app.mcp.skill_registry import SkillRegistry

        SkillRegistry.discover()
        skill_prompts = SkillRegistry.get_system_prompts()
        template = jinja_env.get_template("agent_system.j2")
        # P3 用户事实记忆：Agent 路径同样注入用户长期信息（个性化）
        user_memory = getattr(plan, "user_memory_context", None) or []
        # 部署方自定义指令：AGENT_SYSTEM_PROMPT 之前虽然声明在 AgentSettings 里，
        # 但没有任何生产读取点，设了也完全不生效。这里接到模板最前面的
        # 【部署方自定义指令】段，并在模板里声明其优先级高于通用说明。
        custom_instructions = (getattr(settings.agent, "system_prompt", "") or "").strip()
        system_prompt = template.render(
            context_summary=getattr(plan, "context_summary", "") or "",
            current_date_text=getattr(plan, "current_date_text", "") or "",
            requires_current_date_anchoring=bool(
                getattr(plan, "requires_current_date_anchoring", False)
            ),
            requires_fresh_search=bool(getattr(plan, "requires_fresh_search", False)),
            skill_prompts=skill_prompts,
            user_memory=user_memory,
            user_memory_index=getattr(plan, "user_memory_index", "") or "",
            user_memory_abstention=bool(getattr(plan, "user_memory_abstention", False)),
            custom_instructions=custom_instructions,
        )

        workflow = build_react_graph()

        import sys as _sys

        span_active = False
        if tracer is not None:
            span_mgr = tracer.span("react_agent", kind=SpanKind.AGENT)
            await span_mgr.__aenter__()
            span_active = True
        try:
            agent_question = plan.agent_question
            if not agent_question:
                agent_question = plan.rewritten_question
            messages = [SystemMessage(content=system_prompt), HumanMessage(content=agent_question)]

            # P2-1：彻底移除 LangGraph checkpoint 持久化（AIOMySQLSaver）——
            # 每次请求都是单轮一次性执行，从不跨请求恢复，checkpoint 写后即弃；
            # 改用无 checkpointer 编译，终态从最后一次节点更新累积。
            graph = workflow.compile()

            from langchain_core.runnables import RunnableConfig

            agent_config: RunnableConfig = {
                "recursion_limit": int(getattr(settings.agent, "recursion_limit", 50) or 50)
            }
            if tracer is not None and getattr(tracer, "langfuse_enabled", False):
                from app.observability.langchain_callback import TracerCallbackHandler

                agent_config["callbacks"] = [
                    TracerCallbackHandler(tracer, name_prefix="react_agent")
                ]

            run_timeout = float(getattr(settings.agent, "run_timeout_seconds", 180.0) or 0.0)

            # 整轮墙钟上限：service 层的超时只覆盖"两次事件之间的间隔"，
            # 慢工具/慢模型只要还在产出就不会被打断。这里给一次执行一个硬上限，
            # 超时后给用户明确结论并结束本轮（而不是让连接静默挂住）。
            try:
                async with asyncio.timeout(run_timeout) if run_timeout > 0 else nullcontext():
                    async for event in graph.astream(
                        {"messages": messages}, stream_mode="updates", config=agent_config
                    ):
                        for node_name, state_update in event.items():
                            if node_name == "agent":
                                msgs = state_update.get("messages", [])
                                if msgs:
                                    last_msg = msgs[-1]
                                    has_content = bool(last_msg.content)
                                    has_tool_calls = bool(getattr(last_msg, "tool_calls", None))
                                    if not has_content and not has_tool_calls:
                                        continue
                                    if has_content and not has_tool_calls:
                                        output_filter = OutputFilter()
                                        output_result = await output_filter.filter(last_msg.content)
                                        if not output_result.safe:
                                            logger.warning(
                                                "output_filter_blocked_agent",
                                                reason=output_result.reason,
                                            )
                                            yield self._emit(
                                                SSEEventType.TEXT,
                                                SafetyMessages.get_block_message(
                                                    output_result.reason
                                                ),
                                            )
                                        else:
                                            yield self._emit(SSEEventType.TEXT, last_msg.content)

                                    if has_tool_calls:
                                        for tc in last_msg.tool_calls:
                                            tool_think = f"正在调用工具 {tc['name']}..."
                                            self.task.thinking_steps.append(tool_think)
                                            yield self._emit(SSEEventType.THINKING, tool_think)

                                model_count = state_update.get("model_call_count")
                                if model_count:
                                    self.task.model_call_count = model_count

                            elif node_name == "tools":
                                tool_count = state_update.get("tool_call_count")
                                if tool_count:
                                    self.task.tool_call_count = tool_count
                                    tool_result_think = "获取信息完成，正在分析结果..."
                                    self.task.thinking_steps.append(tool_result_think)
                                    yield self._emit(SSEEventType.THINKING, tool_result_think)
                                session_tool_count = state_update.get("session_tool_call_count")
                                if session_tool_count:
                                    self.task.tool_call_count = session_tool_count
            except TimeoutError:
                from app.observability.metrics import DEGRADATION_TOTAL

                logger.error(
                    "agent run timeout",
                    conversation_id=self.task.conversation_id,
                    timeout_seconds=run_timeout,
                )
                DEGRADATION_TOTAL.labels(reason="agent_run_timeout").inc()
                yield self._emit(
                    SSEEventType.ERROR,
                    f"Agent 执行超时（{run_timeout:.0f} 秒内未产出最终结果），已中断本次任务。"
                    "请缩小问题范围或稍后重试。",
                )
                return
        except Exception as e:
            logger.error("agent execution failed", error=str(e), exc_info=True)
            raise
        finally:
            if span_active:
                await span_mgr.__aexit__(*_sys.exc_info())
