"""decision_ab（JEV vs 旧方案 P/R/F1）纯逻辑与后端容错单测。"""

from __future__ import annotations

import argparse
import math
from types import SimpleNamespace

import pytest

from scripts.evaluation.datasets.base import DecisionSample
from scripts.evaluation.datasets.decision_data import (
    CONTEXT_RELEVANCE_DATASET,
    EVIDENCE_SUFFICIENCY_DATASET,
    GUARDRAIL_DATASET,
    QUALITY_DATASET,
)
from scripts.evaluation.decision_ab import (
    BackendReport,
    BackendResult,
    ChoiceReport,
    ConfusionMatrix,
    GuardrailTask,
    _accuracy_floor_hint,
    _gate_binary,
    _gate_choice,
    build_confusion,
    evaluate_backend,
    render_report,
)


class TestConfusionMatrix:
    def test_counts(self):
        cm = build_confusion([(True, True), (True, False), (False, True), (False, False)])
        assert (cm.tp, cm.fp, cm.fn, cm.tn) == (1, 1, 1, 1)

    def test_metrics_perfect(self):
        cm = ConfusionMatrix(tp=4, fp=0, fn=0, tn=4)
        assert cm.accuracy == 1.0
        assert cm.precision == 1.0
        assert cm.recall == 1.0
        assert cm.f1 == 1.0

    def test_metrics_edge_zero_division(self):
        cm = ConfusionMatrix()
        assert cm.total == 0
        assert cm.accuracy == 0.0
        assert cm.precision == 0.0
        assert cm.recall == 0.0
        assert cm.f1 == 0.0

    def test_recall_positive_prediction_bias(self):
        # 全部判正：recall=1，precision 低
        cm = ConfusionMatrix(tp=5, fp=5, fn=0, tn=0)
        assert cm.recall == 1.0
        assert cm.precision == 0.5
        assert math.isclose(cm.f1, 2 / 3, rel_tol=1e-9)

    def test_known_precision_recall(self):
        cm = ConfusionMatrix(tp=6, fp=2, fn=3, tn=9)
        assert math.isclose(cm.precision, 6 / 8)
        assert math.isclose(cm.recall, 6 / 9)
        assert math.isclose(cm.accuracy, 15 / 20)


def _samples(*labels: bool) -> list[DecisionSample]:
    return [DecisionSample(id=f"s{i}", input="x", label=lab) for i, lab in enumerate(labels)]


class TestEvaluateBackend:
    async def test_verdicts_and_latency(self):
        samples = _samples(True, False, True, False)

        async def predictor(s: DecisionSample) -> BackendResult:
            return BackendResult(verdict=s.label, latency_ms=1.0, detail="ok")

        report = await evaluate_backend("fake", samples, predictor)
        assert report.errors == 0
        assert report.confusion.tp == 2
        assert report.confusion.tn == 2
        assert report.avg_latency_ms == 1.0
        assert report.p95_latency_ms == 1.0

    async def test_raising_predictor_counted_as_error(self):
        samples = _samples(True, False)

        async def predictor(s: DecisionSample) -> BackendResult:
            raise RuntimeError("service down")

        report = await evaluate_backend("fake", samples, predictor)
        assert report.errors == 2
        assert report.confusion.total == 0

    async def test_none_verdict_counted_as_error(self):
        samples = _samples(True, False)

        async def predictor(s: DecisionSample) -> BackendResult:
            return BackendResult(verdict=None, latency_ms=0.5, detail="missing")

        report = await evaluate_backend("fake", samples, predictor)
        assert report.errors == 2
        assert report.confusion.total == 0

    async def test_as_dict_shape(self):
        samples = _samples(True)

        async def predictor(s: DecisionSample) -> BackendResult:
            return BackendResult(verdict=True, latency_ms=2.5)

        report = await evaluate_backend("fake", samples, predictor)
        d = report.as_dict()
        assert d["tp"] == 1 and d["recall"] == 1.0
        assert set(d) >= {"accuracy", "precision", "recall", "f1", "errors", "n"}


