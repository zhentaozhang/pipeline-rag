"""配置契约（B1-1）：`Settings` 里的每个字段都必须在生产代码里有读取点。

动机：体检发现 `chunk.*` 六个字段、`es.*_index_name`、`jev.safe_threshold` 等配置
"声明了但没人读"——改 .env 零效果，而代码里另有硬编码值在生效（同名不同义）。
这类字段既骗运维也骗 reviewer，所以做成契约测试：

1. 出现新的"死配置" ⇒ 测试失败（要么接线，要么写进 ALLOWLIST 并给理由）；
2. ALLOWLIST 里的字段一旦被接线 ⇒ 测试失败（条目必须删除，不允许僵尸豁免）；
3. 动态读取（如 `f"{group}_calls"`）单列豁免，并校验动态读取点仍在。

定义文件自身（`app/config/**`、`app/safety/config.py`、`app/observability/settings.py`）
不参与"引用"统计，否则每个字段名都因为声明而自我命中。
"""

from __future__ import annotations

import functools
import pathlib
import re

import pytest

from app.config import get_settings

_APP_ROOT = pathlib.Path(__file__).resolve().parents[4] / "app"
_DEFINITION_ONLY = {
    "app/safety/config.py",
    "app/observability/settings.py",
}

# 只被 `scripts/**` 读取的字段：在线服务不用它，但离线评测改它确实生效。
# 值 = (读取点说明, 必须能在 scripts 源码里找到的片段)。片段是硬约束：
# 哪天脚本不再读它，这条豁免自动失效，字段会重新落回 _dead_fields。
SCRIPT_ONLY: dict[str, tuple[str, str]] = {
    "llm.eval_temperature": (
        "scripts/evaluation/runner.py 的评测生成温度（评测可比性要求默认 None=用模型默认）",
        "eval_temperature",
    ),
    "rag.stage_attribution_cover_ratio": (
        "scripts/evaluation/runner.py 的阶段归因覆盖率阈值（在线链路无 attribution 代码）",
        "stage_attribution_cover_ratio",
    ),
}

# 确实没有读取点、但必须保留的字段：必须写清"为什么保留"。
ALLOWLIST: dict[str, str] = {
    # ── ES：定义文件内部消费，生产代码只读派生结果 ────────────────────────────────
    "es.index_prefix": "在 app/config/infra.py 的 _derive_index_names() 里被消费：三个 *_index_name 留空时按它派生。生产代码读的是 keyword_index_name / navigation_index_name / route_index_name，不直接读 prefix。保留：这是让运维只改一个前缀就能同时改三个索引名的入口",
}

# 动态读取豁免：字段名由 f-string 拼出来，静态扫描看不到字面量。
# 值 = (拼接模板, 必须能在生产代码中找到的片段)
DYNAMIC_READS: dict[str, tuple[str, str]] = {
    "rate_limit.chat_calls": (
        'f"{group}_calls"',
        'getattr(settings.rate_limit, f"{group}_calls", None)',
    ),
    "rate_limit.auth_calls": (
        'f"{group}_calls"',
        'getattr(settings.rate_limit, f"{group}_calls", None)',
    ),
    "rate_limit.manage_calls": (
        'f"{group}_calls"',
        'getattr(settings.rate_limit, f"{group}_calls", None)',
    ),
    "rate_limit.chat_window_seconds": (
        'f"{group}_window_seconds"',
        'getattr(settings.rate_limit, f"{group}_window_seconds", None)',
    ),
    "rate_limit.auth_window_seconds": (
        'f"{group}_window_seconds"',
        'getattr(settings.rate_limit, f"{group}_window_seconds", None)',
    ),
    "rate_limit.manage_window_seconds": (
        'f"{group}_window_seconds"',
        'getattr(settings.rate_limit, f"{group}_window_seconds", None)',
    ),
}


def _fields_of(obj: object) -> list[str]:
    model_fields = getattr(type(obj), "model_fields", None)
    if model_fields:
        return list(model_fields)
    return [name for name in vars(obj) if not name.startswith("_")]


def _is_settings_object(value: object) -> bool:
    module = type(value).__module__
    return bool(getattr(type(value), "model_fields", None)) and module.startswith(
        ("app.config", "app.safety", "app.observability")
    )


def iter_setting_paths(obj: object = None, prefix: str = "") -> list[str]:
    """递归列出所有叶子配置路径，如 `chunk.recursive_max_chars`。"""
    target = get_settings() if obj is None else obj
    paths: list[str] = []
    for name in _fields_of(target):
        value = getattr(target, name, None)
        path = f"{prefix}{name}"
        if value is not None and _is_settings_object(value):
            paths.extend(iter_setting_paths(value, path + "."))
        else:
            paths.append(path)
    return paths


@functools.cache
def _production_sources() -> dict[str, str]:
    """生产代码源码（去掉定义文件本身，以及注释和文档字符串）。

    去注释是必要的：`es.index_prefix` 之所以长期没被判死，是因为
    `app/infra/es.py:25`、`:230` 与 `app/infra/route_indexer.py:21` 的**注释**里
    各写了一遍 "按 index_prefix 派生"。裸词全文匹配把注释当成了读取点，
    而真正的消费点在 `app/config/infra.py:60-64` 的 `model_post_init`——
    那属于定义文件，不参与统计。结果就是"改 ES_INDEX_PREFIX 只影响索引名派生，
    却看起来有三个生产读取点"。
    """
    sources: dict[str, str] = {}
    for path in _APP_ROOT.rglob("*.py"):
        rel = str(path.relative_to(_APP_ROOT.parent))
        if rel.startswith("app/config/"):
            continue
        if rel in _DEFINITION_ONLY:
            continue
        sources[rel] = _strip_comments_and_docstrings(path.read_text(encoding="utf-8"))
    return sources


