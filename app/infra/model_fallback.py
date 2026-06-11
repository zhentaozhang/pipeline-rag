"""模型回退管理器：模型免费额度耗尽时自动切到链上的下一个模型。

回退链见 FALLBACK_CHAIN；调用语义与 model 参数的处理见
docs/engineering-notes.md「app/infra/model_fallback.py」。"""

from __future__ import annotations

import asyncio
from typing import Any

import structlog
from openai import AsyncOpenAI

logger = structlog.get_logger(__name__)

# ── 模型回退链（按优先级排序）─────────────────────────────────────────────
FALLBACK_CHAIN = [
    "deepseek-v4-flash",
    "deepseek-v4-pro",
]


class ModelFallbackManager:
    """带自动回退的 LLM 调用包装器"""

    def __init__(
        self,
        client: AsyncOpenAI,
        chain: list[str] | None = None,
    ) -> None:
        self._client = client
        # 使用传入的 chain，或从 settings 读取当前模型 + 硬编码回退
        if chain is None:
            from app.config import get_settings

            current = get_settings().llm.model
            self._chain = [current] + [m for m in FALLBACK_CHAIN if m != current]
        else:
            self._chain = chain
        self._current_index = 0
        self._switched = False
        logger.info(
            "model fallback manager initialized",
            chain=self._chain,
            current=self._chain[self._current_index],
        )

    def _switch_to_next(self) -> str | None:
        """切换到下一个可用模型"""
        if not (self._current_index < len(self._chain) - 1):
            logger.warning("all models exhausted, no fallback left")
            return None
        old = self._chain[self._current_index]
        self._current_index += 1
        new = self._chain[self._current_index]
        self._switched = True
        logger.info("model fallback switched", from_model=old, to_model=new)
        return new

    async def chat_completion(
        self,
        messages: Any,
        model: str | None = None,
        max_retries_per_model: int = 2,
        **kwargs: Any,
    ) -> Any:
        """带模型回退的 LLM 调用，返回底层 ChatCompletion（所有模型耗尽抛 RuntimeError）。

        model 显式指定时排在候选序列最前；返回 Any 是因为 kwargs 可能带 stream=True。
        语义细节见 docs/engineering-notes.md「app/infra/model_fallback.py」。
        """
        head = model or self._chain[self._current_index]
        # 本次调用的候选序列：显式 model 顶到最前，其余按既有链顺序回退
        candidates = [head, *(m for m in self._chain[self._current_index :] if m != head)]

        # 只 pop 一次：放进 retry 循环里会在第一次重试后丢掉调用方的 extra_body
        body = dict(kwargs.pop("extra_body", None) or {})
        # DeepSeek 思考模式会消耗 max_tokens 导致 content 为空
        body.setdefault("thinking", {"type": "disabled"})

        for position, current_model in enumerate(candidates):
            for retry in range(max_retries_per_model):
                try:
                    resp = await self._client.chat.completions.create(
                        model=current_model,
                        messages=messages,
                        extra_body=body,
                        **kwargs,
                    )
                    return resp
                except Exception as e:
                    error_str = str(e)
                    # 免费额度耗尽 → 切换模型
                    if (
                        "AllocationQuota.FreeTierOnly" in error_str
                        or "free tier" in error_str.lower()
                    ):
                        logger.warning(
                            "free-tier quota exhausted, switching model", model=current_model
                        )
                        next_model = (
                            candidates[position + 1] if position + 1 < len(candidates) else None
                        )
                        if next_model is None:
                            logger.warning("all models exhausted, no fallback left")
                        else:
                            self._switched = True
                            if next_model in self._chain:
                                self._current_index = self._chain.index(next_model)
                            logger.info(
                                "model fallback switched",
                                from_model=current_model,
                                to_model=next_model,
                            )
                        break  # 跳出 retry 循环，进入下一个模型
                    # 限流 → 重试
                    if "429" in error_str and retry < max_retries_per_model - 1:
                        wait = 2 ** (retry + 1) * 2
                        logger.warning(
                            "llm rate limited, retrying",
                            model=current_model,
                            attempt=retry + 1,
                            wait=f"{wait}s",
                        )
                        await asyncio.sleep(wait)
                        continue
                    # 其他错误直接抛出
                    raise

        raise RuntimeError("所有模型已耗尽，无法完成调用")
