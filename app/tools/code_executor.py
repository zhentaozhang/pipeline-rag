"""
Python 代码执行工具（沙箱）

在受限环境中执行 Python 代码，用于数据分析、计算、格式转换。
"""

from __future__ import annotations

import asyncio
import io
import os
import signal
import sys
import tempfile
import traceback
from contextlib import redirect_stdout
from pathlib import Path

import structlog
from langchain_core.tools import tool

logger = structlog.get_logger(__name__)

# app/tools/code_executor.py → parents[2] 是仓库根（原 app/agent/tools/ 深一层，曾是 parents[3]）
_PROJECT_ROOT = str(Path(__file__).resolve().parents[2])

_SAFE_BUILTINS: dict[str, object] = {
    "abs": abs,
    "all": all,
    "any": any,
    "ascii": ascii,
    "bin": bin,
    "bool": bool,
    "bytearray": bytearray,
    "bytes": bytes,
    "chr": chr,
    "complex": complex,
    "dict": dict,
    "divmod": divmod,
    "enumerate": enumerate,
    "filter": filter,
    "float": float,
    "format": format,
    "frozenset": frozenset,
    "hasattr": hasattr,
    "hash": hash,
    "hex": hex,
    "id": id,
    "int": int,
    "isinstance": isinstance,
    "issubclass": issubclass,
    "iter": iter,
    "len": len,
    "list": list,
    "map": map,
    "max": max,
    "min": min,
    "next": next,
    "object": object,
    "oct": oct,
    "ord": ord,
    "pow": pow,
    "print": print,
    "range": range,
    "repr": repr,
    "reversed": reversed,
    "round": round,
    "set": set,
    "slice": slice,
    "sorted": sorted,
    "str": str,
    "sum": sum,
    "tuple": tuple,
    "zip": zip,
    "True": True,
    "False": False,
    "None": None,
}


def _check_code_safety(code: str) -> str | None:
    """检查代码安全性，返回错误信息或 None（安全）。

    这是黑名单，只能拦住已知写法；真正的隔离靠子进程 + 受限 builtins + rlimit。
    已封堵的逃逸面见 docs/engineering-notes.md「app/agent/tools/code_executor.py」。
    """
    import ast

    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return f"代码语法错误: {e}"

    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                return f"import 操作被禁止: {alias.name}"
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in (
                "exec",
                "eval",
                "compile",
                "__import__",
                "open",
                "vars",
                "getattr",
                "setattr",
                "delattr",
                "globals",
                "locals",
                "input",
            ):
                return f"危险函数被禁止: {node.func.id}"
            if isinstance(node.func, ast.Attribute) and node.func.attr in (
                "open",
                "format",
                "format_map",
                "system",
                "popen",
            ):
                return f"危险方法被禁止: {node.func.attr}"
        # 只拦"字符串 % 值"这一种；数值取模是常见合法运算（哈希、分桶）
        if (
            isinstance(node, ast.BinOp)
            and isinstance(node.op, ast.Mod)
            and isinstance(node.left, ast.Constant)
            and isinstance(node.left.value, str)
        ):
            return "字符串 % 格式化被禁止（可用 f-string 替代）"
        if isinstance(node, ast.Attribute) and node.attr in _FORBIDDEN_ATTRS:
            return f"受限属性访问被禁止: {node.attr}"

    return None


# 对象逃逸属性链：访问这些 dunder 属性可绕过白名单拿到内部对象（Popen 等）
_FORBIDDEN_ATTRS = frozenset(
    {
        "__class__",
        "__bases__",
        "__base__",
        "__mro__",
        "__subclasses__",
        "__globals__",
        "__closure__",
        "__code__",
        "__builtins__",
        "__getattribute__",
        "__setattr__",
        "__delattr__",
        "__dict__",
        "__module__",
        "__qualname__",
        "__reduce__",
        "__reduce_ex__",
        "__init_subclass__",
    }
)