@functools.cache
def _script_sources() -> dict[str, str]:
    """`scripts/**` 的源码，单独统计。

    为什么不并进 `_production_sources`：被评测脚本读取的字段（`llm.eval_temperature`、
    `rag.stage_attribution_cover_ratio`）不影响在线服务行为，但也不该被报成
    "死配置"——运维跑离线评测时改它确实生效。分两档才能既不放水也不误报：
    "只有脚本读"的字段必须显式登记在 `SCRIPT_ONLY` 并写明是哪个脚本。
    """
    scripts_root = _APP_ROOT.parent / "scripts"
    sources: dict[str, str] = {}
    if not scripts_root.is_dir():
        return sources
    for path in scripts_root.rglob("*.py"):
        rel = str(path.relative_to(_APP_ROOT.parent))
        sources[rel] = _strip_comments_and_docstrings(path.read_text(encoding="utf-8"))
    return sources


def _strip_comments_and_docstrings(source: str) -> str:
    """只保留"代码里真正出现的标识符与字面量"，丢弃注释与文档字符串。

    用 AST 而不是 tokenize：Python 3.12 起 f-string 会被切成
    FSTRING_START / FSTRING_MIDDLE / FSTRING_END 多个 token，
    用 tokenize 拼接会把 `f"{group}_calls"` 拆碎，导致
    `test_dynamic_reads_are_still_dynamic` 误报模板消失。
    AST 天然不含注释，再用 `get_source_segment` 取原始文本片段，
    字面量的引号形式得以原样保留。
    """
    import ast

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source

    parts: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Name, ast.Attribute, ast.Constant, ast.Call)):
            segment = ast.get_source_segment(source, node)
            if segment:
                parts.append(segment)
        elif isinstance(node, ast.expr) and isinstance(node, ast.JoinedStr):
            # f-string（含 f"{group}_calls" 这类模板）需要整段原文
            segment = ast.get_source_segment(source, node)
            if segment:
                parts.append(segment)
    return "\n".join(parts)


@functools.cache
def _dead_fields() -> list[str]:
    """生产代码（app/**）里没有读取点的字段。只被脚本读的也算，由 SCRIPT_ONLY 豁免。"""
    blob = "\n".join(_production_sources().values())
    dead: list[str] = []
    for path in iter_setting_paths():
        field_name = path.split(".")[-1]
        if path in DYNAMIC_READS:
            continue
        if not re.search(r"\b" + re.escape(field_name) + r"\b", blob):
            dead.append(path)
    return dead


def test_no_undeclared_dead_config_fields() -> None:
    dead = [path for path in _dead_fields() if path not in ALLOWLIST and path not in SCRIPT_ONLY]

    assert not dead, (
        "以下配置字段没有任何生产读取点（改 .env 不生效）。接线，或写进 ALLOWLIST / SCRIPT_ONLY 说明理由：\n"
        + "\n".join(f"  - {path}" for path in dead)
    )


def test_script_only_fields_are_actually_read_by_scripts() -> None:
    """SCRIPT_ONLY 的字段必须真的在 scripts 里出现，否则就是拿脚本当借口。"""
    script_blob = "\n".join(_script_sources().values())
    dead = set(_dead_fields())
    for path, (reason, evidence) in SCRIPT_ONLY.items():
        assert path in dead, (
            f"{path} 已经在 app/** 里有读取点，不该再登记为 SCRIPT_ONLY（{reason}）"
        )
        assert evidence in script_blob, (
            f"{path} 声称由脚本读取，但 scripts/** 里找不到 {evidence!r}"
        )


def test_allowlist_entries_are_not_stale() -> None:
    known = set(iter_setting_paths())
    dead = set(_dead_fields())
    stale = [path for path in (*ALLOWLIST, *SCRIPT_ONLY) if path not in dead]

    for path in (*ALLOWLIST, *SCRIPT_ONLY):
        assert path in known, f"豁免表里的 {path} 已经不是配置字段了"
    assert not stale, (
        "以下字段已被接线（或已删除），请从 ALLOWLIST / SCRIPT_ONLY 移除，避免僵尸豁免：\n"
        + "\n".join(f"  - {path}" for path in stale)
    )


@pytest.mark.parametrize("path", sorted(ALLOWLIST))
def test_allowlist_entry_documents_why(path: str) -> None:
    reason = ALLOWLIST[path]

    assert len(reason.strip()) >= 10, f"{path} 的豁免理由太短，无法判断是否合理"
    assert not reason.strip().lower().startswith("todo"), f"{path} 只写了 TODO，没有说明理由"


def test_dynamic_reads_are_still_dynamic() -> None:
    blob = "\n".join(_production_sources().values())

    for path, (template, evidence) in DYNAMIC_READS.items():
        assert template in blob, f"{path} 的动态读取模板 {template!r} 已不存在"
        assert evidence in blob, f"{path} 的动态读取证据 {evidence!r} 已不存在"
