"""工具链 pin 一致性：pre-commit 与 CI 必须用同一个 ruff，且格式门禁不被前置失败掩盖。

背景：2026-10-23 的 CI 失败是 ruff format（12 个文件未格式化）。本地 pre-commit 当时是
绿的，因为 .pre-commit-config.yaml 的 rev 停在 v0.5.0，而 uv.lock 已经是 0.15.22——同一个
工具被两处独立 pin，必然再次漂移。另外 format 步骤排在 mypy/单测之前，导致纯风格失败把
5 个 mypy 错误掩盖了 6 天。这两个不变量在这里用断言固化，任何一侧被改歪 CI 立刻红。
"""

import re
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PRE_COMMIT_CONFIG = REPO_ROOT / ".pre-commit-config.yaml"
UV_LOCK = REPO_ROOT / "uv.lock"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"

RUFF_PRE_COMMIT_REPO = "https://github.com/astral-sh/ruff-pre-commit"

_REPO_ENTRY = re.compile(r"^\s*- repo:\s*(\S+)\s*$", re.MULTILINE)
_REV = re.compile(r"^\s*rev:\s*v?(\S+)\s*$", re.MULTILINE)
_HOOK_ID = re.compile(r"^\s*- id:\s*(\S+)\s*$", re.MULTILINE)


def _pre_commit_repo_block(repo: str) -> str:
    """取出某个 repo 段（到下一个 `- repo:` 或文件末尾），避免误读别的 hook。"""
    text = PRE_COMMIT_CONFIG.read_text(encoding="utf-8")
    entries = list(_REPO_ENTRY.finditer(text))
    for index, entry in enumerate(entries):
        if entry.group(1).rstrip("/") != repo.rstrip("/"):
            continue
        end = entries[index + 1].start() if index + 1 < len(entries) else len(text)
        return text[entry.start() : end]
    raise AssertionError(f"{PRE_COMMIT_CONFIG.name} 里找不到 repo: {repo}")


def _locked_ruff_version() -> str:
    lock = tomllib.loads(UV_LOCK.read_text(encoding="utf-8"))
    for package in lock.get("package", []):
        if package.get("name") == "ruff":
            return str(package["version"])
    raise AssertionError("uv.lock 里没有 ruff，请检查 ruff 是否仍在 dev 依赖中")


def test_pre_commit_ruff_rev_matches_locked_ruff() -> None:
    """pre-commit 的 ruff rev 必须等于 uv.lock 锁定的 ruff 版本。"""
    block = _pre_commit_repo_block(RUFF_PRE_COMMIT_REPO)
    rev = _REV.search(block)
    assert rev is not None, "ruff-pre-commit 段缺少 rev"
    assert rev.group(1) == _locked_ruff_version(), (
        "pre-commit 的 ruff rev 与 uv.lock 不一致："
        f"pre-commit={rev.group(1)}，uv.lock={_locked_ruff_version()}。"
        "两处 pin 漂移会让本地检查与 CI 判定分叉。"
    )


def test_ruff_hooks_use_non_legacy_ids() -> None:
    """`ruff` 已是 legacy alias，统一用 ruff-check / ruff-format。"""
    block = _pre_commit_repo_block(RUFF_PRE_COMMIT_REPO)
    assert _HOOK_ID.findall(block) == ["ruff-check", "ruff-format"]


def test_format_gate_runs_after_substantive_checks() -> None:
    """CI 里 Format check 必须排在 Unit tests 之后，避免风格失败掩盖 mypy/单测失败。"""
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    format_index = workflow.find("name: Format check (ruff)")
    unit_tests_index = workflow.find("name: Unit tests")
    mypy_index = workflow.find("name: Type check (mypy)")
    assert format_index > 0, "ci.yml 里找不到 Format check 步骤"
    assert unit_tests_index > 0, "ci.yml 里找不到 Unit tests 步骤"
    assert mypy_index > 0, "ci.yml 里找不到 Type check 步骤"
    assert format_index > unit_tests_index > mypy_index, (
        "格式门禁必须排在 mypy/单测之后：纯风格失败不应让实质检查被跳过"
    )


# ── 门禁"永不触发"与依赖漂移的回归守卫（2026-10-24）─────────────────────────
SETUP_UV = "astral-sh/setup-uv@"
JEV_REQUIREMENTS = REPO_ROOT / "jev_service" / "requirements.txt"
JEV_LOCK = REPO_ROOT / "jev_service" / "requirements.lock.txt"

