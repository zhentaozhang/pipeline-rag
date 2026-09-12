"""文档处理与检索流水线参数（分块、结构解析、RAG、记忆、Celery 等）。"""

from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

from app.config.base import _ENV_FILE


class CelerySettings(BaseSettings):
    """Celery 异步任务配置"""

    broker_url: str = "redis://localhost:6379/1"
    result_backend: str = "redis://localhost:6379/2"

    model_config = SettingsConfigDict(env_prefix="CELERY_", env_file=_ENV_FILE, extra="ignore")


class FactMemorySettings(BaseSettings):
    """用户事实记忆（企业制度问答默认关闭；确保规章解释客观严肃，避免个人偏好污染标准答案）"""

    enabled: bool = False  # 默认关（企业规章一致性与隐私合规要求）；开启后抽取/检索才生效
    extract_sample_rate: float = 1.0  # 抽取采样率（每轮是否触发异步抽取）
    retrieval_top_k: int = 3  # 注入 prompt 的相关记忆条数
    retrieval_distance_threshold: float = (
        0.70  # 余弦距离阈值（<=此值视为相关；余弦距离 = 1 - cosine_similarity）
    )
    update_threshold: float = 0.92  # 相似度高于此值视为完全重复（去重，不追加）
    max_facts: int = 200  # 单会话事实条数上限（超出先淘汰已作废行、再按最旧）
    inject_max_tokens: int = 400  # 记忆注入的硬上限（估算 token；超出的条目按距离从尾部丢弃）
    retention_days: int = 180  # 全局保留期（edit_time 早于此删除；0=不限）

    model_config = SettingsConfigDict(
        env_prefix="RAG_USER_MEMORY_", env_file=_ENV_FILE, extra="ignore"
    )