def _execute_sync(code: str) -> str:
    """同步执行代码，返回输出。"""
    safety_error = _check_code_safety(code)
    if safety_error:
        return safety_error

    restricted_globals: dict[str, object] = {
        "__builtins__": _SAFE_BUILTINS,
    }

    stdout = io.StringIO()
    stderr = io.StringIO()
    original_stderr = sys.stderr
    sys.stderr = stderr

    try:
        with redirect_stdout(stdout):
            exec(code, restricted_globals)
    except MemoryError:
        return "代码执行失败: 内存超出限制 (Memory Limit Exceeded)。"
    except Exception:  # 用户代码异常写进 stderr 缓冲，作为工具结果返回
        traceback.print_exc(file=stderr)
    finally:
        sys.stderr = original_stderr

    output = stdout.getvalue()
    error = stderr.getvalue()

    if error:
        if output:
            return f"执行结果:\n{output}\n错误:\n{error}"
        return f"错误:\n{error}"
    if output:
        return output
    return "代码执行成功，无输出。"


@tool
async def code_executor(code: str, timeout: int = 10) -> str:
    """在子进程里执行受限 Python 代码并返回 stdout/结果。

    隔离靠子进程 + 受限 builtins + rlimit；黑名单只拦误用；见
    docs/engineering-notes.md「app/agent/tools/code_executor.py」。
    """
    if not code or not code.strip():
        return "代码内容不能为空。"

    # 只保留运行 Python 所需的最小环境。刻意不传 HOME / AWS_* / LLM_API_KEY 等：
    # 子进程一旦逃出黑名单，继承的环境变量就是现成的凭据。
    safe_env = {
        "PYTHONPATH": _PROJECT_ROOT,
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    # cwd 用一次性空目录，不用项目根：项目根下有 .env、data/、reports/，
    # 相对路径 `open(".env")` 之所以被拦只是因为黑名单认得 open；换成临时目录后
    # 即使黑名单被绕过，相对路径也落不到任何敏感文件上。
    with tempfile.TemporaryDirectory(prefix="code-exec-") as workdir:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            _RUNNER_CODE,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=workdir,
            env=safe_env,
            start_new_session=os.name == "posix",
        )
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(code.encode("utf-8")),
                timeout=timeout,
            )
        except TimeoutError:
            _kill_process_group(proc)
            await proc.wait()
            return f"代码执行超时（{timeout}秒），请简化计算或分段执行。"
        except Exception:
            _kill_process_group(proc)
            await proc.wait()
            logger.exception("code_executor failed", code_len=len(code), timeout=timeout)
            return "代码执行失败，请重试或简化代码。"

    stdout_text = stdout_bytes.decode("utf-8", errors="replace")
    stderr_text = stderr_bytes.decode("utf-8", errors="replace")

    if stderr_text:
        if stdout_text:
            return f"执行结果:\n{stdout_text}\n错误:\n{stderr_text}"
        return f"错误:\n{stderr_text}"
    if stdout_text:
        return stdout_text
    return "代码执行成功，无输出。"


def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    """杀掉子进程及其整个进程组（POSIX）。"""
    if proc.returncode is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, OSError):
        pass


_RUNNER_CODE = (
    "import sys\n"
    "try:\n"
    "    import resource\n"
    "    for _attr in ('RLIMIT_AS', 'RLIMIT_DATA'):\n"
    "        if hasattr(resource, _attr):\n"
    "            try:\n"
    "                _lim = getattr(resource, _attr)\n"
    "                resource.setrlimit(_lim, (256 * 1024 * 1024, 256 * 1024 * 1024))\n"
    "            except Exception:\n"
    "                pass\n"
    "    if hasattr(resource, 'RLIMIT_CPU'):\n"
    "        try:\n"
    "            resource.setrlimit(resource.RLIMIT_CPU, (8, 8))\n"
    "        except Exception:\n"
    "            pass\n"
    "    if hasattr(resource, 'RLIMIT_FSIZE'):\n"
    "        try:\n"
    "            resource.setrlimit(resource.RLIMIT_FSIZE, (10 * 1024 * 1024, 10 * 1024 * 1024))\n"
    "        except Exception:\n"
    "            pass\n"
    "except Exception:\n"
    "    pass\n"
    "from app.tools.code_executor import _execute_sync\n"
    "sys.stdout.write(_execute_sync(sys.stdin.read()))\n"
)
