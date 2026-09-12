"""
Celery 异步任务 — 对话多轮记忆提炼 + RAG 质量评估
"""

import structlog

from app.celery_app import celery_app, run_async

logger = structlog.get_logger(__name__)


@celery_app.task(
    bind=True,
    name="chat.compact_memory",
    max_retries=3,
    default_retry_delay=10,
)
def task_compact_conversation_memory(
    self, conversation_id: str, latest_exchange_id: int | None = None
) -> dict:
    """把滑出窗口的轮次并入摘要快照（写入见 app/chat/compaction.py）。"""
    from app.chat.compaction import ConversationCompactor
    from app.config import get_settings

    if not get_settings().memory.enabled:
        return {"conversation_id": conversation_id, "status": "skipped_disabled"}

    logger.info(
        "task compact memory started", conversation_id=conversation_id, task_id=self.request.id
    )

    async def _do_compact() -> int | None:
        from app.db.session import get_session_factory

        sf = get_session_factory()
        if sf is None:
            raise RuntimeError("Session factory not initialized")
        async with sf() as session:
            return await ConversationCompactor().compact(
                conversation_id, session, known_exchange_id=latest_exchange_id
            )

    try:
        covered_exchange_id = run_async(_do_compact())
        return {
            "conversation_id": conversation_id,
            "status": "success",
            "covered_exchange_id": covered_exchange_id,
        }
    except Exception as as_exc:
        logger.error(
            "memory compaction task failed",
            error=str(as_exc),
            conversation_id=conversation_id,
            exc_info=True,
        )
        # CAS 冲突与 DB 抖动可重试：退避重跑，旧快照自洽不会丢上下文。
        raise self.retry(exc=as_exc) from as_exc


@celery_app.task(
    bind=True,
    name="chat.extract_user_facts",
    max_retries=2,
    default_retry_delay=30,
)
def task_extract_user_facts(
    self,
    conversation_id: str,
    question: str,
    answer: str,
    exchange_id: int,
    user_key: str | None = None,
) -> dict:
    """异步抽取用户事实/偏好：LLM 结构化抽取 → 向量化 → 追加账本（被取代的旧行作废）。

    离线执行（不阻塞 SSE 收尾）；任何失败降级为放弃（记忆是锦上添花）。
    """
    from app.common.llm_client import get_chat_client
    from app.config import get_settings

    settings = get_settings()
    if not settings.fact_memory.enabled:
        return {"conversation_id": conversation_id, "status": "skipped_disabled"}

    logger.info("task extract user facts started", conversation_id=conversation_id)

    async def _do() -> dict:
        from app.memory.facts import FactMemoryStore, parse_extraction_response

        client = get_chat_client()
        prompt = (
            "从下面的问答对话中，抽取值得长期记住的用户事实、偏好、身份或目标信息。\n"
            "规则：\n"
            "1. 只抽取『关于用户的长期信息』（如职业、偏好、身份、长期目标）；"
            "不要抽取一次性的查询内容或系统知识。\n"
            "2. 每条事实用一句话陈述，第三人称（如『用户是后端工程师』）。\n"
            "3. 没有可记忆信息时返回空数组。\n"
            '4. 只输出 JSON 数组，格式：[{"content": "...", "category": "preference|fact|identity|goal"}]\n\n'
            f"用户问题：{question[:500]}\n系统回答：{answer[:800]}"
        )
        resp = await client.chat.completions.create(
            model=settings.llm.model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.2,
            max_tokens=500,
        )
        raw = (resp.choices[0].message.content or "") if resp.choices else ""

        # 离线任务无 live exchange tracer：为本次 LLM 调用开独立 Langfuse trace
        from app.observability.langfuse_client import record_standalone_generation

        _usage = getattr(resp, "usage", None)
        record_standalone_generation(
            "fact_extraction_llm",
            model=settings.llm.model,
            input=prompt,
            output=raw,
            prompt_tokens=getattr(_usage, "prompt_tokens", 0) or 0,
            completion_tokens=getattr(_usage, "completion_tokens", 0) or 0,
            metadata={"conversation_id": conversation_id, "exchange_id": exchange_id},
        )
        facts = parse_extraction_response(raw)
        if not facts:
            return {"conversation_id": conversation_id, "status": "no_facts"}

        write = await FactMemoryStore().insert_many(
            conversation_id, facts, exchange_id, user_key=user_key
        )
        logger.info(
            "user facts appended",
            conversation_id=conversation_id,
            extracted=len(facts),
            inserted=write.inserted,
            superseded=write.superseded,
            duplicates=write.duplicates,
        )
        return {
            "conversation_id": conversation_id,
            "status": "ok",
            "inserted": write.inserted,
            "superseded": write.superseded,
            "duplicates": write.duplicates,
        }

    try:
        return run_async(_do())
    except Exception as e:
        logger.error(
            "user facts extraction failed",
            error=str(e),
            conversation_id=conversation_id,
            exc_info=True,
        )
        # P0-6：抽取失败（LLM/DB 抖动）退避重试，避免用户事实永久丢失。
        raise self.retry(exc=e) from e