class RAGSettings(BaseSettings):
    """RAG 检索参数"""

    enabled: bool = True
    # 默认值与 .env.example 对齐（宽召回：单通道 50 → 融合 50 → 最终 8）。
    # 避免"未提供 .env 的部署/CI"回落到过窄的候选池（原 5/5/6/5）。
    vector_top_k: int = 50
    keyword_top_k: int = 50
    # 关键词通道查询宽严度：ES multi_match 的 minimum_should_match。
    # 默认值与历史行为一致；调松可扩大候选池（用 hard85 配对 bootstrap 判定收益）。
    # 查询文本选源：question=干净问句（默认）；retrieval_query=旧行为（问题+jieba 关键词长串）
    keyword_query_source: str = "question"
    # multi_match(operator=or) 的最低命中比例；"2<60%"=命中数<2 时全匹配，否则 60%
    keyword_minimum_should_match: str = "1<30%"
    # ES 零命中时是否回退 PG 全表 LIKE。默认保行为（true），但它是无索引全表扫描，
    # 高并发下应关闭；关掉后该子查询只由向量通道兜底（实测关键词通道召回贡献为 0）。
    keyword_pg_fallback_enabled: bool = True
    # 回落查询的语句级超时（毫秒）。回落 SQL 是 chunk_text LIKE '%词%'，前导通配符
    # 无法走索引 → 全表扫描；没有语句超时的话，它会在 ES 抖动期间占满 asyncpg 连接池，
    # 并把共用的 pg 熔断器打到 OPEN，连带向量通道一起不可用。
    keyword_pg_fallback_timeout_ms: int = 3000
    # 回落专用熔断器：连续失败 N 次后直接跳过回落（降级路径不能拖垮主链路）
    keyword_pg_fallback_failure_threshold: int = 3
    keyword_pg_fallback_recovery_seconds: float = 30.0
    candidate_top_k: int = 50
    # 组席宽度（最终进入 Prompt 的父块数）。8 → 16 的依据来自漏斗归因：
    # 向量池已覆盖 97.3% 的 gold，损失全部发生在"父块提升 → top-k 截断"这一刀。
    # evals/golden/det_a.json(k=8) → trunc_k12/trunc_k16.json（85 题 retrieval-only）：
    #   R@final_k_ids 0.8831 → 0.9173(k=12) → 0.9462(k=16)，McNemar 仅新胜 8/78，p=0.0078
    #   R@5_ids 0.8543 不变、MRR_ids 0.8138 → 0.8170（尾部加宽不扰动头部排序）
    # 预算无压力：该语料父块正文均值约 270 字符，20 块也只有 ~5.5k，低于 20000 预算。
    final_top_k: int = 16
    min_vector_similarity: float = 0.55
    keyword_score_ratio: float = 0.35
    # RRF 融合参数（P1）：k 越小越强调单路排名靠前的候选；权重控制双通道相对影响力。
    # 企业规章切块精准场景下推荐 k=30，更能凸显单通道 Top-1 优势。
    rrf_k: int = 30
    rrf_vector_weight: float = 1.0
    rrf_keyword_weight: float = 1.0
    context_window_safety_margin: float = 0.15
    prompt_budget_total: int = 20000
    prompt_budget_per_subquestion: int = 8000
    # PromptBudget 计数口径：chars=字符数（历史行为，稳定）；tokens=token 估算（CJK 感知
    # _estimate_tokens，中文 1 字≈1/1.5 token，可把可用上下文放大约 1.5 倍，属独立优化，
    # 需 A/B 评估质量/成本权衡后再转正）。默认 chars 保持既有线上行为。
    prompt_budget_unit: Literal["chars", "tokens"] = "chars"
    parent_evidence_max_chars: int = 4000
    # 同一父块命中多个子块时，保留 score 最高的几个（B2-6）。原状只留 rank-1，
    # 与"父块上下文回填"的初衷相反：用户只看到父块里一段被截断的文本。
    parent_children_keep: int = 2
    # 父块级重排：在父块提升之后再对 top-N 父块打一次分，让重排看到"最终喂给 LLM
    # 的文本"而不是子块（此前打分对象 ≠ 生成对象，是设计缺陷）。
    # 85 题 retrieval-only（final_top_k=16，evals/golden/trunc_k16.json → pr08_k16.json）：
    #   MRR_ids 0.8170 → 0.8428（+2.57pp，配对 bootstrap CI[+0.7,+5.1]pp，显著）
    #   nDCG@5_ids 0.8018 → 0.8210（显著）、R@5_ids 0.8543 → 0.8650（方向为正、不显著）
    #   R@final_k_ids 0.9462 不变（只重排头部，未打分尾部保持原序）
    #   检索 p50 742ms → 939ms（+197ms）
    # top_n=8 与 20 的效果相同但更快；top_n=50 会把空父块提上来，实测显著变差。
    parent_rerank_enabled: bool = True
    parent_rerank_top_n: int = 8
    parent_rerank_max_chars: int = 2000
    # 父块分与子块分的混合权重：1.0 = 纯父块分，0.0 = 纯子块分（等价于只重排子块）。
    parent_rerank_blend: float = 1.0
    # 单条引用渲染上限（P1）：此前硬编码 1100，导致父块预算(2200/4000)在实际 Prompt 中失效。
    reference_snippet_max_chars: int = 2000
    # 评测裁判可见上下文上限（与生成侧预算对齐，避免"裁判看到的证据 < 模型看到的证据"）。
    eval_context_max_chars: int = 20000
    # 召回归因覆盖判定阈值（诊断用，可配）。
    stage_attribution_cover_ratio: float = 0.35
    # 向量通道门限：默认绝对阈值；>0 时改用相对阈值 top_score*ratio（生产由 .env 开启 0.35）。
    # 向量相对门限：保留 top_similarity*ratio 以上的命中。0.35 为 .env / .env.example 的
    # 运行真值；hard85 实测关掉(0)差异不显著（R@5 −0.0043, p=0.913），故沿用 0.35
    # 以保持单一真值与既有线上行为一致。
    vector_relative_ratio: float = 0.35
    vector_near_miss_ratio: float = 0.85
    # R1 条件重排：第一阶段 top-1 相似度 >= 该值时跳过重排（0=关闭）。
    rerank_skip_min_similarity: float = 0.0
    # R2 rank-1 保护：重排后若第一阶段首候选被降级、但其重排分与新榜首差距 <= margin，则恢复其榜首。
    rerank_rank1_guard_enabled: bool = True
    rerank_rank1_guard_margin: float = 0.15
    # D3 不变量（默认开）：重排阈值若把证据集砍到 final_top_k 以下，自动跳过阈值并告警。
    # 防止"阈值误配 → 上下文饥饿 → 召回坍塌"（实测曾导致 R@10 0.837→0.733）。
    rerank_filter_starvation_guard_enabled: bool = True
    # 单通道抓取安全上限（解除写死 50 限制）
    max_channel_top_k: int = 100
    # 通道开关：关闭向量通道可做"纯关键词"离线验证（零外部调用）。
    vector_channel_enabled: bool = True
    planning_history_max_chars: int = 1600
    answer_history_max_chars: int = 1000
    # 更深候选池(50)+更宽重排(top_n=10)下放宽通道/子问题超时，避免静默降级。
    channel_timeout_ms: int = 8000
    sub_question_timeout_ms: int = 20000
    keyword_channel_enabled: bool = True
    max_sub_questions: int = 4
    no_evidence_reply: str = "当前没有从已接入文档中检索到足够证据，暂时不能给出可靠结论。"
    stream_timeout_seconds: int = 600
    # SSE 注释帧心跳间隔（秒）：长思考/工具执行期间避免中间代理与移动网络按空闲断开。
    # 注释帧（": keep-alive"）不是业务事件 → 不占断线续传序号；0 表示关闭。
    sse_heartbeat_seconds: float = 15.0
    answer_system_prompt: str = ""
    answer_max_chars: int = 0  # 回答长度上限（0=不限；>0 时 prompt 注入简明约束，D 项 A/B）
    # 证据对齐合同（078 生成侧）：要求"数值必带引用、多条款题逐条对齐、查不到就说查不到"。
    # 与 app/chat/answer_grounding.py 的确定性校验配套（后者判负，前者减少触发）。
    answer_grounding_contract_enabled: bool = True
    citation_verify_enabled: bool = (
        True  # 017 生成侧：引用验证器（每轮 1 次轻量 LLM 自检引用-证据对应）
    )
    citation_verify_parallel_enabled: bool = (
        True  # P1-c：引用校验与质量自审并发预跑（False 回退串行）
    )
    route_candidate_embed_cache_enabled: bool = True  # P2：路由候选 route_text 嵌入内容哈希缓存
    # 查询向量进程内缓存 TTL（秒）。<=0 = 永不过期（仅 LRU 淘汰）。默认 3600s
    # 平衡"重复查询省 embedding 调用"与"换模型/语料漂移后旧向量失效"。
    embedding_cache_ttl_seconds: float = 3600.0
    rewrite_enabled: bool = True
    rewrite_history_turns: int = 4
    rewrite_temperature: float = 0.1
    rewrite_top_p: float = 0.3
    rewrite_thinking: bool = False
    # 在线评估：生成后对成功回答做 LLM 打分（Faithfulness/Relevancy/ContextPrecision…）。
    # 默认关：每轮额外 3~5 次 LLM 调用，成本敏感场景不背锅。
    # 启用必须同时满足 evaluation_enabled=true 且 evaluation_sample_rate>0；
    # 离线评估走 Langfuse dataset/experiment，不依赖此开关。
    evaluation_enabled: bool = False
    evaluation_model: str = ""
    evaluation_base_url: str = ""
    evaluation_api_key: str = ""
    evaluation_timeout_seconds: int = 30
    evaluation_sample_rate: float = 0.0
    # 默认关闭阈值：85 题实测 0.35 阈值使 Recall@5 从 0.8020 掉到 0.7333，
    # 阈值只应在按语料标定过 rerank 分数分布后再开启。
    rerank_min_score: float = 0.0
    # P1 相对阈值：保留 rerank_score >= top_score * ratio 的候选（默认 0.35 相对放行）。
    # 避免"整体低分区间被一刀切"造成的召回坍塌（如 0.17/0.06 全被 0.35 滤掉）。
    rerank_relative_ratio: float = 0.0
    knowledge_route_confidence_threshold: float = 0.40
    vectorize_batch_size: int = 10
    # 单个子块送 embedding 的最大 token 数。超过则截断（部分 embedding 模型上限 8192）。
    # 历史上代码用 getattr(settings.rag, "max_embedding_tokens", 8191) 读取，但字段
    # 从未在本类声明 → extra="ignore" 让 .env 里的 RAG_MAX_EMBEDDING_TOKENS 被静默丢弃，
    # 调小完全无效。
    max_embedding_tokens: int = 8191
    # P0-2: Contextual Chunking——embedding 文本附加文档名+章节路径（重索引后生效，可回退关闭）
    contextual_chunking_enabled: bool = True
    # P0-1 真 Contextual Retrieval（Anthropic 方法，默认关，需重索引才生效、可回退）：
    # 用 LLM 为每个子块生成 50~100 token 的"文档内上下文"，前置进 embedding 文本。
    # 任一环节失败自动回退到上面的"文档名+章节路径"版本，绝不阻断入库。
    contextual_llm_enabled: bool = False
    contextual_llm_model: str = ""  # 空 = 用 settings.llm.model
    contextual_llm_max_doc_chars: int = 24000  # 作为生成参考的文档正文上限
    contextual_max_tokens: int = 120  # 生成上下文的输出上限
    contextual_llm_concurrency: int = 4
    supervisor_enabled: bool = True
    # P0-1c: LLM 分解前规则预筛——仅复合/分析类/长问题触发分解，简单问题零 LLM 成本
    supervisor_rule_prefilter: bool = True
    supervisor_temperature: float = 0.1
    supervisor_max_review_retries: int = 2
    quality_enabled: bool = True
    quality_max_retries: int = 2
    # 26 例确定性样本实测（good=原文摘录，bad=跑题/空洞/自相矛盾）：
    # good 分数 3.48~9.33（均值 7.0）、bad 0.13~6.00（均值 2.2），单峰重叠区就在 6.0~6.7。
    # 阈值 7.0 → good 自动放行仅 54%；阈值 6.5 → 9/14 = 64% 且 0 个 bad 漏过。
    # 样本小，按"宁可多花一次 LLM 审核"的保守口径取 6.5。
    quality_min_score: float = 6.5
    quality_model: str = ""
    quality_check_timeout_seconds: float = 5.0
    corrective_retrieval_enabled: bool = True
    corrective_retrieval_max_rounds: int = 1
    sub_question_max_concurrency: int = 3

    model_config = SettingsConfigDict(env_prefix="RAG_", env_file=_ENV_FILE, extra="ignore")


