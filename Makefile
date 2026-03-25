# pipeline-rag 常用操作（后端与前端分开部署）
#
# 全部目标均为对 docker compose / 现有脚本的薄封装，不重复实现逻辑。
SHELL := /bin/bash

BACKEND_COMPOSE  := docker compose -f docker-compose.yml
OBS_COMPOSE      := docker compose -f docker-compose.yml -f docker-compose.observability.yml --profile observability
FRONTEND_COMPOSE := docker compose -f docker-compose.frontend.yml

.DEFAULT_GOAL := help

.PHONY: help init build up up-obs down down-all restart logs ps shell verify test test-integration \
        test-cov lint format format-check typecheck check check-all hooks config-check eval-gate eval-check eval-ab \
        obs-up obs-down obs-logs \
        jev-up jev-logs jev-lock \
        fe-build fe-up fe-down fe-restart fe-logs fe-check fe-lint fe-test fe-a11y \
        up-all clean reset

help: ## 显示所有可用命令
	@grep -hE '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

init: ## 首次：从模板生成 .env（已存在则不覆盖）
	@test -f .env || (cp .env.example .env && echo "已生成 .env，请填写密钥后再执行 make up")
	@test -f .env && echo ".env 就绪"

# ── 质量门禁与测试 ──────────────────────────────────────────────────────────
lint: ## 代码风格与规范检查 (ruff check)
	uv run ruff check .

format: ## 自动格式化代码 (ruff format)
	uv run ruff format .

format-check: ## 代码格式校验 (ruff format --check)
	uv run ruff format --check .

typecheck: ## 静态类型检查 (mypy：主应用 + jev 微服务)
	uv run mypy app jev_service

test: ## 运行单元测试
	uv run pytest tests/unit -q

test-cov: ## 单元测试 + 覆盖率（下限见 pyproject fail_under）
	uv run pytest tests/unit -q --cov=app --cov-report=term-missing:skip-covered

test-integration: ## 运行集成测试（需要本地数据库环境就绪）
	uv run pytest tests/integration -q

check: lint format-check typecheck test-cov ## 本地全量质量门禁（推代码前必跑）

# check 与 check-all 的分工：check 是"改后端必跑"，只覆盖 Python 侧；
# check-all 追加前端（类型/规范/单测）与 compose 语法。历史上 check 既不含
# config-check 也不含前端，导致本地绿而 CI 红（CI 两者都跑）。
check-all: check config-check fe-check ## check + 前端 + compose 语法（对齐 CI）

# 与 CI 同一套 pin：ruff/mypy 版本取自 uv.lock 与 .pre-commit-config.yaml，
# 装了 hook 之后提交时跑 ruff/mypy，推送时额外跑快速用例，避免"本地绿 / CI 红"。
hooks: ## 安装 git hooks（pre-commit + pre-push，与 CI 同源）
	@if [ -n "$$(git config --get core.hooksPath)" ]; then \
		echo "core.hooksPath 已设置为 '$$(git config --get core.hooksPath)'，pre-commit 会拒绝安装。"; \
		echo "若该路径已失效（例如指向被删除的目录），先执行： git config --unset core.hooksPath"; \
		exit 1; \
	fi
	uv run pre-commit install --install-hooks
	uv run pre-commit install --hook-type pre-push

# 需要 PG(postgres/pgvector) + ES 两个后端；CI 的 retrieval-gate job 用 service 容器起。
eval-gate: ## 检索回归门禁（chunk_id 口径 R@5；不含 LLM judge）
	uv run python -m scripts.evaluation.runner --round gate --retrieval-only --no-rewrite \
		--channels both --gold-file evals/golden/gold_llm.json --min-recall-ids 0.90

# 报告门禁：校验**已有报告**的指标是否达标。缺指标或 provenance=simulated 一律 FAIL。
# 注意：scripts/demo/simulated_offline_eval.py 产出的报告会被这里拒收（这是设计）。
eval-check: ## 校验评测报告是否达标（缺指标即失败）
	uv run python scripts/evaluation/gate_check.py $(if $(REPORT),--report $(REPORT),)