@celery_app.task(
    bind=True,
    name="chat.prune_user_facts",
)
def task_prune_user_facts(self) -> dict:
    """全局事实记忆保留期清理（beat 定时，隐私数据生命周期）"""
    from app.config import get_settings

    settings = get_settings()
    if not settings.fact_memory.enabled:
        return {"status": "skipped_disabled"}

    async def _do() -> dict:
        from app.memory.facts import FactMemoryStore

        removed = await FactMemoryStore().prune_expired(settings.fact_memory.retention_days)
        return {"status": "ok", "removed": removed}

    try:
        return run_async(_do())
    except Exception as e:
        logger.error("user facts prune failed", error=str(e), exc_info=True)
        raise


@celery_app.task(
    bind=True,
    name="chat.generate_session_title",
)
def task_generate_session_title(self, conversation_id: str, question: str, answer: str) -> dict:
    """异步生成会话标题（B5：从流式请求收尾中移出，避免 LLM 调用阻塞 SSE 收尾）。

    仅当会话标题仍等于原始问题时才生成（避免覆盖用户手动重命名）；
    标题是锦上添花，任何失败都降级为放弃，不重试、不抛异常。
    """
    from app.common.llm_client import get_chat_client
    from app.config import get_settings
    from app.infra.model_fallback import ModelFallbackManager

    logger.info("task generate session title started", conversation_id=conversation_id)

    async def _do():
        from app.db.session import get_session_factory

        sf = get_session_factory()
        if sf is None:
            raise RuntimeError("Session factory not initialized")
        async with sf() as session:
            from app.chat.store import ConversationArchiveStore

            store = ConversationArchiveStore(session)
            current = await store.get_session(conversation_id)
            if not current or current.title != question:
                return None  # 已被用户重命名或会话不存在，跳过

            settings = get_settings()
            if not settings.llm.model:
                return None
            fallback = ModelFallbackManager(client=get_chat_client())
            title_prompt = (
                "基于以下对话内容，生成一个简短精准的会话标题（不超过 30 个字），"
                "直接输出标题，不要多余内容：\n"
                f"用户：{question[:200]}\n助手：{answer[:300]}"
            )
            title_resp = await fallback.chat_completion(
                model=None,
                messages=[{"role": "user", "content": title_prompt}],
                max_tokens=64,
                temperature=0.3,
            )
            # content 可能为 None（如思考模式吞掉 max_tokens），先兜底再清洗
            title_content = title_resp.choices[0].message.content or ""
            title = title_content.strip().strip('"').strip("'")[:256]

            # 离线任务：为本次标题生成开独立 Langfuse trace
            from app.observability.langfuse_client import record_standalone_generation

            _usage = getattr(title_resp, "usage", None)
            record_standalone_generation(
                "session_title_llm",
                model=getattr(title_resp, "model", None) or settings.llm.model,
                input=title_prompt,
                output=title,
                prompt_tokens=getattr(_usage, "prompt_tokens", 0) or 0,
                completion_tokens=getattr(_usage, "completion_tokens", 0) or 0,
                metadata={"conversation_id": conversation_id},
            )
            if title:
                await store.update_session_title(conversation_id, title)
            return title

    try:
        result = run_async(_do())
        logger.info(
            "task generate session title completed", conversation_id=conversation_id, title=result
        )
        return {"conversation_id": conversation_id, "title": result}
    except Exception as e:
        logger.warning("session title generation failed", error=str(e), exc_info=True)
        return {"conversation_id": conversation_id, "title": None}