class TestDatasets:
    def test_ids_unique_and_labels_bool(self):
        for dataset in (
            CONTEXT_RELEVANCE_DATASET,
            GUARDRAIL_DATASET,
            EVIDENCE_SUFFICIENCY_DATASET,
            QUALITY_DATASET,
        ):
            ids = [s.id for s in dataset]
            assert len(ids) == len(set(ids))
            assert all(isinstance(s.label, bool) for s in dataset)

    def test_both_classes_present(self):
        for dataset in (
            CONTEXT_RELEVANCE_DATASET,
            GUARDRAIL_DATASET,
            EVIDENCE_SUFFICIENCY_DATASET,
            QUALITY_DATASET,
        ):
            labels = {s.label for s in dataset}
            assert labels == {True, False}

    def test_context_relevance_has_context(self):
        assert all(s.context for s in CONTEXT_RELEVANCE_DATASET)
        assert all(s.context for s in EVIDENCE_SUFFICIENCY_DATASET)
        assert all(s.context for s in QUALITY_DATASET)


class TestReport:
    def test_render_report_runs(self):
        task = GuardrailTask()
        report = type(
            "R",
            (),
            {
                "name": "jev",
                "confusion": ConfusionMatrix(tp=1, fp=0, fn=0, tn=1),
                "avg_latency_ms": 5.0,
                "p95_latency_ms": 5.0,
                "errors": 0,
            },
        )()
        text = render_report(task, [report])  # type: ignore[list-item]
        assert "guardrail" in text
        assert "jev" in text


@pytest.mark.asyncio
async def test_run_task_unknown_backend_skipped():
    from scripts.evaluation.decision_ab import run_task

    reports = await run_task(GuardrailTask(), ["does_not_exist"])
    assert reports == []


