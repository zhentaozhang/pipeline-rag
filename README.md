<div align="center">
  <h1>pipeline-rag</h1>
  <p><strong>私有知识库问答与 AI Agent 平台</strong></p>

  <p>
    <a href="#项目简介">项目简介</a> |
    <a href="#功能概览">功能概览</a> |
    <a href="#架构">架构</a> |
    <a href="#关键设计">关键设计</a> |
    <a href="#快速开始">快速开始</a> |
    <a href="#构建与验证">构建与验证</a>
  </p>

  <p>
    <img src="https://img.shields.io/badge/Python-3.11%20%7C%203.12-3776AB?logo=python&style=flat-square" alt="Python">
    <img src="https://img.shields.io/badge/FastAPI-0.115-009688?logo=fastapi&style=flat-square" alt="FastAPI">
    <img src="https://img.shields.io/badge/LangGraph-1.2-1C3C3C?logo=langchain&style=flat-square" alt="LangGraph">
    <img src="https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&style=flat-square" alt="PostgreSQL">
    <img src="https://img.shields.io/badge/Elasticsearch-8.13-005571?logo=elasticsearch&style=flat-square" alt="Elasticsearch">
    <img src="https://img.shields.io/badge/React-19-61DAFB?logo=react&style=flat-square" alt="React">
    <img src="https://github.com/zhentaozhang/pipeline-rag/actions/workflows/ci.yml/badge.svg" alt="CI">
  </p>
</div>

## 项目简介

pipeline-rag 是一个面向企业内部文档的知识库问答平台。用户提问后，系统先在编排层判断这个问题该不该检索、该检索哪里，再走双通道召回与精排，最后生成带引用的回答；需要多步推理时交由 Supervisor 拆解成子任务并发执行。

平台解决三类问题：

- **上下文精度**：父子切块、双通道 RRF、证据闸门，避免把无关片段塞进 Prompt。
- **任务复杂**：9 阶段编排中能短路的就地短路，需要拆解的交 Supervisor。
- **判断成本**：护栏、意图、引用审计这些判断类调用不再走大模型，改由本地 1.5B 模型单次前向给出结论。

## 功能概览

- **对话编排**：9 阶段 Pipeline，护栏、闲聊、路由可尽早短路；产出 `ExecutionPlan` 后按需进入 Supervisor 分解。
- **知识召回**：PGVector 向量与 Elasticsearch BM25 双通道并发召回，RRF 融合后精排，再过证据闸门。
- **文档接入**：本地目录、zip、批量上传、S3 连接器、网页连接器；解析到索引的每一步都由 Celery 任务链驱动。
- **多 Agent**：LangGraph Supervisor 任务分解，拓扑分层并发，结果汇总。
- **长期记忆**：滑动窗口保留近期原文，超出部分异步压缩成结构化摘要，`summary_version` CAS 乐观锁防并发脏写。
- **引用溯源**：回答附 chunk、章节与原文，前端可展开定位。
- **本地判断**：护栏、意图、引用审计、证据充分性、质量审核、评测走本地单次前向，替代 LLM-as-Judge。
- **多租户**：JWT 加 JTI 即时吊销，会话与文档按租户隔离，管理端与聊天端 token 分 audience。
- **可观测性**：自研 Trace 将 span 树落库，另有 Prometheus 指标，可选上报 Langfuse 或 OpenTelemetry。

## 架构

```text
Chat SPA · Admin 后台 · 飞书机器人
  └─ FastAPI 接入层    JWT · Lua 限流 · 会话租约 · SSE
       ├─ 编排层       9 阶段 Pipeline → ExecutionPlan
       │                 └─ Supervisor 任务分解 → Executor Registry
       ├─ 执行层       RAG / Agent / Graph / Clarification / Refusal
       ├─ 文档流水线   解析 → 切块 → 向量化 → 索引 · Celery 任务链
       └─ 判断服务     JEV System 1 · 独立微服务 · 本地推理

存储
  MySQL 8        元数据、父块、消息
  PGVector       子块向量
  Elasticsearch  BM25 检索
  Redis 7        缓存、锁、限流
  MinIO          原件
  Neo4j 5        目录树，可选
```

### 请求链路