class AgentSettings(BaseSettings):
    """Agent 安全限制 + 系统提示词"""

    max_model_calls_per_run: int = 8
    max_tool_calls_per_run: int = 6
    max_model_calls_per_session: int = 40
    max_tool_calls_per_session: int = 30
    # 单轮整体墙钟上限（秒）。service 层的超时是 per-chunk 间隔，只要持续有输出就
    # 不会触发；慢工具 + 慢模型叠加时整轮可以无限期占住 SSE 连接与 Redis 租约。
    # <=0 表示不限制（仅用于本地调试）。
    run_timeout_seconds: float = 180.0
    # 显式下传给 LangGraph 的 recursion_limit，不依赖框架默认值（默认 25 会静默截断）
    recursion_limit: int = 50
    system_prompt: str = ""

    model_config = SettingsConfigDict(env_prefix="AGENT_", env_file=_ENV_FILE, extra="ignore")


class MemorySettings(BaseSettings):
    """会话记忆配置"""

    enabled: bool = True
    strategy: Literal["none", "sliding_window", "summary_compression"] = "summary_compression"
    window_size: int = 4
    max_summary_chars: int = 1400
    max_window_chars: int = 2200
    summary_batch_size: int = 6
    max_section_items: int = 6
    max_item_length: int = 80
    # P1-mem：压缩触发的最小积压轮数。窗口内（最近 window_size 轮）原文已覆盖，
    # 只有滑出窗口的轮次才真正依赖摘要；攒够 min_overflow 轮再压，可把
    # 「每轮一次 LLM 合并调用」降到约 1/min_overflow。代价是最多 min_overflow-1 轮
    # 在后台压缩完成前短暂不可见（未摘要且不在窗口内），故默认取保守的 3。
    compression_min_overflow: int = 3
    # P0-4：僵尸轮次回收阈值。必须显著大于单轮最长执行时间（SSE 缓冲 TTL 180s），
    # 否则会把仍在生成的长任务误判为卡死。
    stuck_turn_timeout_minutes: int = 30

    model_config = SettingsConfigDict(env_prefix="MEMORY_", env_file=_ENV_FILE, extra="ignore")