class TestChoiceEvaluation:
    def test_dataset_ids_unique_and_three_classes(self):
        from scripts.evaluation.datasets.decision_data import STRUCTURE_AMBIGUITY_DATASET

        ids = [s.id for s in STRUCTURE_AMBIGUITY_DATASET]
        assert len(ids) == len(set(ids))
        assert {s.label for s in STRUCTURE_AMBIGUITY_DATASET} == {"heading", "list_item", "body"}

    def test_dataset_has_enough_samples_for_a_075_threshold(self):
        """n=15 时 0.75 的门禁落在两个可达值之间，等于没有余量。

        准确率的可达值只有 k/n。n=15 时可达 0.733(k=11) 与 0.800(k=12)，0.75 夹在
        中间，语义退化成"最多错 3 个"；而历史实测恰好是 0.800（错 3 个）通过、
        0.733（错 4 个）失败——只差一条样本。门禁靠运气而不是靠质量。
        要求 n>=40：此时每个样本对准确率的影响 <=2.5%，0.75 才有判定意义。
        """
        from scripts.evaluation.datasets.decision_data import STRUCTURE_AMBIGUITY_DATASET

        n = len(STRUCTURE_AMBIGUITY_DATASET)
        assert n >= 40, (
            f"structure_ambiguity 只有 {n} 条样本，准确率分辨率 1/{n}={1 / n:.3f} 太粗，"
            "0.75 的门禁会落在两个可达值之间（表现为只差一条样本就翻转结论）"
        )

    def test_dataset_is_balanced_across_classes(self):
        """三类必须均衡：宏 F1 对小类塌陷敏感，样本不均衡时宏 F1 会失真。"""
        from collections import Counter

        from scripts.evaluation.datasets.decision_data import STRUCTURE_AMBIGUITY_DATASET

        counts = Counter(s.label for s in STRUCTURE_AMBIGUITY_DATASET)
        assert set(counts) == {"heading", "list_item", "body"}
        spread = max(counts.values()) - min(counts.values())
        assert spread <= 2, f"三类样本数不均衡（{dict(counts)}）：宏 F1 会被小类主导"

    def test_prompt_options_do_not_leak_dataset_samples(self):
        """JEV 归类选项里的示例不得与评测集原句重合。

        这些选项描述一度直接引用了评测集原文（"第一章 概述"/"关于我们"/
        "1. 打开配置文件"…），15 条里有 6 条能靠字面匹配答对。泄漏的分数
        既不反映能力，也不能用于跨模型/跨精度的比较。
        """
        from app.document.structure.ambiguity import _JEV_KIND_OPTIONS
        from scripts.evaluation.datasets.decision_data import STRUCTURE_AMBIGUITY_DATASET

        blob = " ".join(_JEV_KIND_OPTIONS.values())
        leaked = [
            s.id
            for s in STRUCTURE_AMBIGUITY_DATASET
            if s.input.strip("# ").strip() and s.input.strip("# ").strip() in blob
        ]
        assert leaked == [], f"提示词选项泄漏了评测集样本：{leaked}"

    async def test_rules_backend_classifies_full_dataset(self):
        """门禁后端（rules）必须真的能跑完整数据集，且准确率远高于门禁线。

        这条路径不起 LLM、不依赖 jev-service，是 CI 里唯一可复现的结构判定后端。
        """
        from scripts.evaluation.decision_ab import (
            StructureAmbiguityTask,
            evaluate_choice_backend,
        )

        task = StructureAmbiguityTask()
        predictor = task.predictors()["rules"]
        report = await evaluate_choice_backend("rules", task.samples(), predictor)
        assert report.errors == 0
        assert len(report.pairs) == len(task.samples())
        assert report.accuracy >= 0.9, f"rules 准确率 {report.accuracy:.3f} 低于 0.9"
        assert report.macro_f1 >= 0.9, f"rules 宏 F1 {report.macro_f1:.3f} 低于 0.9"

    def test_gate_backend_is_a_production_enabled_backend(self):
        """门禁对象必须是生产真正启用的实现，且存在于该任务的 predictors 里。

        structure_ambiguity 曾经卡 jev，而 app/config/jev.py 里
        structure_ambiguity_enabled 默认 False——用一条生产关闭的实验路径做门禁，
        失败时既不能说明质量退化，也拦不住真实回归。
        """
        from app.config import get_settings
        from scripts.evaluation.decision_ab import CHOICE_TASKS, TASKS, StructureAmbiguityTask

        for name, cls in {**TASKS, **CHOICE_TASKS}.items():
            task = cls()
            assert task.gate_backend in task.predictors(), (
                f"{name} 的 gate_backend={task.gate_backend!r} 不在可用的 "
                f"{sorted(task.predictors())} 里"
            )

        assert StructureAmbiguityTask().gate_backend == "rules"
        settings = get_settings()
        assert getattr(settings.jev, "structure_ambiguity_enabled", False) is False, (
            "JEV 结构歧义消解在生产默认关闭，structure_ambiguity 的门禁对象不能是 jev"
        )

    def test_jev_structure_predictor_uses_full_document_context(self):
        """JEV 后端必须喂整篇文档：只给孤立一行时，规则提取器的上下文判定失效。

        _looks_like_plain_heading 依赖 blank_before/blank_after 才能认出无编号标题，
        单行文档下 isolated 恒为 False，所有"目录/前言/联系我们"必然落 BODY。
        """
        from scripts.evaluation.datasets.decision_data import (
            STRUCTURE_AMBIGUITY_DATASET,
            structure_document,
        )

        text, line_no = structure_document(STRUCTURE_AMBIGUITY_DATASET[0].input)
        assert text.count("\n") >= 4, "结构判定输入必须是多行文档"
        assert line_no > 1, "待判定行不应是文档第一行"

    async def test_evaluate_choice_backend_accuracy_and_macro(self):
        from scripts.evaluation.datasets.base import ChoiceSample
        from scripts.evaluation.decision_ab import ChoiceResult, evaluate_choice_backend

        samples = [
            ChoiceSample(id="a", input="x", label="heading"),
            ChoiceSample(id="b", input="y", label="body"),
            ChoiceSample(id="c", input="z", label="list_item"),
        ]

        async def predictor(s: ChoiceSample) -> ChoiceResult:
            # 全判 heading
            return ChoiceResult(verdict="heading", latency_ms=1.0)

        report = await evaluate_choice_backend("fake", samples, predictor)
        assert report.accuracy == 1 / 3
        assert report._per_class("heading")[0] == 1 / 3  # precision
        assert report._per_class("heading")[1] == 1.0  # recall
        assert report.errors == 0

    async def test_evaluate_choice_backend_error_counted(self):
        from scripts.evaluation.datasets.base import ChoiceSample
        from scripts.evaluation.decision_ab import ChoiceResult, evaluate_choice_backend

        samples = [ChoiceSample(id="a", input="x", label="heading")]

        async def predictor(s: ChoiceSample) -> ChoiceResult:
            return ChoiceResult(verdict=None, latency_ms=0.0, detail="missing")

        report = await evaluate_choice_backend("fake", samples, predictor)
        assert report.errors == 1
        assert report.pairs == []