```text
提问
  → 接入层验签、限流、会话租约
  → 9 阶段编排：历史 → 时效 → 护栏 → 校验 → 闲聊 → 改写 → 路由 → 导航 → 组装计划
        ├─ 命中护栏、闲聊、澄清 → 就地短路，不进检索
        └─ 继续 → ExecutionPlan
  → 执行器：双通道召回 → RRF 融合 → 精排 → 证据闸门 → 子块回填父块
  → 组装 Prompt，含摘要、窗口原文、证据 → 流式生成
  → 引用校验 → 落库 trace → SSE 收尾
```

数据库操作收敛为请求首尾两段短事务，SSE 推流期间不占连接。

## 关键设计

**9 阶段就地短路**

历史、时效、护栏、校验、闲聊、改写分流、路由、导航、组装计划。违规直接拒答，闲聊走轻量直答，意图模糊触发澄清。不需要检索的请求不进 RAG，省掉一整轮召回与生成。

**两阶段父子切块**

父块按文档结构切分，目标 800 字，存 MySQL，供完整上下文投喂；子块在父块内部递归切到 512 Token，上限 1024，存 PGVector 与 ES，供高精度检索。命中子块后按 `parent_block_id` 回填父块，回填内容按 `parent_evidence_max_chars` 截断，父块查询带进程内 LRU 缓存与 TTL 淘汰。

**双通道 RRF**

向量与词法通道并发召回，按排名位次做 RRF 融合，默认 k 取 30，避开两路分数量纲不一致的问题，再经精排与证据闸门过滤。

**JEV 本地判断**

独立微服务，模型为 Qwen2.5-1.5B-Instruct，单次前向读 logits 输出 Noul、Choice、Score 三类强类型结论。统一入口 `jev_decide`，逐环节开关；灰区或服务不可达时按配置回退大模型、规则或拒答，失败方向显式可选。

**分层记忆**

窗口内保留原文，滑出的轮次异步压缩为结构化摘要。摘要是对原始 exchange 的派生视图，真源永远是原始轮次；写入走 CAS，并发压缩不会互相覆盖。

**安全纵深**

输入侧做 PII 与注入检测，编排侧做规则加 JEV 语义护栏，输出侧做过滤，工具侧做风险分级与沙箱执行，沙箱用 AST 白名单加 `setrlimit` 限制资源。

## 技术栈

| 层 | 选型 |
|:---|:---|
| 后端 | Python 3.11 / 3.12、FastAPI、LangGraph 1.2、SQLAlchemy 2.0 async |
| 存储 | MySQL 8.4、PostgreSQL 16 与 PGVector、Elasticsearch 8.13 与 IK 分词、Redis 7.2、MinIO、Neo4j 5 可选 |
| 异步任务 | Celery 与 Redis |
| 判断决策 | JEV System 1，Qwen2.5-1.5B，本地推理 |
| 文档解析 | Unstructured、MarkItDown、MinerU、trafilatura |
| 可观测性 | 自研 Trace、Prometheus、structlog、可选 Langfuse 与 OTel |
| 评估 | 自实现 RAGAS 指标，含 faithfulness、relevancy、precision、recall、correctness |
| 前端 | React 19、TypeScript、Vite、Zustand、Tailwind CSS 4、React Router 7 |
| 测试与门禁 | pytest、ruff、mypy、vitest，覆盖率下限 70% |

## 项目结构

```text
pipeline-rag/
├── app/
│   ├── api/             REST 路由与 SSE 接口
│   ├── bootstrap/       启动装配
│   ├── orchestrator/    9 阶段 Pipeline、Supervisor、意图改写与路由
│   ├── executors/       执行器集群
│   ├── rag/             检索通道、RRF 融合、精排、父块提升、Prompt 组装
│   ├── chat/            会话服务、滑动窗口、摘要压缩与记忆策略
│   ├── document/        解析、父子切块、连接器、向量化、索引与任务链
│   ├── manage/          管理端编排
│   ├── memory/          跨会话事实记忆
│   ├── agent/           LangGraph ReAct Agent
│   ├── tools/           联网搜索、RAG 检索、受限代码执行
│   ├── mcp/             SkillRegistry 与 FastMCP Server
│   ├── safety/          输入输出过滤、PII、工具风险分级
│   ├── observability/   自研 Trace、Prometheus 指标、OTel
│   ├── contracts/       跨层 DTO
│   ├── common/          文本、时间、分页、LLM 客户端等公共原语
│   ├── config/          分层配置
│   ├── db/              ORM 模型、会话、仓储
│   ├── infra/           ES、PG、Redis、MinIO、Neo4j 适配与熔断
│   └── eventbus/        进程内事件总线
├── jev_service/         JEV System 1 判断微服务
├── frontend/            React SPA，含用户端与 Admin 控制台
├── tests/               单元测试与集成测试
├── scripts/             评测、基准与运维脚本
├── bin/                 部署与分层验证脚本
└── docker-compose*.yml  容器编排
```