_SETUP_UV_VERSION = re.compile(
    r"uses:\s*"
    + re.escape(SETUP_UV)
    + r"\S+\s*\n\s*with:\s*\n(?:\s*#.*\n)*\s*version:\s*\"([^\"]+)\""
)
_REQ_NAME = re.compile(r"^\s*([A-Za-z0-9_.\-]+)")


def test_setup_uv_pins_concrete_version() -> None:
    """CI 安装 uv 必须钉死版本：`latest` 会让某个早上 uv 升级就改变 CI 行为而仓库无 diff。"""
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    versions = _SETUP_UV_VERSION.findall(workflow)
    assert versions, "ci.yml 里没有解析到 setup-uv 的 version"
    assert all(v.lower() != "latest" for v in versions), (
        f"setup-uv 不能使用 latest：{versions}。"
        "锁解析器版本漂移会让 uv.lock 的解析结果在不同时间不一致。"
    )


def test_decision_ab_gate_is_not_permanently_skipped() -> None:
    """decision-ab 不能在只依赖仓库变量时被永久跳过（那等于"界面绿但零覆盖"）。"""
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    start = workflow.find("  decision-ab:")
    assert start > 0, "ci.yml 里找不到 decision-ab job"
    body = workflow[start : start + 1200]
    condition_start = body.find("if:")
    condition_end = body.find("runs-on:")
    assert 0 <= condition_start < condition_end, "decision-ab 缺少 if: 条件"
    condition = body[condition_start:condition_end]
    assert "github.event_name == 'schedule'" in condition, (
        "decision-ab 必须能在夜间 schedule 上真实运行，否则 JEV 质量门禁形同不存在；"
        f"当前条件：{condition.strip()}"
    )
    assert "--require-jev" in workflow, "JEV 门禁必须带 --require-jev，服务不可达时要失败而不是跳过"


def test_jev_requirements_lock_covers_every_top_level_requirement() -> None:
    """jev_service 依赖必须有冻结锁，且锁里覆盖 requirements.txt 的每个顶层依赖。"""
    assert JEV_LOCK.exists(), (
        "缺少 jev_service/requirements.lock.txt，Dockerfile 将失去可复现的依赖集"
    )
    lock_text = JEV_LOCK.read_text(encoding="utf-8")
    pinned = {
        line.split("==", 1)[0].strip().lower()
        for line in lock_text.splitlines()
        if "==" in line and not line.lstrip().startswith("#")
    }
    top_level = []
    for line in JEV_REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("-"):
            continue
        match = _REQ_NAME.match(stripped)
        if match:
            top_level.append(match.group(1).lower())
    assert top_level, "jev_service/requirements.txt 里没有解析到依赖"
    missing = [name for name in top_level if name not in pinned]
    assert not missing, f"这些依赖没被锁住（改完 requirements.txt 要跑 make jev-lock）：{missing}"


def test_jev_dockerfile_installs_from_lock_not_bare_requirements() -> None:
    """Dockerfile 必须安装冻结锁，否则 `>=` 约束会在构建时静默漂移。"""
    dockerfile = (REPO_ROOT / "jev_service" / "Dockerfile").read_text(encoding="utf-8")
    assert "requirements.lock.txt" in dockerfile, (
        "jev_service/Dockerfile 没有使用 requirements.lock.txt"
    )
    assert "pip install --no-cache-dir -r requirements.lock.txt" in dockerfile


# ── jev 锁必须是 CPU 版 torch（2026-11 持续 CI 红的根因）─────────────────────
# GitHub ubuntu-latest 只有约 14GB 可用空间。锁里一旦落回 PyPI 默认索引的
# torch，就会连带 nvidia-* / cuda-* / triton 全套（数 GB），quality 的镜像冒烟
# 构建和 decision-ab 都会 "No space left on device"——连 runner 自己写诊断日志
# 都失败，日志里只剩 BlobNotFound。容器固定 JEV_DEVICE=cpu，这些轮子纯属浪费。
_CUDA_DISTRIBUTIONS = re.compile(
    r"^(?:nvidia-[a-z0-9-]+|cuda-[a-z0-9-]+|triton|torch[c]?[u]?d[a]?[s]?[a-z]*)$"
)