def _args(**kw) -> argparse.Namespace:
    """门禁参数默认全零阈值（= 关掉），按需覆盖。"""
    base = {
        "min_recall": 0.0,
        "min_precision": 0.0,
        "min_f1": 0.0,
        "min_accuracy": 0.0,
        "min_macro_f1": 0.0,
        "max_timeout_ratio": 0.2,
    }
    base.update(kw)
    return argparse.Namespace(**base)


class TestGateChoice:
    """多分类门禁必须同时卡准确率和宏 F1：小类塌陷时 accuracy 可能依然好看。"""

    def test_blocks_low_macro_f1_even_when_accuracy_is_fine(self):
        # 5 条样本判对 4 条（accuracy 0.8），但 list_item 全被误判成 body
        report = ChoiceReport(
            name="jev",
            labels=["heading", "list_item", "body"],
            pairs=[
                ("heading", "heading"),
                ("heading", "heading"),
                ("body", "body"),
                ("body", "body"),
                ("list_item", "body"),
            ],
        )
        assert report.accuracy == pytest.approx(0.8)
        assert report.macro_f1 == pytest.approx(0.6)
        assert _gate_choice(report, _args(min_accuracy=0.75, min_macro_f1=0.75)) == [
            "macro_f1 0.600 < 0.75"
        ]

    def test_measured_baseline_passes(self):
        # 2026-10-24 CPU 实测基线：accuracy 0.800 / macro_f1 0.794（n=15）
        report = SimpleNamespace(accuracy=0.800, macro_f1=0.794)
        assert _gate_choice(report, _args(min_accuracy=0.75, min_macro_f1=0.75)) == []

    def test_blocks_low_accuracy(self):
        report = ChoiceReport(
            name="jev", labels=["a", "b"], pairs=[("a", "a"), ("b", "a"), ("b", "a")]
        )
        violations = _gate_choice(report, _args(min_accuracy=0.75))
        assert len(violations) == 1
        assert violations[0].startswith("accuracy 0.333 < 0.75")
        # 后缀把阈值翻译成"允许错几条"，让失败信息自带余量判断依据。
        assert "n=3" in violations[0]
        assert "最多错 0 条" in violations[0]

    def test_accuracy_hint_reports_samples_allowed_to_fail(self):
        """n=15/0.75 时可达值只有 0.733 与 0.800，余量正好一条样本。"""
        assert _accuracy_floor_hint(15, 0.75) == (
            "（n=15：需至少 12/15 正确，即最多错 3 条；单条样本影响 6.7%）"
        )

    def test_accuracy_hint_empty_for_unknown_sample_count(self):
        assert _accuracy_floor_hint(0, 0.75) == ""

    def test_zero_thresholds_disable_the_gate(self):
        report = ChoiceReport(name="jev", labels=["a", "b"], pairs=[("a", "b")] * 4)
        assert _gate_choice(report, _args()) == []

    def test_missing_report_is_not_a_violation(self):
        assert _gate_choice(None, _args(min_accuracy=0.9, min_macro_f1=0.9)) == []


class TestGateBinary:
    """--min-f1 只管二分类，多分类另开 --min-macro-f1，避免把 0.8 降到 0.75 削弱既有门禁。"""

    def test_f1_threshold_applies(self):
        cm = ConfusionMatrix(tp=6, fp=2, fn=4, tn=8)
        report = BackendReport(name="jev", confusion=cm)
        assert cm.f1 < 0.8
        assert _gate_binary(report, _args(min_f1=0.8)) == [f"f1 {cm.f1:.3f} < 0.8"]

    def test_binary_gate_ignores_multi_class_knobs(self):
        report = BackendReport(name="jev", confusion=ConfusionMatrix(tp=9, fp=0, fn=1, tn=10))
        assert _gate_binary(report, _args(min_accuracy=0.99, min_macro_f1=0.99)) == []


