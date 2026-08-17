"""回答质量审核（RAG 执行器的自审环节）。

只依赖问题 + 回答 + 引用标题，可脱离检索与流式依赖复用；口径见
docs/engineering-notes.md「app/executors/quality.py」。
"""

import asyncio
import json
from typing import Any

import structlog

from app.common.jinja import jinja_env
from app.common.llm_client import get_chat_client
from app.config import get_settings
from app.observability import SpanKind

logger = structlog.get_logger(__name__)
settings = get_settings()

__all__ = [
    "QUALITY_CRITERIA",
    "AnswerQualityChecker",
    "QualityResult",
    "quality_from_answers",
]


class QualityResult:
    def __init__(
        self,
        passed: bool,
        score: float,
        issues: list[str],
        suggestion: str = "",
        dimensions: dict[str, float] | None = None,
        status: str = "checked",
    ):
        self.passed = passed
        self.score = score
        self.issues = issues
        self.suggestion = suggestion
        self.dimensions = dimensions or {}
        # status: checked=真的审过；disabled=开关关闭；unknown=审核失败但按通过放行（fail-open）
        # 保留 passed 语义不变（保守口径），只让"没审成"可被观测与单列统计。
        self.status = status

    @property
    def feedback(self) -> str:
        parts = []
        if self.issues:
            parts.append("存在的问题：\n" + "\n".join(f"- {i}" for i in self.issues))
        if self.suggestion:
            parts.append(f"改进建议：{self.suggestion}")
        return "\n\n".join(parts)


QUALITY_CRITERIA: dict[str, str] = {
    "on_topic": "回答是否正面回应用户提出的问题（不是答非所问、也不是只复述背景）",
    "specific": "回答是否给出具体的规定、数值或条款，而不是笼统的“视情况而定”",
    "complete": "回答是否覆盖了问题所问的要点及其适用条件，没有遗漏关键限制",
    "consistent": "回答内部是否没有自相矛盾的表述、也没有明显违反常理的错误",
}


def quality_from_answers(answers: dict[str, object]) -> tuple[float, dict[str, float]]:
    """把 4 个 yes/no 概率聚合成 0-1 质量分（缺任何一条判据都算失败，不猜）。"""
    probs: dict[str, float] = {}
    for name in QUALITY_CRITERIA:
        res = answers.get(name)
        if not isinstance(res, dict) or res.get("noul") is None:
            raise ValueError(f"JEV missing criterion {name}")
        probs[name] = float(res["noul"])
    return sum(probs.values()) / len(probs), probs


class AnswerQualityChecker:
    def __init__(self, tracer=None) -> None:
        self._jinja = jinja_env
        self._openai = get_chat_client()
        self._tracer = tracer

    async def check(
        self,
        question: str,
        answer: str,
        reference_titles: list[str] | None = None,
    ) -> QualityResult:
        if not settings.rag.quality_enabled:
            return QualityResult(passed=True, score=10.0, issues=[], status="disabled")

        # JEV System 1 Score 优先：通过即免 LLM 调用；未通过再走 LLM 取具体问题/建议
        jev_score = await self._jev_quality_score(question, answer)
        if jev_score is not None and jev_score >= settings.rag.quality_min_score:
            return QualityResult(passed=True, score=jev_score, issues=[])

        prompt = self._build_prompt(question, answer, reference_titles)
        try:
            if self._tracer is not None:
                async with self._tracer.span("quality_check", kind=SpanKind.LLM):
                    result_dict = await asyncio.wait_for(
                        self._call_llm(prompt),
                        timeout=settings.rag.quality_check_timeout_seconds,
                    )
            else:
                result_dict = await asyncio.wait_for(
                    self._call_llm(prompt),
                    timeout=settings.rag.quality_check_timeout_seconds,
                )
        except Exception as e:
            logger.warning("quality_check_failed", error=str(e), degraded=True, status="unknown")
            return QualityResult(passed=True, score=10.0, issues=[], status="unknown")

        score = float(result_dict.get("score", 10))
        issues = result_dict.get("issues", [])
        suggestion = result_dict.get("suggestion", "")
        dimensions = result_dict.get("dimensions", {})
        passed = score >= settings.rag.quality_min_score

        if not passed:
            logger.info(
                "quality_check_rejected",
                score=score,
                issues=issues,
                suggestion=suggestion,
            )

        return QualityResult(
            passed=passed,
            score=score,
            issues=issues,
            suggestion=suggestion,
            dimensions=dimensions,
        )

    def _build_prompt(
        self,
        question: str,
        answer: str,
        reference_titles: list[str] | None = None,
    ) -> str:
        """构造审核 prompt。

        `reference_titles` 此前已由两个调用点传入却从未使用——「基于证据」这一维度
        因此只能就着回答本身瞎猜。现在把本轮实际引用的资料标题交给审核员，
        它能直接对照回答里的 [1][2] 编号是否落在这些标题上。
        """
        template = self._jinja.get_template("quality_check.j2")
        titles = [t for t in (reference_titles or []) if t and t.strip()]
        return template.render(question=question, answer=answer, reference_titles=titles)

    async def _jev_quality_score(self, question: str, answer: str) -> float | None:
        """JEV 质量审核：4 个 yes/no 判据取平均，映射回 0-10 分；关闭/异常返回 None（回退 LLM）。

        为什么不用 ``type="score"`` 的 1-10 分档：分数是生成文本、要解析、会聚簇，
        且一个数字把"有没有回答问题/够不够具体/全不全/自洽吗"混成一体，
        失败时无法告诉用户是哪一条没过。yes/no 判据可逐条阈值、可标定、可解释。
        """
        from app.infra.jev_client import jev_decide

        def _parse(answers: dict) -> float:
            mean, _probs = quality_from_answers(answers)
            return round(mean * 10.0, 2)

        return await jev_decide(
            "quality_eval_enabled",
            state=f"问题：{question}\n\n待评回答：\n{answer[:1500]}",
            questions={
                name: {"type": "noul", "instructions": text}
                for name, text in QUALITY_CRITERIA.items()
            },
            parse=_parse,
            log_context="JEV 质量审核",
        )

    async def _call_llm(self, prompt: str) -> dict[str, Any]:
        model = settings.rag.quality_model or settings.llm.model
        response = await self._openai.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "system",
                    "content": "你是回答质量审核员。严格按 JSON 格式输出评分结果。",
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
            max_tokens=256,
            timeout=settings.rag.quality_check_timeout_seconds,
        )
        content = response.choices[0].message.content or "{}"

        # 记录 Langfuse generation（未启用时静默短路）
        from app.observability.llm_observe import record_generation

        usage = getattr(response, "usage", None)
        record_generation(
            self._tracer,
            "quality_check",
            model=model,
            input=prompt,
            output=content,
            prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
            completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
        )

        json_str = content.strip()
        if json_str.startswith("```"):
            json_str = json_str.split("\n", 1)[-1]
            json_str = json_str.rsplit("```", 1)[0]
        json_str = json_str.strip()

        parsed = json.loads(json_str)
        # LLM 可能返回非对象（数组/标量），保持返回类型契约
        return parsed if isinstance(parsed, dict) else {}