## 快速开始

### 环境

| 工具 | 版本 |
|:---|:---|
| Python | 3.11 / 3.12 |
| uv | 最新稳定版 |
| Docker Compose | 最新稳定版 |
| Node.js | 20+ |

### 启动

```bash
cp .env.example .env

# 后端栈：mysql、postgres、elasticsearch、redis、minio、app、celery
./bin/deploy.sh

# 前端容器
docker compose -f docker-compose.frontend.yml up -d frontend

# 分层健康检查，依次验证容器、应用、基础设施、业务链路、指标
./bin/verify-deploy.sh
```

表结构不需要手动迁移。启动时 `ensure_schema()` 按 ORM 模型幂等建出缺失的表与索引，已存在的结构一律不动，多 worker 启动用 MySQL 具名锁串行化。

### 本地开发

```bash
uv sync                              # 安装依赖
uv sync --extra full-parsing         # 可选：unstructured 完整解析通道

uv run uvicorn app.main:app --reload --port 8080
uv run celery -A app.celery_app worker -l info -c 4     # 异步任务
uv run celery -A app.celery_app beat -l info            # 定时任务
```

前端：

```bash
cd frontend
npm install
npm run dev
```

### 访问入口

| 入口 | 地址 |
|:---|:---|
| API 服务 | `http://localhost:8080` |
| API 文档 | `http://localhost:8080/docs` |
| Prometheus 指标 | `http://localhost:8080/metrics` |
| Chat | `http://localhost:5173` |
| Admin | `http://localhost:5173/admin` |
| 前端容器 | 由 `FRONTEND_PORT` 指定，默认 80 |

### JEV 判断服务

默认不启动。需要本地判断能力时：

```bash
make jev-up
make jev-logs
```

模型默认 `Qwen/Qwen2.5-1.5B-Instruct`，设备与精度由 `JEV_DEVICE` 与 `JEV_DTYPE` 控制。CPU 且无 AVX512-BF16 时 `auto` 会选择 float32，因为 bf16 在该环境下需软件模拟，实测慢六倍以上。

### 主要配置

| 变量 | 说明 |
|:---|:---|
| `SECURITY_MULTI_TENANT_ENABLED` | 多租户隔离，默认开；开启时 `/api/chat/**` 强制 JWT |
| `JWT_ADMIN_AUDIENCE` / `JWT_CHAT_AUDIENCE` | 管理端与聊天端 token audience，互相不可冒用 |
| `CHAT_CACHE_ENABLED` / `CHAT_CACHE_TTL_HOURS` | 响应缓存开关与 TTL，默认关，24 小时 |
| `RAG_USER_MEMORY_ENABLED` | 跨会话事实记忆，默认关 |
| `JEV_*` | 判断服务地址、逐环节开关、不可达时的失败方向 |
| `CONNECTOR_S3_*` / `CONNECTOR_WEB_*` | S3 与网页连接器 |
| `FEISHU_*` | 飞书机器人渠道 |
| `MINERU_*` | 复杂版式解析增强，失败自动降级 |
| `LANGFUSE_*` / `OTEL_*` | 可观测性上报，默认关 |

完整清单见 `.env.example`。

## 构建与验证

```bash
# 后端门禁：ruff、format-check、mypy、单测、覆盖率下限
make check

# 加上前端与 compose 语法校验，等价 CI
make check-all

# 单独执行
uv run ruff check . && uv run ruff format --check .
uv run mypy app jev_service
uv run pytest tests/unit -q --cov=app
uv run pytest tests/integration -q      # 需要 Docker 基础设施

# 前端
cd frontend && npm run verify           # tsc -b、eslint、vitest
```

分层依赖的跨层约定写在 `pyproject.toml` 的包间允许表。改完包结构后可以跑：

```bash
uv run python scripts/check_layering.py
```

输出包级双向依赖与模块级环，用于确认重构没有引入新的反向依赖。

JEV 决策 A/B 门禁：

```bash
make eval-ab        # 服务不可达即失败，不静默通过
```