class ChunkSettings(BaseSettings):
    """文档分段参数"""

    recursive_max_chars: int = 800
    recursive_overlap_chars: int = 120
    semantic_max_chars: int = 700
    semantic_min_chars: int = 240
    semantic_similarity_threshold: float = 0.18
    # 向量语义合并的余弦相似度阈值（与上面的词法 Jaccard 阈值是两套口径：
    # 余弦在 [0,1] 上通常显著高于 Jaccard，故默认值不同）。
    semantic_vector_threshold: float = 0.75
    llm_enabled: bool = False
    llm_max_chars: int = 3500
    recommend_llm_when_low_quality: bool = True
    # P0-2 粒度校准：结构解析按"每节点一块"产生大量小片段（实测受手册中位 ~99 token）。
    # 开启后把相邻小节点贪心合并到目标 token 窗口（研究推荐 256~512）。默认关，需重索引才生效。
    merge_small_sections_enabled: bool = False
    merge_target_tokens: int = 320
    merge_max_tokens: int = 512
    # P1-5 稳定 chunk ID（默认关）：开启后 chunk_id 由 (doc, role, seq, content) 内容派生，
    # 同一输入在任意次重索引后得到相同 ID，便于块级评估与版本 diff。默认 Snowflake（不变）。
    stable_chunk_id_enabled: bool = False

    model_config = SettingsConfigDict(env_prefix="CHUNK_", env_file=_ENV_FILE, extra="ignore")