def test_jev_lock_uses_cpu_torch_without_cuda_runtime() -> None:
    """锁文件必须钉住 `+cpu` 轮，且不含任何 CUDA 运行库。"""
    lock_text = JEV_LOCK.read_text(encoding="utf-8")
    torch_lines = [line for line in lock_text.splitlines() if line.lower().startswith("torch==")]
    assert torch_lines, "锁文件里没有 torch，jev_service 依赖已变异"
    assert all("+cpu" in line for line in torch_lines), (
        f"torch 必须是 CPU 轮（make jev-lock 带 --torch-backend cpu），当前：{torch_lines}。"
        "默认索引的 torch 会拉 nvidia-* 全套数 GB，直接撑爆 runner 磁盘。"
    )
    offenders = []
    for line in lock_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("-"):
            continue
        name = stripped.split("==", 1)[0].strip().lower()
        if _CUDA_DISTRIBUTIONS.match(name):
            offenders.append(name)
    assert not offenders, (
        f"锁文件里出现 CUDA/GPU 运行库：{offenders}。容器 JEV_DEVICE=cpu，"
        "这些包只占磁盘不参与计算。请确认 make jev-lock 用了 --torch-backend cpu。"
    )


def test_jev_lock_declares_pytorch_cpu_extra_index() -> None:
    """锁文件必须自带 PyTorch CPU 索引，且不能写死主索引覆盖 PIP_INDEX_URL。"""
    lock_text = JEV_LOCK.read_text(encoding="utf-8")
    assert "--extra-index-url https://download.pytorch.org/whl/cpu" in lock_text, (
        "锁文件缺 --extra-index-url https://download.pytorch.org/whl/cpu："
        "pip 无法解析到 +cpu 轮，构建会退回默认索引的 CUDA 轮"
    )
    assert "\n--index-url " not in lock_text, (
        "锁文件不能写 --index-url：pip 的 --index-url 优先级高于 PIP_INDEX_URL 环境变量，"
        "写死后 Dockerfile 的 --build-arg PIP_INDEX_URL（国内镜像源）就失效了"
    )


def test_ci_build_jobs_reclaim_disk_before_heavy_steps() -> None:
    """两个要建镜像的 job 都必须先回收 runner 磁盘。"""
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    for step in ("Build Docker images (smoke check)", "Start local JEV service"):
        index = workflow.find(f"name: {step}")
        assert index > 0, f"ci.yml 里找不到 {step} 步骤"
        preceded_by = workflow[:index]
        assert "Free disk space" in preceded_by, (
            f"{step} 之前没有 Free disk space 步骤。runner 约 14GB 空间，"
            "三个镜像 + 模型缓存会叠加爆盘"
        )


# ── 多分类门禁必须同时卡准确率与宏 F1（2026-10-24）───────────────────────────
MAKEFILE = REPO_ROOT / "Makefile"


def test_decision_ab_gate_passes_multi_class_thresholds() -> None:
    """门禁命令必须真的传 --min-accuracy / --min-macro-f1。

    只写 flag 不传值等于没门禁：2026-10-24 之前 --min-accuracy 全仓库无人传，
    多分类的宏 F1 退化（structure_ambiguity 0.794）一路放行。
    """
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    start = workflow.find("name: Decision A/B gate")
    assert start > 0, "ci.yml 里找不到 Decision A/B gate 步骤"
    command = workflow[start : workflow.find("- name:", start + 10)]
    for flag in ("--min-accuracy", "--min-macro-f1", "--min-recall", "--require-jev"):
        assert flag in command, f"decision-ab 门禁命令缺少 {flag}"
    for flag in ("--min-accuracy", "--min-macro-f1"):
        value = re.search(re.escape(flag) + r"\s+([0-9.]+)", command)
        assert value is not None, f"{flag} 没有传具体阈值，等于关闭该门禁"
        assert float(value.group(1)) > 0.0, f"{flag} 阈值必须大于 0，否则门禁永不触发"


def test_makefile_eval_ab_uses_same_thresholds_as_ci() -> None:
    """make eval-ab 与 CI 的门禁必须同源，否则本地绿/CI 红会再次分叉。"""
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    ci_start = workflow.find("name: Decision A/B gate")
    ci_command = workflow[ci_start : workflow.find("- name:", ci_start + 10)]
    makefile = MAKEFILE.read_text(encoding="utf-8")
    make_start = makefile.find("eval-ab:")
    assert make_start > 0, "Makefile 里找不到 eval-ab 目标"
    make_command = makefile[make_start : makefile.find("\n\n", make_start)]
    for flag in ("--min-recall", "--min-precision", "--min-f1", "--min-accuracy", "--min-macro-f1"):
        ci_value = re.search(re.escape(flag) + r"\s+([0-9.]+)", ci_command)
        make_value = re.search(re.escape(flag) + r"\s+([0-9.]+)", make_command)
        assert make_value is not None, f"make eval-ab 缺少 {flag}"
        assert ci_value is not None, f"CI 门禁缺少 {flag}"
        assert ci_value.group(1) == make_value.group(1), (
            f"{flag} 阈值不一致：CI={ci_value.group(1)}，make={make_value.group(1)}"
        )