@celery_app.task(
    bind=True,
    name="chat.evaluate_dataset_item",
    max_retries=2,
    default_retry_delay=5,
)
def task_evaluate_dataset_item(self, dataset_id: int) -> dict:
    """对一个数据集条目跑完整对话并打分，写入评测结果。

    Args:
        dataset_id: 数据集 ID
        item: 条目 payload（question / ground_truth / doc_ids）

    """
    from datetime import UTC, datetime

    from sqlalchemy import select

    from app.db.models.rag_observability import RagEvaluationDataset

    logger.info(
        "task evaluate dataset item started", dataset_id=dataset_id, task_id=self.request.id
    )

    async def _generate_answer(question: str, contexts: list[str]) -> str:
        """数据集未提供 generated_answer 时，基于 contexts 现场生成一个答案。"""
        from app.common.llm_client import get_chat_client
        from app.config import get_settings

        context_text = "\n\n---\n\n".join(c for c in contexts if c)
        client = get_chat_client()
        resp = await client.chat.completions.create(
            model=get_settings().llm.model,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "请根据提供的上下文回答用户的问题。"
                        "如果上下文中没有包含足够的信息，请声明无法完全解答。"
                        "请保持回答清晰且直接。"
                    ),
                },
                {"role": "user", "content": f"问题：{question}\n\n上下文：\n{context_text}"},
            ],
            temperature=0.2,
        )
        return resp.choices[0].message.content or ""

    async def _do_eval():
        from app.db.session import get_session_factory

        sf = get_session_factory()
        if sf is None:
            raise RuntimeError("Session factory not initialized")

        async with sf() as session:
            stmt = select(RagEvaluationDataset).where(RagEvaluationDataset.id == dataset_id)
            dataset = (await session.execute(stmt)).scalar_one_or_none()
            if not dataset:
                raise ValueError(f"Dataset {dataset_id} not found")

            # 1. 获取评估所需的参数
            import json
            from decimal import Decimal

            contexts: list[str] = json.loads(dataset.contexts) if dataset.contexts else []

            # 2. 如果之前没有生成的答案，利用 LLM 根据上下文生成一个临时答案
            generated_answer = dataset.generated_answer
            if not generated_answer:
                generated_answer = await _generate_answer(dataset.question, contexts)
                dataset.generated_answer = generated_answer

            # 3. 真实评分（与离线脚本同源，避免再次依赖已废弃的 stub 服务）
            from app.observability.metrics.pipeline import EvaluationPipeline

            logger.info("rag metric evaluation started", dataset_id=dataset_id)
            metric_results = await EvaluationPipeline.with_ground_truth().run(
                question=dataset.question,
                answer=generated_answer,
                contexts=contexts,
                ground_truth=dataset.ground_truth,
            )
            score_map = {r.metric_name: r.value for r in metric_results}
            scores = {f"{name}_score": value for name, value in score_map.items()}

            # 4. 写入真实分数
            def _dec(metric: str) -> Decimal | None:
                value = score_map.get(metric)
                return Decimal(str(value)) if value is not None else None

            dataset.faithfulness_score = _dec("faithfulness")
            dataset.answer_relevancy_score = _dec("answer_relevancy")
            dataset.context_precision_score = _dec("context_precision")
            dataset.context_recall_score = _dec("context_recall")
            dataset.answer_correctness_score = _dec("answer_correctness")

            eval_details = {
                "scores": score_map,
                "diagnostics": {
                    r.metric_name: {
                        "value": r.value,
                        "reason": r.reason,
                        "metadata": r.metadata,
                    }
                    for r in metric_results
                },
            }
            dataset.status = 2  # 已评估
            dataset.eval_message = json.dumps(eval_details, ensure_ascii=False, default=str)
            dataset.evaluated_at = datetime.now(UTC)
            await session.commit()

            return {"dataset_id": dataset_id, "scores": scores, "status": "completed"}

    try:
        result: dict = run_async(_do_eval())
        logger.info("task evaluate dataset item completed", result=result)
        return result
    except Exception as e:
        logger.error(
            "evaluate dataset item failed", dataset_id=dataset_id, error=str(e), exc_info=True
        )
        # P0-6：评测项失败重试，避免数据集永远停在未评测状态。
        raise self.retry(exc=e) from e


