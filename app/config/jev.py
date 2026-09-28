"""
JEV 本地 System 1 判断模型服务配置
"""

import logging

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.config.base import _ENV_FILE

logger = logging.getLogger(__name__)

# 这 5 个 flag 决定"评测指标由谁判定"。按产品约束，评测必须锁定单一强 LLM 裁判：
# JEV 与 LLM 双裁判会让指标失去可比性（不同裁判的满分/尺度不同），因此这里默认关，
# 且即便 env 里写成 true 也会被强制降级并告警（见 model_validator）。
_EVALUATION_FLAGS = (
    "faithfulness_eval_enabled",
    "answer_relevancy_enabled",
    "answer_correctness_enabled",
    "context_precision_enabled",
    "context_recall_enabled",
)


class JEVSettings(BaseSettings):
    """JEV 本地服务全局配置"""

    # 服务地址（如果在同一 Docker 网络中为 http://jev-service:8080，本地调试为 http://localhost:8085 或 http://localhost:8080）
    base_url: str = "http://localhost:8085"

    # 各环节独立开关（支持随时无缝回退到旧实现）
    guardrail_enabled: bool = True  # M2: 安全护栏深度检测
    intent_detection_enabled: bool = True  # M3/M4: 意图分类与分流
    navigation_intent_enabled: bool = True  # M5: 文档导航意图识别
    # 引用真实性审计：默认关。实测（24 题 + 48 例标定）JEV 路径 p50 3.73s / 准确率 0.840，
    # LLM 审计 p50 0.78s / 准确率 1.000；且真实多条款回答的分数集中在 0.4 附近，
    # 只能升级给 LLM，等于白花 2~4s。保留该开关以便在"高置信引用"场景做加速档。
    citation_verify_enabled: bool = False  # M6: 引用真实性审计（JEV 加速档，默认关）
    faithfulness_eval_enabled: bool = False  # M7: 忠实度评测（禁止 JEV 接管，见 _EVALUATION_FLAGS）
    answer_relevancy_enabled: bool = False  # M8: 答案相关性评测（禁止 JEV 接管）
    answer_correctness_enabled: bool = False  # M8b: 答案正确性评测（禁止 JEV 接管）
    context_precision_enabled: bool = False  # M9: 检索精度评测（禁止 JEV 接管）
    context_recall_enabled: bool = False  # M9: 检索召回评测（禁止 JEV 接管）
    structure_ambiguity_enabled: bool = False  # 文档结构歧义消解（A/B 实测 JEV acc 0.73 < LLM 1.00，默认走 LLM；开启后 JEV 加速但精度下降）
    evidence_sufficiency_enabled: bool = True  # 纠错检索：证据充分性判定（noul）
    quality_eval_enabled: bool = True  # 回答质量审核（score）
    injection_semantic_enabled: bool = True  # 语义注入补充检测（noul）
    output_semantic_enabled: bool = True  # 输出语义泄露/有害补充检测（noul）
    tool_risk_semantic_enabled: bool = True  # 工具调用参数级风险（noul）

    @model_validator(mode="after")
    def _evaluation_is_llm_only(self) -> "JEVSettings":
        """评测类 flag 一律强制关闭：老 .env 里写着 true 也不能让 JEV 接管判分。"""
        forced = [name for name in _EVALUATION_FLAGS if getattr(self, name)]
        if forced:
            logger.warning(
                "JEV evaluation flags forced off (evaluation is LLM-judge only): %s",
                ",".join(forced),
            )
            for name in forced:
                setattr(self, name, False)
        return self

    # 关键判定阈值
    # B1-3（双轨开关合一）：权威字段是 SafetySettings.jev_safe_threshold（app/safety/config.py），
    # 本字段是历史同义字段，作为其缺失时的兜底被 app/orchestrator/guardrails.py::_risk_cutoff 读取。
    safe_threshold: float = 0.50  # 安全判断阈值 (>= 视为安全)
    citation_confidence_threshold: float = 0.60  # 引用置信度阈值 (>= 视为证据支持)

    # 置信度带（cascade）：JEV 仅在高置信时直接决策，落入灰区则升级到既有 LLM/规则通道。
    # 护栏（yes=有风险）：有风险概率 >= high 才高置信拦截；判 no 且概率 <= low 视为高置信无风险；
    #                    其余（灰区 / 低置信 yes / 分布分裂）视为不确定 -> 升级，安全侧永不静默降级。
    guardrail_review_low: float = 0.35
    guardrail_review_high: float = 0.65
    # 引用核验（noul 为"证据支持"概率）：>= citation_confidence_threshold 视为高置信支持、
    # 跳过 LLM 审计；低于阈值的**一律**升级给 LLM 判定，绝不由 1.5B 模型直接给用户扣
    # "引用不支持"的帽子。理由（2026-10-18 标定，48 例确定性样本）：grounded 最低 0.01、
    # fabricated 最高 0.52，AUC 0.974 但没有阈值能把两类分开 —— JEV 能筛、不能判。
    # 历史字段 citation_review_low 已删除：它声明了却零读取，留在 Settings 里
    # 会让人以为调 JEV_CITATION_REVIEW_LOW 能改核验口径（实际改不动）。

    # 单次 system_one 调用超时 (秒)。
    # 2026-11 标定：一次 guardrail 判定要问 5 个问题（4 类风险 + injection），
    # 健康态 x86 CPU 上实测 4.7s，但算力抖动时会到 30s 以上（本地 arm64 实测 35s）。
    # 原默认 30.0 正好卡在劣化态耗时以内：请求被记成 ReadTimeout → 累计 5 次后熔断器
    # 打开 → 后续全部 circuit open → 指标全 0，看起来像模型质量崩了，实为超时太紧。
    # 60.0 = 健康态的 12 倍余量，同时仍给单请求延迟一个上界；离线评测（make eval-ab / CI）
    # 会通过 --jev-timeout 显式放宽到 180。
    timeout_seconds: float = 60.0

    model_config = SettingsConfigDict(env_prefix="JEV_", env_file=_ENV_FILE, extra="ignore")