# --jev-timeout / --max-timeout-ratio 与 CI 保持一致：本地 CPU 上 5 问题批量前向
# 也可能超过 30s，超时过多时报 BACKEND FAILURE（算力不足）而不是 GATE FAILED（模型退化）。
eval-ab: ## JEV 决策 A/B 门禁（--require-jev：服务不可达即失败，不再静默通过）
	uv run python -m scripts.evaluation.decision_ab --all --backends jev,rules \
		--min-recall 0.8 --min-precision 0.85 --min-f1 0.8 \
		--min-accuracy 0.75 --min-macro-f1 0.75 --require-jev \
		--jev-timeout 180 --max-timeout-ratio 0.2

config-check: ## 校验全部 Docker Compose 配置文件语法
	@$(BACKEND_COMPOSE) config >/dev/null && echo "✓ docker-compose.yml OK"
	@$(FRONTEND_COMPOSE) config >/dev/null && echo "✓ docker-compose.frontend.yml OK"
	@$(OBS_COMPOSE) config >/dev/null && echo "✓ docker-compose.observability.yml OK"
	@docker compose -f docker-compose.yml -f docker-compose.override.yml config >/dev/null && echo "✓ docker-compose.override.yml OK"

# ── 后端 ────────────────────────────────────────────────────────────────────
build: ## 构建全部后端业务镜像 (app, jev, elasticsearch)
	$(BACKEND_COMPOSE) build

up: ## 启动后端栈（幂等；等价 ./bin/deploy.sh）
	./bin/deploy.sh

up-obs: ## 启动后端栈 + Langfuse 可观测性
	./bin/deploy.sh --with-observability

jev-up: ## 构建并启动 JEV 决策服务（含开发 override）
	$(BACKEND_COMPOSE) -f docker-compose.override.yml up -d --build jev-service

jev-logs: ## 跟踪 JEV 决策服务日志
	$(BACKEND_COMPOSE) logs -f --tail=100 jev-service

# jev_service 不是 uv 项目（无 pyproject/uv.lock），依赖靠 requirements.txt + 冻结锁。
# 锁按 linux/x86_64 目标平台解析（镜像内的真实平台），改依赖后必须重新生成。
#
# --torch-backend cpu：容器固定 JEV_DEVICE=cpu，装 CUDA 轮子纯属浪费——它会拉
#   nvidia-* 全套（数 GB），把 GitHub runner 约 14GB 磁盘撑爆，导致 quality 的
#   镜像冒烟构建与 decision-ab 双双 "No space left on device"。
# --index-strategy unsafe-best-match：torch 只在 PyTorch 索引上有 CPU 轮子，
#   默认的 first-index-wins 会解析失败。
# -c constraints：钉住上一版已冻结的版本，切 CPU 轮子时其余依赖零漂移。
#
# 生成后剥掉 `--index-url https://pypi.org/simple` 一行（见下方 sed）：pip 的
# --index-url 优先级高于 PIP_INDEX_URL 环境变量，若把它写进锁文件，Dockerfile
# 里 `--build-arg PIP_INDEX_URL=清华源` 那一档就彻底失效了。只保留
# --extra-index-url，让主索引仍由构建参数决定。
#
# 锁文件不留手写注释头：uv 自己会写一行 "uv pip compile ... --torch-backend cpu"，
# 那行就是权威的生成方式；手写头在下次 make 时会被覆盖，反而误导。
JEV_LOCK := jev_service/requirements.lock.txt