class StructureParsingSettings(BaseSettings):
    """文档结构解析参数"""

    max_plain_heading_chars: int = 32
    llm_disambiguation_enabled: bool = True
    ambiguity_confidence_floor: float = 0.45
    ambiguity_confidence_ceil: float = 0.80
    max_ambiguous_signals_per_call: int = 8
    context_window_lines: int = 2

    model_config = SettingsConfigDict(env_prefix="STRUCTURE_", env_file=_ENV_FILE, extra="ignore")


class RecommendationSettings(BaseSettings):
    """推荐追问配置"""

    enabled: bool = False  # 017 决策：默认关（省 ~2s/轮，延迟敏感场景不背锅）；产品需要时 RECOMMEND_ENABLED=true 开启
    timeout_ms: int = 3000

    model_config = SettingsConfigDict(env_prefix="RECOMMEND_", env_file=_ENV_FILE, extra="ignore")


class ChatCacheSettings(BaseSettings):
    """对话响应缓存：缓存无历史上下文的确定性问答（日均 500 次企业咨询中 30%+ 命中直接返回）"""

    enabled: bool = True
    ttl_hours: int = 24

    model_config = SettingsConfigDict(env_prefix="CHAT_CACHE_", env_file=_ENV_FILE, extra="ignore")


class FeishuSettings(BaseSettings):
    """飞书机器人渠道（P3-4）：长连接事件订阅 + 卡片流式回复"""

    enabled: bool = False
    app_id: str = ""
    app_secret: str = ""
    stream_update_interval_ms: int = 500  # 卡片流式更新节流间隔（飞书更新接口有限频）
    bot_open_id: str = ""  # 可选：机器人 open_id（群聊 @ 精确判断，不配则 mentions 非空即响应）
    web_base_url: str = "http://localhost:5173"  # 平台 Web 地址（引用溯源跳转）

    model_config = SettingsConfigDict(env_prefix="FEISHU_", env_file=_ENV_FILE, extra="ignore")