# ── JEV 推理精度必须与 runner 算力匹配（2026-11 CI 回归）────────────────────────
def test_ci_does_not_hardcode_jev_dtype() -> None:
    """CI 不能把推理精度钉死，必须走 auto —— 即生产实际会走的决策路径。

    回归史：2026-11 那次 CI 回归里，CI 钉了 `JEV_DTYPE=bfloat16`，而 runner 无
    AVX512-BF16，bf16 只能软件模拟（2026-11-24 实测 1 问题 25810ms）。钉死精度还有个
    更隐蔽的代价：它绕过了 `dtype_policy.choose_cpu_dtype_name`，CI 永远测不到生产
    真正会选的 fp32 路径，策略里任何阈值错误都不会在这里暴露。

    实测（同一台 ubuntu-latest，同一镜像，1 问题 / 5 问题）：
      bfloat16  25810ms / 160359ms
      float32    4809ms /  25114ms   峰值内存 6.92GiB，无 OOM
    """
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    start = workflow.find("name: Start local JEV service")
    assert start > 0
    block = workflow[start : workflow.find("- name:", start + 10)]
    match = re.search(r'JEV_DTYPE:\s*"?([a-z0-9]+)"?', block)
    assert match is not None, (
        "Start local JEV service 步骤没有设置 JEV_DTYPE：CI 的精度必须显式声明为 auto，"
        "与 compose 生产默认值一致"
    )
    assert match.group(1) == "auto", (
        f"JEV_DTYPE 被钉成了 {match.group(1)!r}，会让 CI 绕过 dtype_policy 的自动决策。"
        "实测 bf16 在无 AVX512-BF16 的 runner 上比 fp32 慢 5.4 倍，且测不到生产路径。"
    )


def test_ci_gate_runs_the_gated_backend() -> None:
    """门禁命令必须显式包含规则后端。

    `--backends jev` 只跑 jev，而 structure_ambiguity 的 gate_backend 是 rules
    （生产链路第一阶段；JEV 那条默认关闭）。代码里 _backend_names 会强制补上
    gate_backend，但 ci.yml 显式写出来才能让日志和命令本身自解释——否则读日志的
    人只会看到 "running backend backend=jev"，无从判断门禁到底卡了谁。
    """
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    start = workflow.find("name: Decision A/B gate")
    assert start > 0
    command = workflow[start : workflow.find("- name:", start + 10)]
    match = re.search(r"--backends\s+(\S+)", command)
    assert match is not None, "门禁命令没有传 --backends"
    names = [n.strip() for n in match.group(1).split(",") if n.strip()]
    assert "rules" in names, f"门禁必须显式跑 rules 后端（当前 {names}）"


def test_ci_gate_uses_timeout_aware_options() -> None:
    """门禁命令必须传超时相关参数，才能区分"机器慢"和"模型不准"。"""
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    start = workflow.find("name: Decision A/B gate")
    assert start > 0
    command = workflow[start : workflow.find("- name:", start + 10)]
    for flag in ("--jev-timeout", "--max-timeout-ratio"):
        assert flag in command, f"decision-ab 门禁命令缺少 {flag}"


def test_ci_jev_service_infer_timeout_covers_client_timeout() -> None:
    """服务端硬超时必须 ≥ 客户端超时，否则服务还在算、客户端已经放弃。

    2026-11 失败 run 的实测：客户端 30s 超时打满，而服务端 60s 才开始报
    "JEV inference timed out after 60 seconds"——两者的差值窗口里每个请求都被
    记成 ReadTimeout 并累计到熔断阈值。
    """
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    start = workflow.find("name: Start local JEV service")
    block = workflow[start : workflow.find("- name:", start + 10)]
    server_match = re.search(r"JEV_INFER_TIMEOUT_SECONDS:\s*\"?([0-9]+)", block)
    assert server_match is not None, "Start local JEV service 没有设置 JEV_INFER_TIMEOUT_SECONDS"

    gate_start = workflow.find("name: Decision A/B gate")
    gate_block = workflow[gate_start : workflow.find("- name:", gate_start + 10)]
    client_match = re.search(r"--jev-timeout\s+([0-9.]+)", gate_block)
    assert client_match is not None, "门禁命令没有传 --jev-timeout"
    assert float(server_match.group(1)) >= float(client_match.group(1)), (
        f"服务端超时 {server_match.group(1)}s < 客户端超时 {client_match.group(1)}s："
        "服务端还在推理时客户端已放弃，失败会被误记为 ReadTimeout"
    )