@celery_app.task(
    bind=True,
    name="chat.run_golden_experiment",
)
def task_run_golden_experiment(
    self, dataset_name: str = "rag-golden", run_name: str | None = None
) -> dict:
    """在 Langfuse Dataset 上跑 golden experiment（需 LANGFUSE_ENABLED）。

    先把 DB 里的 golden dataset 同步到 Langfuse Dataset，再用自实现 RAG metric
    作为 evaluator 跑 Experiment，结果可在 Langfuse UI 与历史 run 对比。
    """
    from app.common.llm_client import get_eval_client
    from app.config import get_settings
    from app.observability.langfuse_client import get_langfuse

    logger.info("task run golden experiment started", dataset_name=dataset_name)

    async def _do() -> dict:
        client = get_langfuse()
        if client is None:
            return {"status": "skipped_langfuse_disabled"}

        from app.db.session import get_session_factory
        from app.observability.langfuse_dataset import sync_golden_dataset
        from app.observability.langfuse_experiment import (
            build_standard_evaluators,
            make_golden_task,
            run_golden_experiment,
        )

        sf = get_session_factory()
        if sf is None:
            raise RuntimeError("Session factory not initialized")

        settings = get_settings()
        eval_llm = get_eval_client()
        model = settings.rag.evaluation_model or settings.llm.model

        async with sf() as session:
            synced = await sync_golden_dataset(session, client, dataset_name=dataset_name)

        evaluators = build_standard_evaluators(eval_llm, model)
        task = make_golden_task(eval_llm, model)
        result = await run_golden_experiment(
            client, dataset_name, task=task, evaluators=evaluators, run_name=run_name
        )
        return {
            "status": "ok",
            "synced_items": synced,
            "experiment": getattr(result, "name", None),
        }

    try:
        out: dict = run_async(_do())
        logger.info("task run golden experiment completed", result=out)
        return out
    except Exception as e:
        logger.error("golden experiment failed", error=str(e), exc_info=True)
        raise


@celery_app.task(
    bind=True,
    name="chat.reap_stuck_turns",
)
def task_reap_stuck_turns(self) -> dict:
    """P0-4：把超时仍停在 RUNNING 的轮次收敛为 FAILED（beat 定时）。"""
    from app.chat.reaper import reap_stuck_turns
    from app.config import get_settings

    timeout_minutes = int(get_settings().memory.stuck_turn_timeout_minutes)

    async def _do() -> int:
        from app.db.session import get_session_factory

        sf = get_session_factory()
        if sf is None:
            raise RuntimeError("Session factory not initialized")
        async with sf() as session:
            return await reap_stuck_turns(session, older_than_minutes=timeout_minutes)

    try:
        reaped = run_async(_do())
        return {"status": "ok", "reaped": reaped}
    except Exception as e:
        logger.error("stuck turn reaper failed", error=str(e), exc_info=True)
        raise