jev-lock: ## 重新生成 jev_service/requirements.lock.txt（CPU 版 torch）
	uv pip compile --python-platform x86_64-unknown-linux-gnu \
		--torch-backend cpu \
		--extra-index-url https://download.pytorch.org/whl/cpu \
		--index-strategy unsafe-best-match \
		--emit-index-url \
		-c jev_service/requirements.constraints.txt \
		jev_service/requirements.txt -o $(JEV_LOCK).tmp
	sed -e '/^--index-url https:\/\/pypi\.org\/simple$$/d' \
		-e 's|$(JEV_LOCK)\.tmp|$(JEV_LOCK)|g' \
		$(JEV_LOCK).tmp > $(JEV_LOCK)
	rm -f $(JEV_LOCK).tmp

down: ## 停止后端栈（保留数据卷）
	$(BACKEND_COMPOSE) down --remove-orphans

down-all: ## 停止后端栈 + 可观测性栈
	$(OBS_COMPOSE) down --remove-orphans || true

restart: ## 重启后端 app
	$(BACKEND_COMPOSE) restart app

logs: ## 跟踪后端全部日志
	$(BACKEND_COMPOSE) logs -f --tail=100

ps: ## 查看后端容器状态
	$(BACKEND_COMPOSE) ps

shell: ## 进入 app 容器
	$(BACKEND_COMPOSE) exec app bash

verify: ## 后端分层验证（L1-L5）
	./bin/verify-deploy.sh

# ── 可观测性（Langfuse）────────────────────────────────────────────────────
obs-up: ## 仅启动可观测性栈
	$(OBS_COMPOSE) up -d

obs-down: ## 停止可观测性栈
	$(OBS_COMPOSE) down --remove-orphans

obs-logs: ## 跟踪可观测性栈日志
	$(OBS_COMPOSE) logs -f --tail=100

# ── 前端（独立部署）────────────────────────────────────────────────────────
fe-build: ## 构建前端镜像
	$(FRONTEND_COMPOSE) build

fe-up: ## 启动前端容器（自动重建）
	$(FRONTEND_COMPOSE) up -d --build

fe-down: ## 停止前端容器
	$(FRONTEND_COMPOSE) down --remove-orphans

fe-restart: ## 重启前端容器
	$(FRONTEND_COMPOSE) restart frontend

fe-logs: ## 跟踪前端日志
	$(FRONTEND_COMPOSE) logs -f --tail=100

fe-check: ## 前端全量门禁（tsc -b + eslint + vitest，等价 frontend 的 npm run verify）
	cd frontend && npm run verify

fe-lint: ## 前端代码规范检查 (eslint)
	cd frontend && npm run lint

fe-test: ## 前端单元测试 (vitest)
	cd frontend && npm test

fe-a11y: ## 前端无障碍审计（build → preview → puppeteer 扫描 → 收尾）
	@cd frontend && npm run build
	@cd frontend && (npm run preview -- --port 4173 --strictPort >/tmp/a11y-preview.log 2>&1 & echo $$! > /tmp/a11y-preview.pid)
	@for i in $$(seq 1 40); do \
	  if curl -fsS http://localhost:4173/ >/dev/null 2>&1; then break; fi; sleep 1; \
	done
	@cd frontend && npm run audit:a11y; status=$$?; \
	  kill $$(cat /tmp/a11y-preview.pid) 2>/dev/null || true; \
	  rm -f /tmp/a11y-preview.pid; exit $$status

# ── 组合 ────────────────────────────────────────────────────────────────────
up-all: up fe-up ## 启动后端 + 前端

clean: ## 停止全部容器（保留数据卷）
	$(FRONTEND_COMPOSE) down --remove-orphans || true
	$(OBS_COMPOSE) down --remove-orphans || true
	$(BACKEND_COMPOSE) down --remove-orphans || true

reset: ## ⚠️ 停止全部并删除数据卷（数据不可恢复）
	$(FRONTEND_COMPOSE) down --remove-orphans -v || true
	$(OBS_COMPOSE) down --remove-orphans -v || true
	$(BACKEND_COMPOSE) down --remove-orphans -v || true
