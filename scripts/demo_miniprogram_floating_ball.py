#!/usr/bin/env python3
"""
scripts/demo_miniprogram_floating_ball.py

鑫恩华集团内部智能助手 - 企业 OA 小程序悬浮球端到端链路交互演示
演示内容涵盖：
1. 小程序悬浮球一键拉起与零配置会话初始化 (携带员工内网 JWT 凭证)
2. 场景 A: 制度问答首包秒开与 active 元数据过滤 (排除 2022 作废旧规，返回上海住宿 600 元标准)
3. 场景 B: 多轮短指代消歧与上下文改写 ("那如果是试用期呢？" -> 补全主谓宾)
4. 场景 C: 小程序弱网/熄屏切后台断线重连 (基于 Redis 环形缓冲区的 SSE ?resume=N 续传)
5. 场景 D: 业务数据工具调用与水平越权 (IDOR) 鉴权防御 (本人查假成功 vs 查他人被风控拦截)
"""

from __future__ import annotations

import json
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any


# ==========================================
# ANSI 终端色彩渲染
# ==========================================
class Colors:
    HEADER = "\033[95m"
    BLUE = "\033[94m"
    CYAN = "\033[96m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    BOLD = "\033[1m"
    UNDERLINE = "\033[4m"
    DIM = "\033[2m"
    RESET = "\033[0m"


def print_banner():
    banner = f"""{Colors.BOLD}{Colors.CYAN}
╔══════════════════════════════════════════════════════════════════════════════╗
║               鑫恩华集团 · 内部智能助手 (OA 小程序悬浮球端)                ║
║           端到端对话编排、元数据下推、断线续传与 IDOR 防御演示              ║
╚══════════════════════════════════════════════════════════════════════════════╝{Colors.RESET}
"""
    print(banner)


# ==========================================
# 身份模型与 ContextVar (防水平越权核心设施)
# ==========================================
@dataclass(frozen=True)
class Identity:
    tenant_id: str = "xinenhua_group"
    user_id: str = "emp_0821"
    role: str = "end_user"
    authenticated: bool = True


_current_identity: ContextVar[Identity | None] = ContextVar("current_identity", default=None)


def set_identity(ident: Identity):
    _current_identity.set(ident)


def get_identity() -> Identity:
    ident = _current_identity.get()
    return ident if ident is not None else Identity()


# ==========================================
# 业务数据查询 Skill (带 IDOR 防御)
# ==========================================
_MOCK_EMPLOYEE_DB = {
    "emp_0821": {
        "employee_id": "emp_0821",
        "name": "李敏",
        "department": "招商运营二部",
        "rank": "P5",
        "title": "园区管家",
        "park": "陈塘科创园",
        "annual_leave_remaining_days": 5.5,
        "compensatory_leave_hours": 12.0,
    },
    "emp_0002": {
        "employee_id": "emp_0002",
        "name": "陈浩（招商总监）",
        "department": "招商运营二部",
        "rank": "M3",
        "title": "总监",
        "park": "陈塘科创园",
        "annual_leave_remaining_days": 14.0,
        "compensatory_leave_hours": 0.0,
    },
}


def query_leave_balance(employee_id: str = "") -> dict[str, Any]:
    caller = get_identity()
    target_id = employee_id.strip() if employee_id else caller.user_id

    # 水平越权严格校验 (IDOR 防御)
    if caller.role != "tenant_admin" and target_id != caller.user_id:
        raise PermissionError(
            f"Horizontal Privilege Escalation (IDOR) Rejected: Caller '{caller.user_id}' "
            f"cannot inspect private leave balance of '{target_id}'."
        )

    record = _MOCK_EMPLOYEE_DB.get(target_id)
    if not record:
        raise KeyError(f"Employee {target_id} not found in HRMS database.")
    return {
        "employee_id": record["employee_id"],
        "employee_name": record["name"],
        "department": record["department"],
        "annual_leave_remaining_days": record["annual_leave_remaining_days"],
        "compensatory_leave_hours": record["compensatory_leave_hours"],
    }


def looks_like_business_query(text: str) -> bool:
    patterns = [
        r"(年假|调休|病假|事假|带薪假|假期|请假).*?(余额|还有|剩|多少)",
        r"(查|看|问).*?(年假|调休|假期|考勤)",
        r"(报销|借款|审批).*?(状态|进度|到哪|通过了吗)",
        r"(我的|查我).*?(工号|档案|职级|部门|主管)",
    ]
    return any(re.search(pat, text, re.IGNORECASE) for pat in patterns)


# ==========================================
# 模拟 SSE 环形事件缓冲区 (Redis 180s Buffer)
# ==========================================
class MockSSEStreamBuffer:
    def __init__(self, session_id: str):
        self.session_id = session_id
        self.events: list[dict] = []

    def push(self, event_type: str, data: dict) -> dict:
        event_id = len(self.events) + 1
        item = {
            "id": event_id,
            "event": event_type,
            "data": data,
            "timestamp": time.time(),
        }
        self.events.append(item)
        return item

    def get_since(self, last_event_id: int) -> list[dict]:
        return [e for e in self.events if e["id"] > last_event_id]


# ==========================================
# 模拟 Redis 响应缓存 (ChatCache 24h TTL)
# ==========================================
_REDIS_CHAT_CACHE: dict[str, dict[str, Any]] = {}


# ==========================================
# 模拟核心编排链路
# ==========================================
class MiniProgramAssistantSandbox:
    def __init__(self, tenant_id: str, user_id: str, dept: str, name: str):
        self.tenant_id = tenant_id
        self.user_id = user_id
        self.dept = dept
        self.name = name
        self.session_id = f"sess_oa_{int(time.time())}"
        self.buffer = MockSSEStreamBuffer(self.session_id)
        self.history: list[dict] = []

        set_identity(
            Identity(
                tenant_id=self.tenant_id,
                user_id=self.user_id,
                role="end_user",
                authenticated=True,
            )
        )

    def emit_sse(self, event_type: str, data: dict, delay: float = 0.04):
        envelope = self.buffer.push(event_type, data)
        json_payload = json.dumps(data, ensure_ascii=False)
        print(
            f"  {Colors.DIM}[SSE Event #{envelope['id']} - {event_type}]{Colors.RESET} {json_payload}"
        )
        if delay > 0:
            time.sleep(delay)
        return envelope

    def run_query(self, user_query: str, simulate_disconnect_after_chunk: int | None = None):
        print(f'\n{Colors.BOLD}{Colors.YELLOW}💬 用户提问: "{user_query}"{Colors.RESET}')

        # 1. 小程序首包秒开：立即发送 thinking 状态 (解决 1.5s 白屏焦虑)
        t0 = time.perf_counter()
        self.emit_sse(
            "thinking",
            {
                "stage": "intent_detection",
                "message": "正在解析集团制度与企业知识库...",
                "session_id": self.session_id,
            },
            delay=0.03,
        )

        # 2. 意图探测与任务路由
        is_business = looks_like_business_query(user_query)

        if is_business:
            self._handle_business_agent(user_query, t0)
        else:
            self._handle_policy_rag(user_query, t0, simulate_disconnect_after_chunk)

    def _handle_policy_rag(self, user_query: str, t0: float, disconnect_chunk: int | None):
        # 0. 检查单轮确定性问答响应缓存 (ChatCache)
        cache_key = f"{self.tenant_id}:{user_query.strip()}"
        if not self.history and cache_key in _REDIS_CHAT_CACHE and disconnect_chunk is None:
            cached = _REDIS_CHAT_CACHE[cache_key]
            print(
                f"  {Colors.BOLD}{Colors.GREEN}⚡ [Redis 响应缓存命中 (ChatCache)]{Colors.RESET} 命中单轮确定性制度问答缓存，0ms 跳过向量检索与大模型推理！"
            )
            self.emit_sse("reference", cached["reference"], delay=0.01)
            self.emit_sse("text", {"delta": cached["answer"]}, delay=0.01)
            elapsed = (time.perf_counter() - t0) * 1000
            self.emit_sse(
                "done",
                {"status": "success", "from_cache": True, "latency_ms": round(elapsed, 1)},
                delay=0.01,
            )
            self.history.append({"role": "user", "content": user_query})
            self.history.append({"role": "assistant", "content": cached["answer"]})
            return

        # 多轮指代消歧与上下文改写
        if "试用期" in user_query and self.history:
            rewritten_query = "试用期员工去上海出差住宿与差旅报销标准是什么？"
            print(
                f'  {Colors.BLUE}⚡ [问题改写引擎]{Colors.RESET} 触发多轮代词补全: "{rewritten_query}"'
            )
        else:
            rewritten_query = user_query

        # 检索请求构建与元数据下推 (状态过滤 status='active')
        active_filter = {"status": "active", "tenant_id": self.tenant_id}
        print(f"  {Colors.BLUE}⚡ [两路召回路由]{Colors.RESET} PGVector语义 + ES关键词检索")
        print(
            f"  {Colors.DIM}   └─ 下推过滤谓词: {active_filter} (自动过滤 14_鑫恩华已作废旧版差旅制度.md){Colors.RESET}"
        )

        # 检索结果重排与精准命中
        doc_hit = {
            "doc_id": "doc_travel_02",
            "doc_title": "02_差旅与报销管理制度.md",
            "chunk_snippet": "第二条 交通与住宿报销上限... 一线城市(上海/北京/深圳/广州): 经理级及以上 600元/间夜; 员工级 450元/间夜; 餐饮补贴 120元/天... 试用期员工差旅标准与转正后对应职级相同，但出差前需经部门总监与分管VP双重审批。",
            "relevance_score": 0.962,
        }

        # 发送检索依据
        self.emit_sse(
            "reference",
            {
                "source": doc_hit["doc_title"],
                "score": doc_hit["relevance_score"],
                "snippet": doc_hit["chunk_snippet"][:80] + "...",
            },
            delay=0.04,
        )

        # 流式输出答案
        chunks = [
            "根据集团最新发布的《02_差旅与报销管理制度.md》标准：\n",
            "1. **住宿上限**：上海属于 A 类一线城市，**经理级**住宿报销上限为 **600元/间夜**。\n",
            "2. **餐饮补贴**：按自然天发放，标准为 **120元/天**。\n",
            "3. **特殊说明**：若为试用期员工，报销标准与转正后一致，但需提前经部门总监与分管VP双重审批。",
        ]

        print(f"  {Colors.GREEN}🟢 [回答流式传输]{Colors.RESET}")
        for i, chunk in enumerate(chunks, 1):
            if disconnect_chunk is not None and i > disconnect_chunk:
                print(
                    f"\n{Colors.RED}⚠️ [网络模拟] 小程序触发弱网中断/切后台熄屏！连接在 Chunk #{disconnect_chunk} 断开。{Colors.RESET}"
                )
                return

            self.emit_sse("text", {"delta": chunk}, delay=0.05)

        # 记录会话历史
        full_ans = "".join(chunks)
        self.history.append({"role": "user", "content": user_query})
        self.history.append({"role": "assistant", "content": full_ans})

        # 若为单轮无历史问答，回写 Redis 响应缓存
        if len(self.history) == 2 and disconnect_chunk is None:
            _REDIS_CHAT_CACHE[cache_key] = {
                "reference": {
                    "source": doc_hit["doc_title"],
                    "score": doc_hit["relevance_score"],
                    "snippet": doc_hit["chunk_snippet"][:80] + "...",
                },
                "answer": full_ans,
            }

        elapsed = (time.perf_counter() - t0) * 1000
        self.emit_sse("done", {"status": "success", "latency_ms": round(elapsed, 1)}, delay=0.01)

    def _handle_business_agent(self, user_query: str, t0: float):
        print(
            f"  {Colors.BLUE}⚡ [意图路由]{Colors.RESET} 识别为内部实时业务数据查询 (0ms 绕过大模型直接路由至 Agent Skill)"
        )

        # 识别是否企图查询他人数据 (测试 IDOR)
        if "emp_" in user_query or "张总" in user_query or "陈部长" in user_query:
            target_emp = "emp_0002"
            print(
                f"  {Colors.YELLOW}🛡️ [水平越权防护]{Colors.RESET} 当前登录用户: {self.user_id}，目标查询工号: {target_emp}"
            )
            try:
                # 尝试越权调用
                query_leave_balance(employee_id=target_emp)
            except PermissionError as e:
                print(f"  {Colors.RED}🚫 [安全拦截]{Colors.RESET} 触发横向数据越权防护: {e}")
                self.emit_sse(
                    "text",
                    {
                        "delta": f"安全提示：您无权查询工号为 {target_emp} 的员工假期信息，系统已记录此次越权审计日志。"
                    },
                )
                self.emit_sse("done", {"status": "forbidden", "code": 403})
                return

        # 正常查询本人
        if "年假" in user_query or "假" in user_query:
            data = query_leave_balance()
            ans = f"您好，{data['employee_name']}（工号：{data['employee_id']}），您当前所属部门为【{data['department']}】。经 HRMS 系统核对，您今年剩余**年假：{data['annual_leave_remaining_days']} 天**，调休假：{data['compensatory_leave_hours']} 小时。"
            self.emit_sse("text", {"delta": ans})
            elapsed = (time.perf_counter() - t0) * 1000
            self.emit_sse("done", {"status": "success", "latency_ms": round(elapsed, 1)})


# ==========================================
# 主演示流程
# ==========================================
def main():
    print_banner()

    # 1. 初始化员工客户端环境 (模拟微信/钉钉小程序登录后获取的 JWT)
    print(f"{Colors.BOLD}[1. 客户端环境初始化]{Colors.RESET}")
    print("员工打开鑫恩华 OA 园区协同小程序，右下角悬浮球加载完成。")
    print(
        f"解析员工身份凭证: 租户={Colors.CYAN}xinenhua_group{Colors.RESET}, 工号={Colors.CYAN}emp_0821{Colors.RESET}, 部门=招商运营二部, 姓名=李敏"
    )

    client = MiniProgramAssistantSandbox(
        tenant_id="xinenhua_group",
        user_id="emp_0821",
        dept="招商运营二部",
        name="李敏",
    )
    print(f"分配专属会话通道: {Colors.GREEN}{client.session_id}{Colors.RESET}\n")

    # 场景 A: 制度问答与作废规章过滤
    print(f"{Colors.BOLD}{'=' * 30} 场景 A: 制度检索与作废旧规过滤 {'=' * 30}{Colors.RESET}")
    client.run_query("经理级去上海出差，住宿一晚上能报多少钱？")

    # 场景 B: 多轮上下文改写与指代消歧
    print(f"\n{Colors.BOLD}{'=' * 30} 场景 B: 多轮短指代消歧与上下文改写 {'=' * 30}{Colors.RESET}")
    client.run_query("那如果是试用期呢？")

    # 场景 C: 小程序熄屏切后台断线重连 (SSE ?resume=N)
    print(
        f"\n{Colors.BOLD}{'=' * 30} 场景 C: 小程序断网重连与 Redis 环形缓冲区续传 {'=' * 30}{Colors.RESET}"
    )
    client.run_query("经理级去上海出差，住宿一晚上能报多少钱？", simulate_disconnect_after_chunk=2)

    # 模拟客户端已接收到断开前的前两个 chunk，记下 last_event_id
    last_received_id = len(client.buffer.events)
    print(
        f"\n{Colors.BLUE}🔄 [小程序网络恢复]{Colors.RESET} 客户端记录断开前收到的最后一条事件 ID: {last_received_id}"
    )
    print(
        f"  发起断线续传请求: {Colors.CYAN}GET /api/chat/stream?session_id={client.session_id}&resume={last_received_id}{Colors.RESET}"
    )

    # 模拟在后台继续完成剩余 chunk 的推流
    chunks_remaining = [
        "2. **餐饮补贴**：按自然天发放，标准为 **120元/天**。\n",
        "3. **特殊说明**：若为试用期员工，报销标准与转正后一致，但需提前经部门总监与分管VP双重审批。",
    ]
    for chk in chunks_remaining:
        client.buffer.push("text", {"delta": chk})
    client.buffer.push("done", {"status": "success", "latency_ms": 288.5})

    missing_events = client.buffer.get_since(last_received_id)
    print(
        f"  {Colors.GREEN}✓ [Redis 环形缓冲补发成功]{Colors.RESET} 零模型重算开销，自 Redis 补发丢失的 {len(missing_events)} 条数据分块:"
    )
    for ev in missing_events:
        print(
            f"    {Colors.DIM}[Replay #{ev['id']} - {ev['event']}]{Colors.RESET} {json.dumps(ev['data'], ensure_ascii=False)}"
        )

    # 场景 D: 业务数据工具查询与 IDOR 水平越权防御
    print(
        f"\n{Colors.BOLD}{'=' * 30} 场景 D: 业务数据工具查询与 IDOR 水平越权防御 {'=' * 30}{Colors.RESET}"
    )
    print(f"{Colors.DIM}>> 测试 1: 查询本人年假数据 (合法请求){Colors.RESET}")
    client.run_query("帮我查一下我今年还剩几天年假？")

    print(f"\n{Colors.DIM}>> 测试 2: 尝试探测他人数据 (非法越权攻击){Colors.RESET}")
    client.run_query("再帮我查一下陈部长的年假（工号 emp_0002）")

    # 场景 E: 高频常见制度咨询命中 Redis 响应缓存 (ChatCache 5ms 秒回)
    print(
        f"\n{Colors.BOLD}{'=' * 30} 场景 E: 高频常见制度咨询命中 Redis 响应缓存 (ChatCache) {'=' * 30}{Colors.RESET}"
    )
    print("模拟另一个园区（8090创意园）的员工在全新独立会话中发起完全相同的制度咨询：")
    client2 = MiniProgramAssistantSandbox(
        tenant_id="xinenhua_group",
        user_id="emp_0219",
        dept="招商运营一部",
        name="王主管",
    )
    client2.run_query("经理级去上海出差，住宿一晚上能报多少钱？")

    print(
        f"\n{Colors.BOLD}{Colors.GREEN}🎉 端到端全链路场景演示完毕！全部指标与安全防线运行符合预期。{Colors.RESET}"
    )


if __name__ == "__main__":
    main()
