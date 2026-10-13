"""模块级依赖图：检测跨包双向依赖与模块级环。

用法：
    uv run python scripts/check_layering.py            # 打印摘要 + 违规明细
    uv run python scripts/check_layering.py --json     # 机器可读

只做静态 AST 解析，不导入任何 app 模块（避免拉起配置与连接池）。
函数内 import 单独统计（level=function），它们是"懒导入绕环"，通常是错位的信号。

退出码：0 = 无新增违规；1 = 存在环（供 CI / 重构对比使用）。
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from collections import defaultdict
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent / "app"


def _iter_modules(root: Path):
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(root.parent)
        parts = list(rel.with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        yield ".".join(parts), path


def _resolve_relative(module: str, node: ast.ImportFrom) -> str | None:
    if node.level == 0:
        return node.module
    base = module.split(".")[:-1]
    up = node.level - 1
    if up > len(base):
        return None
    base = base[: len(base) - up]
    if node.module:
        base = base + node.module.split(".")
    return ".".join(base) if base else None


class ImportCollector(ast.NodeVisitor):
    def __init__(self, module: str) -> None:
        self.module = module
        self.edges: list[tuple[str, str, int, str]] = []  # (src, dst, lineno, level)
        self._depth = 0

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.edges.append((self.module, alias.name, node.lineno, self._level()))
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        target = _resolve_relative(self.module, node)
        if target:
            self.edges.append((self.module, target, node.lineno, self._level()))
            for alias in node.names:
                self.edges.append(
                    (self.module, f"{target}.{alias.name}", node.lineno, self._level())
                )
        self.generic_visit(node)

    def _level(self) -> str:
        return "function" if self._depth else "module"

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._depth += 1
        self.generic_visit(node)
        self._depth -= 1

    visit_AsyncFunctionDef = visit_FunctionDef


def _package_of(module: str) -> str:
    parts = module.split(".")
    return ".".join(parts[:2]) if len(parts) > 1 else parts[0]


def collect() -> dict:
    modules = dict(_iter_modules(APP_ROOT))
    known = set(modules)
    edges: list[dict] = []
    for module, path in modules.items():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError as exc:  # 语法错误的文件本身就该失败，直接冒泡
            raise SystemExit(f"parse failed: {path}: {exc}") from exc
        collector = ImportCollector(module)
        collector.visit(tree)
        for src, dst, lineno, level in collector.edges:
            # 只保留指向本仓 app.* 的边（含指向子模块名但未建文件的合法路径）
            if dst != "app" and not dst.startswith("app."):
                continue
            if dst not in known and not any(k.startswith(dst + ".") for k in known):
                continue
            edges.append({"src": src, "dst": dst, "line": lineno, "level": level})
    return {"modules": sorted(modules), "edges": edges}


def package_matrix(edges: list[dict]) -> dict:
    """包级：双向依赖 + 每条边的条数（区分模块级 / 函数内）。"""
    directed: dict[tuple[str, str], dict[str, int]] = defaultdict(
        lambda: {"module": 0, "function": 0}
    )
    for edge in edges:
        src, dst = _package_of(edge["src"]), _package_of(edge["dst"])
        if src == dst or dst == "app":
            continue
        directed[(src, dst)][edge["level"]] += 1
    bidirectional = []
    for (src, dst), counts in sorted(directed.items()):
        if src < dst and (dst, src) in directed:
            back = directed[(dst, src)]
            bidirectional.append(
                {
                    "a": src,
                    "b": dst,
                    "a_to_b": counts,
                    "b_to_a": back,
                    "total": sum(counts.values()) + sum(back.values()),
                }
            )
    return {"pairs": directed, "bidirectional": bidirectional}


def module_cycles(edges: list[dict], *, include_function: bool) -> list[list[str]]:
    """Tarjan SCC；返回规模 > 1 的强连通分量（即模块级环）。"""
    graph: dict[str, set[str]] = defaultdict(set)
    nodes = set()
    for edge in edges:
        if edge["level"] == "function" and not include_function:
            continue
        nodes.add(edge["src"])
        nodes.add(edge["dst"])
        graph[edge["src"]].add(edge["dst"])

    index_counter = [0]
    stack: list[str] = []
    on_stack: set[str] = set()
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    result: list[list[str]] = []

    def strongconnect(v: str) -> None:
        work = [(v, iter(sorted(graph.get(v, ()))))]
        indices[v] = lowlink[v] = index_counter[0]
        index_counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        while work:
            node, children = work[-1]
            advanced = False
            for child in children:
                if child not in indices:
                    indices[child] = lowlink[child] = index_counter[0]
                    index_counter[0] += 1
                    stack.append(child)
                    on_stack.add(child)
                    work.append((child, iter(sorted(graph.get(child, ())))))
                    advanced = True
                    break
                if child in on_stack:
                    lowlink[node] = min(lowlink[node], indices[child])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                lowlink[parent] = min(lowlink[parent], lowlink[node])
            if lowlink[node] == indices[node]:
                component = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    component.append(w)
                    if w == node:
                        break
                if len(component) > 1:
                    result.append(sorted(component))

    for node in sorted(nodes):
        if node not in indices:
            strongconnect(node)
    return sorted(result, key=lambda c: (-len(c), c[0]))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--include-function", action="store_true", help="把函数内 import 也算进环")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()

    data = collect()
    matrix = package_matrix(data["edges"])
    cycles_module = module_cycles(data["edges"], include_function=False)
    cycles_all = module_cycles(data["edges"], include_function=True)

    summary = {
        "modules": len(data["modules"]),
        "edges": len(data["edges"]),
        "bidirectional_pairs": len(matrix["bidirectional"]),
        "module_cycles": len(cycles_module),
        "module_cycles_incl_function": len(cycles_all),
    }

    if args.json:
        print(
            json.dumps(
                {
                    "summary": summary,
                    "bidirectional": matrix["bidirectional"],
                    "cycles": cycles_module,
                    "cycles_incl_function": cycles_all,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1 if cycles_module else 0

    print("== summary ==")
    for key, value in summary.items():
        print(f"  {key}: {value}")
    print("\n== 包级双向依赖 ==")
    for item in matrix["bidirectional"]:
        print(
            f"  {item['a']} <-> {item['b']}  "
            f"({item['a']}->{item['b']} module={item['a_to_b']['module']} fn={item['a_to_b']['function']}; "
            f"{item['b']}->{item['a']} module={item['b_to_a']['module']} fn={item['b_to_a']['function']})"
        )
    print("\n== 模块级环（仅模块级 import）==")
    for cycle in cycles_module:
        print(f"  [{len(cycle)}] " + " | ".join(cycle))
    if not args.quiet:
        only_fn = [c for c in cycles_all if c not in cycles_module]
        print("\n== 仅函数内 import 才成环 ==")
        for cycle in only_fn:
            print(f"  [{len(cycle)}] " + " | ".join(cycle))
    return 1 if cycles_module else 0


if __name__ == "__main__":
    sys.exit(main())
