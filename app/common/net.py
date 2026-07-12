"""网络环境规范化：剔除 httpx 无法解析的 no_proxy 条目，并返回被剔除项。

不改代理开关、不改 trust_env 语义；事故缘由见 docs/engineering-notes.md「app/common/net.py」。
"""

from __future__ import annotations

import os

import structlog

logger = structlog.get_logger(__name__)

_NO_PROXY_ENV_KEYS = ("NO_PROXY", "no_proxy")

# httpx 的 URLPattern 不接受方括号 IPv6 字面量（`[::1]` 会被解析成非法端口）。
_UNPARSEABLE_HOST_SUFFIXES = ("]",)


def _is_parseable_entry(entry: str) -> bool:
    """判断单个 no_proxy 条目能否被 httpx 解析。"""
    if not entry:
        return False
    if entry.startswith("[") and entry.endswith("]"):
        return False
    return not entry.endswith(_UNPARSEABLE_HOST_SUFFIXES)


def sanitize_no_proxy(value: str) -> tuple[str, tuple[str, ...]]:
    """清洗 no_proxy 值。

    返回 `(清洗后的值, 被剔除的条目)`。空条目与方括号 IPv6 会被剔除；
    其余条目保持原顺序与书写形式（`*.internal`、`10.0.0.0/8` 等一律不动）。
    """
    if not value:
        return "", ()

    kept: list[str] = []
    removed: list[str] = []
    for raw in value.split(","):
        entry = raw.strip()
        if _is_parseable_entry(entry):
            if entry not in kept:
                kept.append(entry)
        else:
            removed.append(entry)
    return ",".join(kept), tuple(removed)


def normalize_no_proxy_env() -> tuple[str, ...]:
    """就地清洗进程内的 NO_PROXY / no_proxy，返回已被剔除的条目。

    幂等：干净环境调用等于空操作。修正发生时打一条 warning，让环境问题在启动日志
    里可见，而不是等第一个 LLM 请求崩在库内部。
    """
    removed_all: list[str] = []
    for key in _NO_PROXY_ENV_KEYS:
        current = os.environ.get(key)
        if current is None:
            continue
        cleaned, removed = sanitize_no_proxy(current)
        if removed:
            os.environ[key] = cleaned
            removed_all.extend(removed)

    if removed_all:
        logger.warning(
            "no_proxy entries removed (unparseable by httpx)",
            removed=sorted(set(removed_all)),
            hint="请把 [::1] 改写为 ::1，否则 httpx 构造客户端时会抛 Invalid port",
        )
    return tuple(dict.fromkeys(removed_all))
