#!/bin/sh
# 容器入口：为多进程 Prometheus 指标准备 mmap 目录，然后 exec 到 CMD。
#
# 背景：uvicorn 以 `--workers 4` 运行时每个 worker 是独立进程、独立指标注册表。
# 若不启用 PROMETHEUS_MULTIPROC_DIR，`/metrics` 每次抓取只返回当前 worker 的
# 那 1/4 样本，且 Counter 值在抓取之间来回跳（看板稳定但错误）。
#
# 目录必须在进程启动前就存在且干净：prometheus_client 的 multiprocess 模式
# 会为每个 pid 写 .db 文件，残留旧文件会把已死进程的计数重复计入。
set -eu

MULTIPROC_DIR="${PROMETHEUS_MULTIPROC_DIR:-}"

if [ -n "$MULTIPROC_DIR" ]; then
    mkdir -p "$MULTIPROC_DIR"
    # 只在容器主进程启动时清一次（PID 1），避免 worker 重启时抹掉其他 worker 的数据
    if [ "$$" = "1" ]; then
        rm -f "$MULTIPROC_DIR"/*.db 2>/dev/null || true
    fi
fi

exec "$@"