class S3ConnectorSettings(BaseSettings):
    """S3 数据源连接器（公网 AWS S3 停用；本集团内网私有化环境下使用 MinIO / 本地挂载目录）"""

    enabled: bool = False
    endpoint: str = "https://s3.amazonaws.com"
    access_key: str = ""
    secret_key: str = ""
    bucket: str = ""
    prefix: str = ""  # 对象前缀过滤（如 "documents/rag/"）
    file_types: str = ".pdf,.docx,.doc,.txt,.md,.pptx,.xlsx"  # 逗号分隔扩展名
    batch_size: int = 10
    temp_dir: str = "/tmp/rag-connector-s3"

    model_config = SettingsConfigDict(
        env_prefix="CONNECTOR_S3_", env_file=_ENV_FILE, extra="ignore"
    )


class WebConnectorSettings(BaseSettings):
    """网页爬虫连接器（外网爬取停用；本集团内部知识库均为企业私有制度文档，禁止外网爬取）"""

    enabled: bool = False
    seed_urls: str = ""  # 逗号分隔种子页（无 sitemap 时从此递归发现）
    sitemap_url: str = ""  # sitemap.xml 地址（企业站标配，优先）
    max_pages: int = 50
    max_depth: int = 2  # 种子递归抓取深度
    concurrency: int = 4
    delay_seconds: float = 0.5  # 请求间隔，避免对目标站点造成压力
    respect_robots: bool = True
    user_agent: str = ""

    model_config = SettingsConfigDict(
        env_prefix="CONNECTOR_WEB_", env_file=_ENV_FILE, extra="ignore"
    )


class MinerUSettings(BaseSettings):
    """MinerU 云端解析通道（公网 SaaS 停用；遵循“模型与数据不出内网”铁律，统一采用内网 markitdown/unstructured 本地引擎）"""

    enabled: bool = False
    base_url: str = "https://mineru.net"
    api_key: str = ""
    mode: str = "agent"  # agent（免 token，≤10MB/20页）| extract（需 token，≤200MB/200页）
    timeout_seconds: int = 60
    poll_interval_seconds: int = 2
    max_poll_retries: int = 30

    model_config = SettingsConfigDict(env_prefix="MINERU_", env_file=_ENV_FILE, extra="ignore")


class RateLimitSettings(BaseSettings):
    """Redis 滑动窗口限流配置"""

    enabled: bool = True
    chat_calls: int = 10
    chat_window_seconds: int = 60
    auth_calls: int = 20
    auth_window_seconds: int = 60
    manage_calls: int = 60
    manage_window_seconds: int = 60
    # 信任的反向代理层数。0 = 不信任 X-Forwarded-For（防伪造）；
    # 直连部署保持 0；有 N 层可信反代时设为 N，将从 XFF 右侧数第 N+1 个地址作为客户端。
    trust_proxy_count: int = 0

    model_config = SettingsConfigDict(env_prefix="RATE_LIMIT_", env_file=_ENV_FILE, extra="ignore")