def test_compose_override_does_not_shadow_jev_memory_limit() -> None:
    """override 里的资源上限必须引用同一个变量，不能写死具体数值。

    2026-11 回归：`docker-compose.override.yml` 把 jev-service 的 memory 写死成 8G。
    compose 默认会自动合并 override，写死的值把 `docker-compose.yml` 的
    `${JEV_MEMORY_LIMIT:-8G}` 完全遮住 —— 实测 `JEV_MEMORY_LIMIT=14G docker compose
    config` 解析出来仍是 8589934592，CI 里想调大内存上限的做法静默失效。
    这类"配置改了但没生效"最难排查，用断言固定。
    """
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    override = (REPO_ROOT / "docker-compose.override.yml").read_text(encoding="utf-8")

    assert "memory: ${JEV_MEMORY_LIMIT" in compose, (
        "docker-compose.yml 的 jev-service 必须用 ${JEV_MEMORY_LIMIT:-...} 形式"
    )
    assert "memory: ${JEV_MEMORY_LIMIT" in override, (
        "docker-compose.override.yml 的 jev-service 内存上限写死了具体值："
        "override 自动合并会遮住上层变量，JEV_MEMORY_LIMIT 将完全失效。"
        "请改成 memory: ${JEV_MEMORY_LIMIT:-8G}"
    )
    # 两个文件的默认值也要一致，否则"不设变量"和"设成默认值"行为不同
    defaults = re.findall(r"memory: \$\{JEV_MEMORY_LIMIT:-([0-9]+G)\}", compose + override)
    assert len(defaults) == 2, f"两处默认值应各出现一次，实际 {defaults}"
    assert defaults[0] == defaults[1], f"两处默认值不一致：{defaults}"


# ── JEV 容器 CPU 配额必须可覆盖（2026-11 CI 回归：容器起不来）────────────────────
def test_compose_jev_cpu_limit_is_overridable() -> None:
    """jev-service 的 cpus 配额必须走变量，不能写死。

    2026-11 回归：compose 写死 `cpus: "4.0"`，而 GitHub 托管 runner 只有 2 vCPU，
    docker 拒绝创建配额超过宿主核数的容器：
        Error response from daemon: range of CPUs is from 0.01 to 2.00,
        as there are only 2 CPUs available
    表现为 decision-ab 的 "Start local JEV service" 直接失败——门禁根本没跑起来，
    与模型质量、超时配置都无关。写死数值等于把部署拓扑焊死在某一种宿主规格上。
    """
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    section = compose[compose.find("  jev-service:") :]
    assert "cpus: ${JEV_CPUS" in section, (
        "docker-compose.yml 的 jev-service 必须用 ${JEV_CPUS:-...} 形式："
        "写死的 cpus 配额会在核数更少的 runner 上让 docker 直接拒绝创建容器"
    )
    assert not re.search(r'cpus:\s*"[0-9.]+"', section), (
        "jev-service 的 cpus 不应写死为带引号的字面量，请改用 ${JEV_CPUS:-4.0}"
    )
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "JEV_CPUS=" in env_example, (
        ".env.example 缺少 JEV_CPUS：本地部署与 CI 用同一套变量名，"
        "否则同样的 compose 文件在两处表现不一致"
    )


def test_ci_sets_jev_cpu_quota_and_threads() -> None:
    """CI 的 decision-ab 必须把 CPU 配额与 torch 线程数都钉到 runner 规格上。

    配额：托管 runner 是 2 vCPU，不显式下调会让容器创建失败。
    线程：torch 默认按 os.cpu_count() 取（容器里是宿主核数），超配导致线程争抢，
          前向反而更慢——这是 CPU 推理耗时抖动的主要来源之一。
    """
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    start = workflow.find("name: Start local JEV service")
    assert start > 0
    block = workflow[start : workflow.find("- name:", start + 10)]

    assert "JEV_CPUS" in block, (
        "Start local JEV service 没有设置 JEV_CPUS：托管 runner 只有 2 vCPU，"
        "沿用 compose 默认的 4.0 会让 docker 拒绝创建容器"
    )
    assert "JEV_THREADS" in block, (
        "Start local JEV service 没有设置 JEV_THREADS：torch 会按宿主核数起线程，"
        "超过 cpus 配额后线程争抢会显著拖慢前向"
    )
