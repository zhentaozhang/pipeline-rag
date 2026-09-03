"""生效配置导出：把 Settings 树扁平化为 {点路径: 值}，并对敏感字段脱敏。

供 /manage/config/effective 与启动日志复用；脱敏规则见
docs/engineering-notes.md「app/config/effective.py」。
"""

from __future__ import annotations

import re
from typing import Any

_SECRET_KEY_PATTERNS = re.compile(
    r"(secret|password|passwd|token|api[_-]?key|access[_-]?key|credential|private[_-]?key)",
    re.IGNORECASE,
)

_REDACT_SUFFIX_LENGTH = 4


def _is_settings_object(value: object) -> bool:
    return bool(getattr(type(value), "model_fields", None))


def redact(key: str, value: Any) -> Any:
    """对单个字段值脱敏。非敏感字段原样返回。"""
    if _SECRET_KEY_PATTERNS.search(key):
        if value is None:
            return None
        text = str(value)
        if not text:
            return ""
        if len(text) <= _REDACT_SUFFIX_LENGTH:
            return "*" * len(text)
        return "*" * (len(text) - _REDACT_SUFFIX_LENGTH) + text[-_REDACT_SUFFIX_LENGTH:]
    return value


def flatten_settings(settings: object, *, redact_secrets: bool = True) -> dict[str, Any]:
    """递归展开 Settings 树为 ``{点路径: 值}`` 扁平字典。

    以叶子字段为单位展开（不含子 Settings 对象本身），键如 ``rag.final_top_k``。
    ``redact_secrets=True`` 时敏感字段只保留末 4 位。
    """
    result: dict[str, Any] = {}

    def _walk(obj: object, prefix: str) -> None:
        fields = getattr(type(obj), "model_fields", None)
        if fields is not None:
            names = list(fields)
        else:
            names = [n for n in vars(obj) if not n.startswith("_")]

        for name in names:
            value = getattr(obj, name, None)
            path = f"{prefix}{name}"
            if value is not None and _is_settings_object(value):
                _walk(value, path + ".")
            else:
                result[path] = redact(name, value) if redact_secrets else value

    _walk(settings, "")
    return result


def summary_lines(flat: dict[str, Any]) -> list[str]:
    """把扁平字典渲染成 ``key=value`` 行，供启动日志/文本输出。"""
    return [f"{k}={v!r}" for k, v in sorted(flat.items())]