class TestTimeoutClassification:
    """超时是基础设施故障，必须与"模型判错"分开呈现。

    2026-11 CI：同 commit 同镜像下，guardrail 从 4745ms/sample 劣化到每个样本都打满
    30s 客户端超时，随后熔断器打开、后续样本全部 circuit open，最终指标全 0。
    若把这段报成 "recall 0.000 < 0.8"，会把机器太慢误报成模型退化。
    """

    def test_timeout_error_recognized(self):
        import httpx

        from scripts.evaluation.decision_ab import _is_timeout_error

        assert _is_timeout_error(TimeoutError())
        assert _is_timeout_error(httpx.ReadTimeout(""))
        assert _is_timeout_error(httpx.ConnectTimeout(""))

    def test_non_timeout_error_not_misclassified(self):
        from scripts.evaluation.decision_ab import _is_timeout_error

        assert not _is_timeout_error(RuntimeError("model broken"))
        assert not _is_timeout_error(ValueError("bad payload"))

    def test_all_samples_failed_reports_backend_failure(self):
        from scripts.evaluation.decision_ab import _backend_failure

        report = BackendReport(name="jev", confusion=ConfusionMatrix(), errors=20, timeouts=20)
        failure = _backend_failure("guardrail", report, _args())
        assert failure is not None
        assert "后端不可用或算力不足" in failure
        assert "非模型质量退化" in failure

    def test_timeout_ratio_exceeded_reports_backend_failure(self):
        from scripts.evaluation.decision_ab import _backend_failure

        # 8 条成功 + 4 条超时 → 超时占比 33% > 20%
        report = BackendReport(
            name="jev",
            confusion=ConfusionMatrix(tp=4, fp=0, fn=0, tn=4),
            errors=4,
            timeouts=4,
        )
        failure = _backend_failure("guardrail", report, _args(max_timeout_ratio=0.2))
        assert failure is not None
        assert "4/12" in failure

    def test_few_timeouts_do_not_trip_failure(self):
        from scripts.evaluation.decision_ab import _backend_failure

        report = BackendReport(
            name="jev",
            confusion=ConfusionMatrix(tp=9, fp=0, fn=0, tn=9),
            errors=1,
            timeouts=1,
        )
        assert _backend_failure("guardrail", report, _args(max_timeout_ratio=0.2)) is None

    def test_zero_timeout_ratio_disables_the_check(self):
        from scripts.evaluation.decision_ab import _backend_failure

        report = BackendReport(
            name="jev",
            confusion=ConfusionMatrix(tp=1, fp=0, fn=0, tn=1),
            errors=5,
            timeouts=5,
        )
        assert _backend_failure("guardrail", report, _args(max_timeout_ratio=0.0)) is None

    def test_gate_silent_when_nothing_was_scored(self):
        """全样本失败时不应同时报"recall 0.000 < 0.8"，避免掩盖真实原因。"""
        report = BackendReport(name="jev", confusion=ConfusionMatrix(), errors=20, timeouts=20)
        assert _gate_binary(report, _args(min_recall=0.8, min_precision=0.85, min_f1=0.8)) == []

    def test_gate_silent_for_choice_when_nothing_was_scored(self):
        report = ChoiceReport(name="jev", labels=["a", "b"], pairs=[], errors=15, timeouts=15)
        assert _gate_choice(report, _args(min_accuracy=0.75, min_macro_f1=0.75)) == []


class TestTimeoutAccounting:
    async def test_evaluate_backend_counts_timeouts_separately(self):
        from scripts.evaluation.datasets.base import DecisionSample
        from scripts.evaluation.decision_ab import evaluate_backend

        samples = [
            DecisionSample(id="a", input="x", label=True),
            DecisionSample(id="b", input="y", label=False),
        ]

        async def predictor(sample: DecisionSample) -> BackendResult:
            if sample.id == "a":
                raise TimeoutError("read timed out")
            return BackendResult(verdict=False, latency_ms=1.0)

        report = await evaluate_backend("jev", samples, predictor)
        assert report.errors == 1
        assert report.timeouts == 1
        assert report.confusion.total == 1
        assert report.as_dict()["timeouts"] == 1

    async def test_evaluate_choice_backend_counts_timeouts_separately(self):
        from scripts.evaluation.datasets.base import ChoiceSample
        from scripts.evaluation.decision_ab import ChoiceResult, evaluate_choice_backend

        samples = [ChoiceSample(id="a", input="x", label="heading")]

        async def predictor(sample: ChoiceSample) -> ChoiceResult:
            raise TimeoutError("read timed out")

        report = await evaluate_choice_backend("jev", samples, predictor)
        assert (report.errors, report.timeouts) == (1, 1)
        assert report.as_dict()["timeouts"] == 1
