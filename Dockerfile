# 阶段 1: builder (安装依赖)
FROM python:3.12-slim AS builder

# 安装 uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

# 环境变量
# UV_PROJECT_ENVIRONMENT=/usr/local：让 uv 直接装到系统 Python 的 site-packages，
# 否则 uv sync 会建 /app/.venv，下面 COPY site-packages 会拷不到依赖。
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/usr/local \
    UV_HTTP_TIMEOUT=120 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# 仅复制依赖相关文件，利用 Docker 缓存
COPY pyproject.toml uv.lock ./

# 可选 PyPI 索引（默认官方；国内构建可传
#   --build-arg UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple）
ARG UV_DEFAULT_INDEX=https://pypi.org/simple
ENV UV_DEFAULT_INDEX=${UV_DEFAULT_INDEX}

# 安装依赖到系统环境 (不需要虚拟环境)
RUN uv sync --frozen --no-install-project

# 阶段 2: runtime (运行环境)
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# 可选 Debian apt 镜像（默认官方；国内构建可传
#   --build-arg APT_MIRROR=mirrors.tuna.tsinghua.edu.cn）
ARG APT_MIRROR=""

# 安装系统依赖 (给 unstructured 和其他解析工具用，含中文字体支持防文档乱码)
RUN if [ -n "$APT_MIRROR" ]; then \
      sed -i "s|deb.debian.org|$APT_MIRROR|g" /etc/apt/sources.list.d/debian.sources 2>/dev/null || true; \
    fi \
    && apt-get update \
    && apt-get install -y --no-install-recommends -o Acquire::Retries=3 \
    libmagic1 \
    poppler-utils \
    tesseract-ocr \
    libreoffice \
    fonts-wqy-zenhei \
    && rm -rf /var/lib/apt/lists/*

# 非 root 运行（安全基线）：固定 uid 便于宿主 Volume 权限对齐
# 提前创建用户，后续通过 COPY --chown 注入，避免在已有层上 chown -R 导致镜像层体积翻倍
RUN useradd --create-home --uid 10001 appuser && chown appuser:appuser /app

# 从 builder 复制已安装的包（基础镜像为 python:3.12-slim，路径必须是 python3.12）
COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

# 复制项目代码并直接指定所属非 root 用户
COPY --chown=appuser:appuser . /app

# 多进程 Prometheus 指标目录：10001 必须可写，否则 worker 启动即报错
RUN mkdir -p /tmp/prometheus-multiproc && chown appuser:appuser /tmp/prometheus-multiproc
ENV PROMETHEUS_MULTIPROC_DIR=/tmp/prometheus-multiproc

COPY --chmod=755 docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]

USER appuser

EXPOSE 8080

# K8s/Docker 健康探测：每 30s 检查进程存活性
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8080/health/liveness', timeout=5)"]

# 默认启动 API 服务（可通过 docker run --entrypoint 覆盖）
# --workers 4：支持多 Worker 并行，结合 Redis 会话锁与 Pub/Sub 取消广播
# --timeout-graceful-shutdown 60：SSE 长连接流式回答在发布/重启时可优雅跑完，
#   避免进行中的对话被硬断（第二轮架构评审·可以优化 5）。
# Celery Worker: docker run --entrypoint celery -A app.celery_app worker -l info -c 4
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "4", "--timeout-graceful-shutdown", "60"]
