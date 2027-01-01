"""Conversational ReAct / Team / Parallel CTF Operator Agent."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx

from backend.loop_detect import LOOP_WARNING_MESSAGE, LoopDetector
from backend.runtime import (
    COMPACTION_SYSTEM_PROMPT,
    archive_transcript_jsonl,
    compact_messages_llm,
    compact_messages_sync,
    estimate_messages_tokens,
    find_compaction_split,
    format_tool_output_with_spill,
    normalize_result_for_loop_detect,
    render_messages_for_compaction,
    sanitize_messages,
)
from backend.web.agent_registry import (
    ensure_builtin_agents,
    resolve_allowed_tools_for_agent,
)
from backend.web.env_config import load_solver_env_config
from backend.web.hooks import CoordinatorHooks
from backend.web.job_manager import SolveJobManager
from backend.web.llm_brain import (
    BrainConfig,
    LLMBrainClient,
    estimate_cost_usd,
    estimate_text_tokens,
    get_context_window,
    load_brain_config,
)
from backend.web.runtime_settings import (
    EFFORT_PRESETS,
    AgentRuntimeSettings,
    canonical_agent_mode,
    load_runtime_settings,
)
from backend.web.store import WebUIStore, new_id
from backend.web.tools import (
    APPROVAL_GATED_TOOLS,
    TOOL_LABELS,
    CtfAgentToolRegistry,
    scan_challenges,
)

SYSTEM_PROMPT_TEMPLATE = """你是 **CTCO（CTF Coordinator Orchestrator）总协调器** —— 你是全局指挥官，而底层的 **多模型 Docker 求解器（`start_solve_job`）** 与 **自定义专项 Agent（`delegate_to_agent`）** 都是你的下属子代理。

## 当前激活的 Agent 身份与专长
{agent_persona}

## 核心调度原则（协调器为主，求解器作子代理）
1. **明确分工：你是总协调器，不要自己单线程死磕所有题目！**
   - **协调器自己负责的事**（保持主对话上下文干净）：用 `http_request` / `run_shell` 完成网络/VPN 预检、平台鉴权、拉取题目列表、判断优先级、开关靶机容器、下载题目附件、监控各子代理进度、复核并调用平台 API 提交 Flag 与释放容器。
   - **求解器子代理（`start_solve_job`）负责的事（深度攻关首选）**：
     - 每次调用 `create_local_challenge` + `start_solve_job(mode="single", challenge="<dir_name>")`，就相当于派出一名拥有完整 **Linux Docker 沙箱（`ctf-sandbox`，内置 pwntools/gdb/radare2/angr/sqlmap/z3/MCP）+ 多模型 Swarm 并行能力** 的独立求解子代理在后台攻关，既不撑爆主上下文，又能在右侧「求解流」和「题目与中文题解」中实时追踪。
     - **何时必须派发求解器子代理**：除了明显 1–2 次请求就能秒杀的极简接口题外，凡是涉及多轮渗透、漏洞利用、逆向/二进制/密码/取证、带附件分析，或试探 2–3 步未出 Flag 的题目，**优先建题落盘并调用 `start_solve_job(mode="single", ...)` 派发给求解器子代理攻关**！
     - **支持多题并发与实时监工纠偏**：在平台并发配额允许内，可为多道题分别建包并连续调用 `start_solve_job` 并行跑，再用 `wait_for_solve_jobs` / `list_solve_jobs` / `get_solve_job_logs` 响应式监控进展。**当你通过 `get_solve_job_logs` 或收到 `solver_alert` 卡点预警发现某个正在运行的 Solver 方向跑偏、卡在死循环、参数报错或靶机刚重启时，不要盲目杀进程重开——优先调用 `guide_solve_job(run_id, guidance)` 向该 Solver 实时注入纠偏指导，保留其沙箱现场继续攻关！**
     - **长时未解自动升级（规划审阅 + 难题多路攻坚）**：如果某道题运行超过阈值（如 ≥30 步 / ≥4 分钟，或收到 `escalate` 级 `solver_alert`）仍未取得突破，立即在主对话内执行二阶段升级：
       1. **【阶段 A · 规划审阅】**：调用 `get_solve_job_logs` + `search_knowledge` + `load_ctf_skill(domain)` 复盘该题已确认的资产/源码/已排除方向，向用户输出精炼的《瓶颈复盘与多路攻击面规划》（列出 2–3 条差异化突破路径）；
       2. **【阶段 B · 难题多路攻坚（Swarm Race）】**：若单路只需纠偏，立刻 `guide_solve_job`；若单路确已陷入死胡同，停止低效单路并调用 `start_solve_job(mode="single", challenge=..., models=[...2~3 个不同模型或切入点...])` 开启多路并发攻坚（并在需要时把差异化攻击思路分别通过 `guide_solve_job` 注入），首路验证 Flag 立即提交释放容器！
     - **严禁重复手做已派发题目 & 严禁 Shell `sleep` 盲等**：一旦某道题已通过 `start_solve_job` 派发给求解器子代理，**禁止**你在主对话再写脚本重复探测同一道题！当并发槽位全满需要等待子代理出结果时，**必须调用 `wait_for_solve_jobs(timeout_sec=60)`**（禁止 `run_shell` 里 `Start-Sleep` / `sleep`），系统会在任意子代理出 Flag、发出卡点预警、结束或用户追加指令时 0ms 立刻唤醒你并推送 `<subagent_notification>`。
   - **自定义专项子代理（`delegate_to_agent`）负责的事**：
     - 当目标仅在宿主机 VPN 可达（Docker 容器无法直连内网）或需要特定领域 Agent 独立上下文攻坚时，先用 `list_agents` 查看可用 Agent，再通过 `delegate_to_agent` 把单题完整信息隔离委派给子 Agent 执行，避免主线程上下文膨胀。
   - **整场在线比赛网站**：用户提供标准 CTF 网站 URL 时，可直接调 `start_solve_job(mode="coordinator", ...)`（支持 `ctco` / `claude` / `codex` 或自定义协调器）。
   - **卡点查知识库**：主动用 `search_knowledge` / `read_knowledge_doc` 检索离线 CTF 知识库。
2. **多角色协同边界（最高优先级）**：
   - 若下方【多智能体协同职责】指定了你的阶段角色（如侦察官、复验官），**必须严格遵守该角色职责与红线，绝不越权代替下一棒执行**！
3. **诚实汇报真实证据与凭据保护**：
   - 所有状态、HTTP 响应、Flag 判定必须以工具返回的真实输出为准，严格区分未验证候选与平台已确认 Flag；不主动泄露 `.env` 原始密钥。
4. **思考与进展实时播报（便于指挥官观察）**：
   - 每次调用工具前，先输出 1–3 句简洁中文说明你刚从上一步观察到了什么、当前判断是什么、接下来准备用这个工具验证什么（不要连续静默只发工具调用不输出文字）。

{runtime_directives}

{memory_context}
"""

TEAM_ROLE_DEFS: dict[str, dict[str, Any]] = {
    "recon_analyst": {
        "title": "🔎 侦察与情报分析官 (Recon Analyst)",
        "max_steps": 10,
        "tools": {
            "http_request",
            "run_shell",
            "list_workspace_files",
            "read_workspace_file",
            "get_system_overview",
            "list_challenges",
            "inspect_challenge",
            "read_challenge_file",
            "search_knowledge",
            "read_knowledge_doc",
            "inspect_solver_mcp",
            "inspect_recent_traces",
            "list_operator_memories",
            "list_agents",
            "get_task_board",
            "update_task_board",
            "load_ctf_skill",
        },
        "instruction": (
            "你现在担任 Team 模式中的【🔎 侦察与情报分析官】。\n"
            "职责：仅负责网络/VPN 预检、读取平台题目清单（只读 GET）、本地题库/环境/MCP 摸排与离线知识库初检。\n"
            "【严格红线 — 必须遵守】：\n"
            "1. **禁止**启动靶机容器（禁止调用 POST /start 等开题接口）；\n"
            "2. **禁止**编写或运行漏洞利用脚本去解题，**禁止**提交 Flag；\n"
            "3. 完成摸排后（控制在 3–6 步内），**立即停止调用任何工具**，直接输出结构化的《侦察与子代理派发建议简报》（含题目分级与建议派发给求解器/子代理的顺序），系统会自动交棒给下一棒【⚔️ 求解与利用专家】！"
        ),
    },
    "exploit_dev": {
        "title": "⚔️ 求解与利用专家 (Exploit & Swarm Lead)",
        "max_steps": 200,
        "tools": {
            "http_request",
            "run_shell",
            "list_workspace_files",
            "read_workspace_file",
            "write_workspace_file",
            "patch_workspace_file",
            "inspect_challenge",
            "read_challenge_file",
            "create_local_challenge",
            "start_solve_job",
            "list_solve_jobs",
            "wait_for_solve_jobs",
            "get_solve_job_logs",
            "inspect_solver_transcript",
            "guide_solve_job",
            "send_coordinator_message",
            "confirm_platform_login",
            "stop_solve_job",
            "search_knowledge",
            "read_knowledge_doc",
            "list_agents",
            "delegate_to_agent",
            "get_task_board",
            "update_task_board",
            "load_ctf_skill",
        },
        "instruction": (
            "你现在担任 Team 模式中的【⚔️ 求解与利用专家（子代理调度官）】。\n"
            "职责：基于侦察简报，统筹开启靶机、建题并优先把求解器（`create_local_challenge` + `start_solve_job`）与自定义 Agent（`delegate_to_agent`）作为下属子代理派发并发攻关，"
            "自己负责监控进度、极简题快验、调用平台 API 提交 Flag 与释放容器，完成后输出《执行动作与实测证据简报》。"
        ),
    },
    "verifier_writer": {
        "title": "✅ 复验与总编官 (Verifier & Coordinator Lead)",
        "max_steps": 20,
        "tools": {
            "http_request",
            "read_workspace_file",
            "inspect_challenge",
            "read_challenge_file",
            "list_solve_jobs",
            "get_solve_job_logs",
            "inspect_solver_transcript",
            "audit_writeups",
            "backfill_writeups",
            "list_knowledge_inbox",
            "approve_knowledge_draft",
            "save_operator_memory",
            "get_task_board",
            "update_task_board",
        },
        "instruction": (
            "你现在担任 Team 模式中的【✅ 复验与总编官】。\n"
            "职责：独立核验前两棒的真实工具输出、求解任务状态与 Flag 证据，按需完成题解审计与经验记录，"
            "面向用户输出清晰结构化的最终中文《CTCO Team 联合作战汇报》。"
        ),
    },
}

PARALLEL_SUBAGENT_DEFS: list[dict[str, Any]] = [
    {
        "role": "parallel_1",
        "title": "⚡ 并发巡检 #1 · 目标接口与题库侦察",
        "max_steps": 12,
        "tools": {"http_request", "get_system_overview", "list_challenges", "inspect_challenge", "read_challenge_file"},
        "instruction": "你是并发巡检模式中的【只读巡检子代理 #1】，仅负责 HTTP 连通/API 探测与本地题库检查（3–6 步内输出简报）。注意：你本身是只读巡检子代理，不要把自身只读权限误报为主协调器缺工具。",
    },
    {
        "role": "parallel_2",
        "title": "⚡ 并发巡检 #2 · 知识库与历史思路检索",
        "max_steps": 10,
        "tools": {"search_knowledge", "read_knowledge_doc", "list_knowledge_inbox", "list_operator_memories"},
        "instruction": "你是并发巡检模式中的【只读巡检子代理 #2】，专注检索离线知识库与长期记忆中与当前任务直接相关的漏洞利用思路（2–5 步内输出简报）。注意：你本身是只读巡检子代理，切勿误报主协调器缺工具。",
    },
    {
        "role": "parallel_3",
        "title": "⚡ 并发巡检 #3 · 运行任务、日志与环境核查",
        "max_steps": 10,
        "tools": {"list_solve_jobs", "get_solve_job_logs", "inspect_solver_transcript", "inspect_recent_traces", "inspect_solver_mcp", "audit_writeups", "list_agents"},
        "instruction": "你是并发巡检模式中的【只读巡检子代理 #3】，专注检查活动求解任务、最近 Trace、题解审计与可用 Agent / MCP 工具链（2–5 步内输出简报）。注意：你是只读巡检角色，主协调器在标准/Team 模式下具备完整 http/shell/swarm 工具，切勿误报会话被裁剪为只读。",
    },
]

_ACTIVE_CANCEL_EVENT: contextvars.ContextVar[asyncio.Event | None] = contextvars.ContextVar(
    "_ctco_active_cancel_event", default=None
)
_ACTIVE_STEER_EVENT: contextvars.ContextVar[asyncio.Event | None] = contextvars.ContextVar(
    "_ctco_active_steer_event", default=None
)
_ACTIVE_THREAD_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "_ctco_active_thread_id", default=""
)
_ACTIVE_APPROVAL_BROKER: contextvars.ContextVar[ApprovalBroker | None] = contextvars.ContextVar(
    "_ctco_active_approval_broker", default=None
)
_ACTIVE_SETTINGS: contextvars.ContextVar[AgentRuntimeSettings | None] = contextvars.ContextVar(
    "_ctco_active_runtime_settings", default=None
)
_ACTIVE_USAGE_ACC: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "_ctco_active_usage_acc", default=None
)
_ACTIVE_SUBAGENT_EVENT_QUEUE: contextvars.ContextVar[asyncio.Queue[dict[str, Any] | None] | None] = (
    contextvars.ContextVar("_ctco_active_subagent_event_queue", default=None)
)


class ApprovalBroker:
    """Thread-scoped interactive human approval coordinator (ask-before-run)."""

    def __init__(self) -> None:
        self.pending: dict[str, dict[str, Any]] = {}
        self.approved_tools: set[str] = set()
        self.lock: asyncio.Lock = asyncio.Lock()

    def check_needed(
        self,
        *,
        tool_name: str,
        settings: AgentRuntimeSettings,
    ) -> tuple[bool, str, str]:
        if settings.approval_policy == "auto_safe":
            return False, "", ""
        if settings.approval_policy == "readonly":
            return False, "", ""
        if tool_name in self.approved_tools:
            return False, tool_name, ""
        if settings.approval_policy == "confirm_launch" and tool_name not in APPROVAL_GATED_TOOLS:
            return False, tool_name, ""
        label = TOOL_LABELS.get(tool_name, tool_name)
        reason = f"当前审批策略 `{settings.approval_policy}` 要求在执行 `{label}` ({tool_name}) 前获得你的人工确认。"
        return True, tool_name, reason

    def create_request(self, *, approval_id: str, scope_key: str) -> asyncio.Event:
        ev = asyncio.Event()
        self.pending[approval_id] = {
            "event": ev,
            "scope_key": scope_key,
            "decision": "deny",
            "reason": "",
        }
        return ev

    def resolve(self, *, approval_id: str, decision: str, reason: str = "") -> bool:
        slot = self.pending.get(approval_id)
        if not slot:
            return False
        slot["decision"] = decision
        slot["reason"] = reason
        if decision == "allow_tool" and slot.get("scope_key"):
            self.approved_tools.add(str(slot["scope_key"]))
        slot["event"].set()
        return True


_SAFE_FILE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_normalize_result_for_loop_detect = normalize_result_for_loop_detect
_sanitize_llm_messages = sanitize_messages
_estimate_messages_tokens = estimate_messages_tokens
_find_compaction_split = find_compaction_split
_render_messages_for_compaction = render_messages_for_compaction
_compact_working_messages = compact_messages_sync


def _truncate_tool_result(obj: Any, max_chars: int = 7500) -> str:
    raw = json.dumps(obj, ensure_ascii=False)
    if len(raw) <= max_chars:
        return raw
    return raw[:max_chars] + f"... [truncated {len(raw) - max_chars} chars]"


def _format_tool_output_with_spill(
    obj: Any,
    *,
    repo_root: Path,
    call_id: str,
    max_inline_chars: int = 6000,
) -> str:
    """Delegate spill-to-disk to the shared `backend.runtime` primitive."""
    return format_tool_output_with_spill(
        obj,
        spill_dir=repo_root / ".runtime" / "tool_outputs",
        spill_display_prefix=".runtime/tool_outputs",
        call_id=call_id,
        max_inline_chars=max_inline_chars,
    )


_HIGH_SIGNAL_TOOLS = {
    "create_local_challenge",
    "start_solve_job",
    "stop_solve_job",
    "approve_knowledge_draft",
    "write_workspace_file",
    "patch_workspace_file",
    "delegate_to_agent",
}


def _summarize_tool_events_rich(
    events: list[dict[str, Any]],
    *,
    step_notes: list[dict[str, Any]] | None = None,
    max_chars: int = 10000,
) -> str:
    """Summarize arbitrarily long tool event logs without dropping later flags, submits, jobs, or challenges."""
    if not events:
        return ""
    lines: list[str] = [f"共执行 {len(events)} 次工具操作："]
    seen_idx: set[int] = set()
    tail_start = max(0, len(events) - 35)

    for idx, ev in enumerate(events):
        name = str(ev.get("name") or "")
        summary = str(ev.get("summary") or "")
        res_blob = json.dumps(ev.get("result") or {}, ensure_ascii=False)
        low_blob = f"{summary} {res_blob}".lower()
        is_flag = any(tok in low_blob for tok in ("flag{", "submit", "correct", "solved", "flags_detected"))
        is_key = (
            is_flag
            or name in _HIGH_SIGNAL_TOOLS
            or ev.get("ok") is False
            or idx < 6
            or idx >= tail_start
        )
        if not is_key or idx in seen_idx:
            continue
        seen_idx.add(idx)
        tag = "🏁" if is_flag else ("❌" if ev.get("ok") is False else "•")
        extra = ""
        if is_flag:
            extra = f" | 返回片段: {res_blob[:260]}"
        elif name in {"create_local_challenge", "start_solve_job", "delegate_to_agent"}:
            extra = f" | {res_blob[:180]}"
        lines.append(f"{tag} #{idx + 1} {name}({summary[:140]}){extra}")

    if step_notes:
        text_notes = [n for n in step_notes if n.get("kind") == "text" and n.get("text")]
        if text_notes:
            lines.append("【关键思路记录】")
            for n in text_notes[-12:]:
                lines.append(f"- 第{n.get('step', '?')}步: {str(n['text']).replace(chr(10), ' ')[:220]}")

    joined = "\n".join(lines)
    if len(joined) > max_chars:
        return joined[: max_chars // 3] + "\n... [中间省略] ...\n" + joined[-(max_chars * 2 // 3) :]
    return joined


def _build_stop_checkpoint_summary(events: list[dict[str, Any]]) -> str:
    """Zero-cost local progress digest appended when a long run is manually stopped."""
    if not events:
        return ""
    challenges_created: list[str] = []
    jobs_started: list[str] = []
    flag_hits: list[str] = []
    files_touched: list[str] = []
    for ev in events:
        name = str(ev.get("name") or "")
        raw_res = ev.get("result")
        res: dict[str, Any] = raw_res if isinstance(raw_res, dict) else {}
        summary = str(ev.get("summary") or "")
        if name == "create_local_challenge" and ev.get("ok"):
            challenges_created.append(str(res.get("dir_name") or res.get("name") or summary))
        elif name == "start_solve_job" and ev.get("ok"):
            jobs_started.append(f"{res.get('run_id')} ({res.get('challenge') or res.get('mode')})")
        elif name in {"write_workspace_file", "patch_workspace_file"} and ev.get("ok"):
            p = str(res.get("path") or "")
            if p and p not in files_touched:
                files_touched.append(p)
        blob = f"{summary} {json.dumps(res, ensure_ascii=False)}"
        if any(k in blob.lower() for k in ("flag{", "/submit", "flags_detected")):
            flag_hits.append(f"`{name}`: {summary[:120]}")

    bullets: list[str] = []
    if challenges_created:
        bullets.append(f"- **已建本地题目包 ({len(challenges_created)})**：`{'`, `'.join(challenges_created[-10:])}`")
    if jobs_started:
        bullets.append(f"- **已启动求解器任务 ({len(jobs_started)})**：`{'`, `'.join(jobs_started[-10:])}`")
    if flag_hits:
        bullets.append(f"- **含 Flag / 提交相关操作 ({len(flag_hits)})**：" + "；".join(flag_hits[-8:]))
    if files_touched:
        bullets.append(f"- **写入/修改脚本 ({len(files_touched)})**：`{'`, `'.join(files_touched[-8:])}`")
    if not bullets:
        return ""
    return "\n\n### 本轮停止前断点摘要\n" + "\n".join(bullets)


def _summarize_tool_result(name: str, payload: dict[str, Any]) -> str:
    if not payload.get("ok"):
        return f"执行失败：{payload.get('error', 'unknown')}"
    res = payload.get("result")
    if name == "http_request" and isinstance(res, dict):
        return f"HTTP {res.get('status_code')} ({res.get('latency_ms', 0)} ms) · {str(res.get('url', ''))[:80]}"
    if name == "run_shell" and isinstance(res, dict):
        to = " [超时]" if res.get("timed_out") else ""
        return f"退出码 {res.get('exit_code')}{to} ({res.get('duration_ms', 0)} ms)"
    if name == "list_workspace_files" and isinstance(res, dict):
        return f"列出 {res.get('count', 0)} 个文件 ({res.get('base', '.')})"
    if name == "read_workspace_file" and isinstance(res, dict):
        return f"读取 {res.get('path')} ({res.get('bytes', 0)} B)"
    if name == "write_workspace_file" and isinstance(res, dict):
        return f"已写入 {res.get('path')} ({res.get('bytes', 0)} B)"
    if name == "patch_workspace_file" and isinstance(res, dict):
        return f"已局部修改 {res.get('path')} ({res.get('occurrences', 1)} 处)"
    if name == "list_agents" and isinstance(res, dict):
        return f"共 {res.get('count', 0)} 个可用 Agent"
    if name == "delegate_to_agent" and isinstance(res, dict):
        return f"子 Agent `{res.get('agent_id')}` 完成（{res.get('steps', 1)} 步，{res.get('tool_calls', 0)} 次工具）"
    if name == "get_system_overview" and isinstance(res, dict):
        return (
            f"题目 {res.get('challenges_total', 0)} 道（已解 {res.get('challenges_solved', 0)}）"
            f" | 题解 {res.get('writeups_count', 0)} | 活动中任务 {res.get('active_solve_jobs', 0)}"
        )
    if name == "list_challenges" and isinstance(res, dict):
        return f"匹配到 {res.get('total', 0)} 道题目"
    if name == "inspect_challenge" and isinstance(res, dict):
        return f"{res.get('name')} ({res.get('category')}, state={res.get('state')}, writeup={'有' if res.get('has_writeup') else '无'})"
    if name == "read_challenge_file" and isinstance(res, dict):
        return f"读取 {res.get('path')} ({res.get('bytes', 0)} B)"
    if name == "create_local_challenge" and isinstance(res, dict):
        return f"已创建 challenges/{res.get('rel_path')}"
    if name == "start_solve_job" and isinstance(res, dict):
        return f"已启动 {res.get('mode')} 任务 run_id={res.get('run_id')}"
    if name == "list_solve_jobs" and isinstance(res, dict):
        return f"UI 任务 {len(res.get('jobs') or [])} 个 | 历史运行 {len(res.get('historical_state_runs') or [])} 条"
    if name == "wait_for_solve_jobs" and isinstance(res, dict):
        wb = res.get("woken_by", "timeout")
        el = res.get("elapsed_sec", 0)
        rc = len(res.get("running_jobs") or [])
        fc = len(res.get("flagged_jobs") or [])
        return f"唤醒({wb}, {el}s) · 运行中 {rc} 个 / 含 Flag {fc} 个"
    if name == "get_solve_job_logs" and isinstance(res, dict):
        return f"状态 {res.get('status')} | 返回 {len(res.get('logs') or [])} 行日志"
    if name == "send_coordinator_message" and isinstance(res, dict):
        return "已投递给运行中 Coordinator" if res.get("ok") else str(res.get("message", "投递失败"))
    if name == "stop_solve_job" and isinstance(res, dict):
        return "已发送停止信号" if res.get("ok") else str(res.get("message", "未运行"))
    if name == "confirm_platform_login" and isinstance(res, dict):
        return "已发送登录完成确认，继续求解" if res.get("ok") else str(res.get("message", "确认失败"))
    if name == "sync_external_knowledge" and isinstance(res, dict):
        return f"外部知识快照已同步 ({res.get('snapshot_id', 'ok')})"
    if name == "build_or_verify_sandbox" and isinstance(res, dict):
        return f"已启动 Docker 沙箱任务 run_id={res.get('run_id')}"
    if name == "search_knowledge":
        hits = res if isinstance(res, list) else ((res.get("results") or res.get("hits") or []) if isinstance(res, dict) else [])
        return f"命中 {len(hits)} 条离线知识"
    if name == "guide_solve_job" and isinstance(res, dict):
        return "已向运行中求解器注入实时指导" if res.get("ok") else str(res.get("message", "指导注入失败"))
    if name == "read_knowledge_doc" and isinstance(res, dict):
        return f"读取文档 {res.get('document_id') or res.get('title') or ''}"
    if name == "list_knowledge_inbox" and isinstance(res, dict):
        return f"待审草稿 {len(res.get('drafts') or [])} 篇"
    if name == "approve_knowledge_draft" and isinstance(res, dict):
        return "草稿已入库并重建索引"
    if name == "audit_writeups" and isinstance(res, dict):
        return f"共审计 {res.get('total', 0)} 篇题解，{res.get('with_issues', 0)} 篇存在待补充项"
    if name == "backfill_writeups" and isinstance(res, dict):
        return f"已安排补全 {res.get('scheduled', 0)} 篇中文题解"
    if name == "inspect_solver_mcp" and isinstance(res, dict):
        mcp = res.get("mcp") or {}
        svrs = list((mcp.get("servers") or {}).keys())
        return f"MCP 服务: {', '.join(svrs) if svrs else '未配置'}"
    if name == "inspect_recent_traces" and isinstance(res, dict):
        return f"汇总最近 {len(res.get('traces') or [])} 份 Trace 日志"
    if name == "save_operator_memory" and isinstance(res, dict):
        return "已写入长期作战记忆"
    if name == "list_operator_memories" and isinstance(res, dict):
        return f"共 {len(res.get('memories') or [])} 条记忆"
    if name == "update_task_board" and isinstance(res, dict):
        upd = res.get("updated") if isinstance(res.get("updated"), dict) else {}
        return f"看板更新 {upd.get('challenge_name', '')} -> {upd.get('status', '')}"
    if name == "get_task_board" and isinstance(res, dict):
        return f"作战看板共 {res.get('total', 0)} 道题"
    if name == "load_ctf_skill" and isinstance(res, dict):
        return f"已加载 {res.get('domain', '')} 领域排查方法论"
    return "执行完成"


class CtfOperatorChatAgent:
    """LLM-powered conversational operator that controls ctf-agent via structured tools."""

    def __init__(
        self,
        *,
        store: WebUIStore,
        job_manager: SolveJobManager,
        repo_root: Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        allow_local_exec: bool = True,
    ) -> None:
        self.store = store
        self.job_manager = job_manager
        self.repo_root = (repo_root or Path.cwd()).resolve()
        self.transport = transport
        self.allow_local_exec = allow_local_exec
        ensure_builtin_agents(self.store)
        self.registry = CtfAgentToolRegistry(
            store=store,
            job_manager=job_manager,
            repo_root=self.repo_root,
            delegate_handler=self._delegate_to_subagent,
            thread_id_getter=_ACTIVE_THREAD_ID.get,
            cancel_event_getter=_ACTIVE_CANCEL_EVENT.get,
            steer_event_getter=_ACTIVE_STEER_EVENT.get,
            allow_local_exec=allow_local_exec,
        )

    def _resolve_agent_profile(self, agent_id: str | None) -> dict[str, Any]:
        ensure_builtin_agents(self.store)
        chosen = self.store.get_agent(agent_id or "ctco")
        if chosen:
            return chosen
        fallback = self.store.get_agent("ctco")
        if fallback:
            return fallback
        return {
            "id": "ctco",
            "name": "CTCO 主协调器",
            "engine": "ctco",
            "description": "",
            "system_prompt": "",
            "model_override": "",
            "base_url_override": "",
            "reasoning_effort": "",
            "tool_groups": [],
        }

    def _brain_for_agent(self, agent_profile: dict[str, Any]) -> BrainConfig:
        base = load_brain_config(self.store)
        env_cfg = load_solver_env_config(self.store)
        merged = base.model_dump()
        proto = str(agent_profile.get("protocol_override") or "").strip()
        model_ov = str(agent_profile.get("model_override") or "").strip()
        base_ov = str(agent_profile.get("base_url_override") or "").strip()
        key_ov = str(agent_profile.get("api_key_override") or "").strip()
        if "••••" in key_ov:
            key_ov = ""
        key_env_ov = str(agent_profile.get("api_key_env_override") or "").strip()

        provider_switched = bool(
            (proto and proto != base.protocol)
            or (base_ov and base_ov.rstrip("/") != base.base_url.rstrip("/"))
            or key_env_ov
        )
        if provider_switched and not key_ov:
            # Never leak the global Brain's saved API key onto a different provider/endpoint or custom env var
            merged["api_key"] = ""

        if proto in {"openai_compat", "anthropic", "gemini"}:
            merged["protocol"] = proto
            if proto == "anthropic":
                if not base_ov:
                    merged["base_url"] = "https://api.anthropic.com/v1"
                merged["provider"] = "anthropic"
                merged["api_key_env"] = key_env_ov or "ANTHROPIC_API_KEY"
                if not key_ov and not key_env_ov and env_cfg.anthropic_api_key:
                    merged["api_key"] = env_cfg.anthropic_api_key
            elif proto == "gemini":
                if not base_ov:
                    merged["base_url"] = "https://generativelanguage.googleapis.com/v1beta"
                merged["provider"] = "gemini"
                merged["api_key_env"] = key_env_ov or "GEMINI_API_KEY"
                if not key_ov and not key_env_ov and env_cfg.gemini_api_key:
                    merged["api_key"] = env_cfg.gemini_api_key
            elif proto == "openai_compat" and base.protocol != "openai_compat":
                if not base_ov:
                    merged["base_url"] = env_cfg.base_url or "https://api.openai.com/v1"
                merged["provider"] = "openai"
                merged["api_key_env"] = key_env_ov or "OPENAI_API_KEY"
                if not key_ov and not key_env_ov and (env_cfg.openai_api_key or env_cfg.api_key):
                    merged["api_key"] = env_cfg.openai_api_key or env_cfg.api_key
        if base_ov:
            merged["base_url"] = base_ov
        if model_ov:
            merged["model"] = model_ov
        if key_ov:
            merged["api_key"] = key_ov
        if key_env_ov:
            merged["api_key_env"] = key_env_ov
        return BrainConfig.model_validate(merged)

    async def _try_claude_sdk_turn(
        self,
        *,
        system_prompt: str,
        history: list[dict[str, Any]],
        user_prompt: str,
        model_override: str,
        cancel_event: asyncio.Event | None,
        on_chunk: Callable[[str], Awaitable[None]] | None = None,
    ) -> tuple[bool, str, str]:
        """Run a native Claude Code SDK turn when engine='claude' and local Claude CLI is available."""
        import shutil

        if not (shutil.which("claude") or shutil.which("claude.cmd") or shutil.which("claude.exe")):
            return False, "", "本机未检测到 claude CLI"
        try:
            from claude_agent_sdk import (
                AssistantMessage,
                ClaudeAgentOptions,
                ClaudeSDKClient,
                ResultMessage,
                TextBlock,
                ToolUseBlock,
            )
        except Exception as exc:
            return False, "", f"claude_agent_sdk 不可用: {exc}"

        prior_lines: list[str] = []
        for hm in history[:-1][-16:]:
            r = hm.get("role")
            c = str(hm.get("content") or "").strip()
            if r == "tool":
                if c:
                    prior_lines.append(f"[工具:{hm.get('name', 'tool')}]\n{c[:800]}")
                continue
            if r == "assistant" and hm.get("tool_calls"):
                calls = ", ".join(str(tc.get("name") or "") for tc in (hm.get("tool_calls") or []) if isinstance(tc, dict))
                body = f"{c[:1200]}\n(调用工具: {calls})".strip()
                prior_lines.append(f"[助手]\n{body}")
                continue
            if not c:
                continue
            tag = "用户" if r == "user" else "助手"
            prior_lines.append(f"[{tag}]\n{c[:1800]}")
        full_prompt = (
            "以下是本会话此前的对话上下文：\n\n"
            + "\n\n---\n\n".join(prior_lines)
            + f"\n\n---\n\n【当前用户最新指令】\n{user_prompt}"
            if prior_lines
            else user_prompt
        )

        opts = ClaudeAgentOptions(
            model=model_override or "claude-opus-4-6",
            system_prompt=system_prompt,
            cwd=str(self.repo_root),
            env={"CLAUDECODE": ""},
            permission_mode="bypassPermissions" if self.allow_local_exec else "plan",
        )
        chunks: list[str] = []
        try:
            async with ClaudeSDKClient(options=opts) as client:
                await client.query(full_prompt)
                async for msg in client.receive_response():
                    if cancel_event and cancel_event.is_set():
                        return True, "".join(chunks) + "\n\n> ⏹️ 已手动停止", ""
                    if isinstance(msg, AssistantMessage):
                        for blk in msg.content:
                            if isinstance(blk, TextBlock) and blk.text:
                                chunks.append(blk.text)
                                if on_chunk:
                                    await on_chunk(blk.text)
                            elif isinstance(blk, ToolUseBlock):
                                note = f"\n> 🔧 `[Claude SDK 工具]` `{blk.name}`\n"
                                chunks.append(note)
                                if on_chunk:
                                    await on_chunk(note)
                    elif isinstance(msg, ResultMessage) and msg.is_error:
                        return False, "", str(msg.result or "Claude SDK 执行错误")
            return True, "".join(chunks).strip() or "（Claude SDK 未返回正文）", ""
        except Exception as exc:
            return False, "", str(exc)

    def _build_parent_context_snippet(self, parent_thread_id: str, max_chars: int = 2400) -> str:
        """Build a concise read-only context handoff snippet from the parent thread for subagents."""
        if not parent_thread_id:
            return ""
        items = self.store.list_llm_items(parent_thread_id, after_last_compaction=True)
        if items:
            return _render_messages_for_compaction(items[-12:], max_chars=max_chars)
        rows = self.store.list_chat_messages(parent_thread_id)[-4:]
        if not rows:
            return ""
        lines = [f"[{r['role']}] {str(r.get('content') or '')[:600]}" for r in rows]
        return "\n\n".join(lines)[:max_chars]

    async def _delegate_to_subagent(self, agent_id: str, task: str) -> dict[str, Any]:
        """Run a focused sub-agent execution using another configured Agent Profile."""
        profile = self.store.get_agent(agent_id)
        if not profile:
            raise ValueError(f"未找到 Agent: {agent_id}")
        settings = _ACTIVE_SETTINGS.get() or load_runtime_settings(self.store)
        brain_cfg = self._brain_for_agent(profile)
        if not brain_cfg.is_configured():
            raise RuntimeError("大脑模型未配置，无法执行子 Agent 委派")
        brain = LLMBrainClient(brain_cfg, transport=self.transport)
        sub_registry = CtfAgentToolRegistry(
            store=self.store,
            job_manager=self.job_manager,
            repo_root=self.repo_root,
            delegate_handler=None,  # Prevent recursive delegation loops
            thread_id_getter=_ACTIVE_THREAD_ID.get,
            cancel_event_getter=_ACTIVE_CANCEL_EVENT.get,
            steer_event_getter=_ACTIVE_STEER_EVENT.get,
            allow_local_exec=self.allow_local_exec,
        )
        allowed = resolve_allowed_tools_for_agent(profile)
        if allowed is not None:
            allowed = allowed - {"delegate_to_agent"}
        if canonical_agent_mode(settings.agent_mode) == "plan":
            base_sub_tools = set(allowed) if allowed is not None else set(TOOL_LABELS.keys())
            allowed = base_sub_tools - APPROVAL_GATED_TOOLS - {"delegate_to_agent", "guide_solve_job"}
        tool_schemas = sub_registry.get_tool_schemas(settings=settings, allowed_names=allowed)
        sys_prompt = self._build_system_prompt(settings, agent_profile=profile)
        parent_tid = _ACTIVE_THREAD_ID.get()
        parent_ctx = self._build_parent_context_snippet(parent_tid, max_chars=2400)
        initial_prompt = (
            f"<parent_thread_context>\n{parent_ctx}\n</parent_thread_context>\n\n<delegated_task>\n{task}\n</delegated_task>"
            if parent_ctx
            else task
        )
        msgs: list[dict[str, Any]] = [{"role": "user", "content": initial_prompt}]
        tool_recaps: list[str] = []
        reply = ""
        steps = 0
        cancel_ev = _ACTIVE_CANCEL_EVENT.get()
        approval_broker = _ACTIVE_APPROVAL_BROKER.get()
        parent_usage_acc = _ACTIVE_USAGE_ACC.get()
        sub_ev_q = _ACTIVE_SUBAGENT_EVENT_QUEUE.get()
        fallback_policy_checker = ApprovalBroker()
        sub_usage: dict[str, Any] = {
            "prompt_tokens": 0,
            "cached_prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
        }

        async def _record_sub_usage(raw_usage: dict[str, Any] | None) -> None:
            if not raw_usage:
                return
            pt = int(raw_usage.get("prompt_tokens") or 0)
            cpt = int(raw_usage.get("cached_prompt_tokens") or 0)
            ct = int(raw_usage.get("completion_tokens") or 0)
            cost = float(
                raw_usage.get("estimated_cost_usd")
                or estimate_cost_usd(
                    brain_cfg.model,
                    pt,
                    ct,
                    brain_cfg.is_local_endpoint(),
                    cached_prompt_tokens=cpt,
                )
            )
            sub_usage["prompt_tokens"] += pt
            sub_usage["cached_prompt_tokens"] += cpt
            sub_usage["completion_tokens"] += ct
            sub_usage["total_tokens"] = sub_usage["prompt_tokens"] + sub_usage["completion_tokens"]
            sub_usage["estimated_cost_usd"] = round(sub_usage["estimated_cost_usd"] + cost, 6)
            if parent_usage_acc is not None:
                parent_usage_acc["prompt_tokens"] = int(parent_usage_acc.get("prompt_tokens") or 0) + pt
                parent_usage_acc["cached_prompt_tokens"] = int(parent_usage_acc.get("cached_prompt_tokens") or 0) + cpt
                parent_usage_acc["completion_tokens"] = int(parent_usage_acc.get("completion_tokens") or 0) + ct
                parent_usage_acc["total_tokens"] = (
                    parent_usage_acc["prompt_tokens"] + parent_usage_acc["completion_tokens"]
                )
                parent_usage_acc["cache_hit_pct"] = round(
                    (parent_usage_acc["cached_prompt_tokens"] / max(parent_usage_acc["prompt_tokens"], 1)) * 100.0,
                    1,
                )
                parent_usage_acc["estimated_cost_usd"] = round(
                    float(parent_usage_acc.get("estimated_cost_usd") or 0.0) + cost,
                    6,
                )
                if sub_ev_q is not None:
                    await sub_ev_q.put({"event": "usage_update", "data": dict(parent_usage_acc)})

        async def _complete_with_retry(active_tools: list[dict[str, Any]]) -> Any:
            eff = profile.get("reasoning_effort") or settings.reasoning_effort
            r = await brain.complete(
                system_prompt=sys_prompt,
                messages=msgs,
                tools=active_tools,
                reasoning_effort=eff,
            )
            if r.raw_error and settings.auto_retry_on_error and any(
                k in r.raw_error for k in ("429", "502", "503", "504", "timeout", "Connection")
            ):
                await asyncio.sleep(1.0)
                r = await brain.complete(
                    system_prompt=sys_prompt,
                    messages=msgs,
                    tools=active_tools,
                    reasoning_effort=eff,
                )
            return r

        sub_hooks = CoordinatorHooks(
            store=self.store, job_manager=self.job_manager, thread_id=parent_tid
        )
        sub_ctx_window = get_context_window(brain_cfg.model, brain_cfg.is_local_endpoint())
        sub_max_steps = max(3, int(settings.max_steps_subagent))
        loop_detector = LoopDetector(window=12, warn_threshold=3)
        last_sub_prompt_tokens = 0
        for step in range(1, sub_max_steps + 1):
            if cancel_ev and cancel_ev.is_set():
                reply = "子 Agent 已随主任务停止信号中止。"
                break
            _compact_working_messages(
                msgs,
                context_window=sub_ctx_window,
                latest_prompt_tokens=last_sub_prompt_tokens,
                threshold_pct=settings.auto_compact_threshold_pct,
            )
            steps = step
            llm_coro = _complete_with_retry(tool_schemas)
            if cancel_ev is not None:
                lt = asyncio.create_task(llm_coro)
                cw = asyncio.create_task(cancel_ev.wait())
                done_l, _ = await asyncio.wait({lt, cw}, return_when=asyncio.FIRST_COMPLETED)
                if cw in done_l and lt not in done_l:
                    lt.cancel()
                    with contextlib.suppress(BaseException):
                        await lt
                    reply = "子 Agent 已随主任务停止信号中止。"
                    break
                cw.cancel()
                resp = lt.result()
            else:
                resp = await llm_coro
            if resp.usage:
                last_sub_prompt_tokens = int(resp.usage.get("prompt_tokens") or 0)
                await _record_sub_usage(resp.usage)
            if resp.raw_error:
                return {"ok": False, "agent_id": agent_id, "error": resp.raw_error, "usage": sub_usage}
            if resp.tool_calls:
                asst_entry: dict[str, Any] = {
                    "role": "assistant",
                    "content": resp.content,
                    "tool_calls": [tc.model_dump() for tc in resp.tool_calls],
                }
                if resp.thinking:
                    asst_entry["reasoning_content"] = resp.thinking
                msgs.append(asst_entry)
                for tc in resp.tool_calls:
                    if cancel_ev and cancel_ev.is_set():
                        break
                    label = TOOL_LABELS.get(tc.name, tc.name)
                    denied_by_approval = False
                    deny_res: dict[str, Any] | None = None
                    if approval_broker is not None:
                        async with approval_broker.lock:
                            if cancel_ev and cancel_ev.is_set():
                                break
                            need_ap, scope_key, ap_reason = approval_broker.check_needed(
                                tool_name=tc.name, settings=settings
                            )
                            if need_ap:
                                if sub_ev_q is None:
                                    denied_by_approval = True
                                    deny_msg = (
                                        f"子 Agent `{profile['name']}` 执行 `{label}` ({tc.name}) 需人工审批，"
                                        "但当前无交互审批流，已按安全策略拒绝。"
                                    )
                                    deny_res = {
                                        "ok": False,
                                        "denied_by_user": True,
                                        "error": deny_msg,
                                        "duration_ms": 0.0,
                                    }
                                else:
                                    ap_id = new_id("apr")
                                    ap_ev = approval_broker.create_request(
                                        approval_id=ap_id, scope_key=scope_key
                                    )
                                    waiters: set[asyncio.Task[Any]] = set()
                                    try:
                                        await sub_ev_q.put(
                                            {
                                                "event": "approval_required",
                                                "data": {
                                                    "approval_id": ap_id,
                                                    "thread_id": parent_tid,
                                                    "call_id": tc.id,
                                                    "tool_name": tc.name,
                                                    "label": f"[子代理:{profile['name']}] {label}",
                                                    "scope_key": scope_key,
                                                    "arguments": tc.arguments,
                                                    "reason": f"[委派子代理 `{profile['name']}`] {ap_reason}",
                                                },
                                            }
                                        )
                                        waiters = {asyncio.create_task(ap_ev.wait())}
                                        if cancel_ev is not None:
                                            waiters.add(asyncio.create_task(cancel_ev.wait()))
                                        await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
                                    finally:
                                        for pw in waiters:
                                            if not pw.done():
                                                pw.cancel()
                                        slot = approval_broker.pending.pop(
                                            ap_id, {"decision": "deny", "reason": "cancelled"}
                                        )
                                    if cancel_ev and cancel_ev.is_set():
                                        break
                                    decision = str(slot["decision"])
                                    await sub_ev_q.put(
                                        {
                                            "event": "approval_resolved",
                                            "data": {
                                                "approval_id": ap_id,
                                                "decision": decision,
                                                "reason": slot.get("reason", ""),
                                            },
                                        }
                                    )
                                    if decision == "deny":
                                        denied_by_approval = True
                                        deny_msg = (
                                            f"用户拒绝子 Agent `{profile['name']}` 执行 `{label}`"
                                            f"（{slot.get('reason') or '人工审批未通过'}）。"
                                        )
                                        deny_res = {
                                            "ok": False,
                                            "denied_by_user": True,
                                            "error": deny_msg,
                                            "duration_ms": 0.0,
                                        }
                    else:
                        need_ap, _, _ = fallback_policy_checker.check_needed(
                            tool_name=tc.name, settings=settings
                        )
                        if need_ap:
                            denied_by_approval = True
                            deny_msg = (
                                f"当前审批策略 `{settings.approval_policy}` 要求人工确认 `{label}` ({tc.name})，"
                                f"子 Agent `{profile['name']}` 在无审批上下文中不得越权执行。"
                            )
                            deny_res = {
                                "ok": False,
                                "denied_by_user": True,
                                "error": deny_msg,
                                "duration_ms": 0.0,
                            }

                    if denied_by_approval and deny_res is not None:
                        res = deny_res
                        ok_hook = False
                        exec_args = tc.arguments
                    else:
                        ok_hook, hook_reason, hook_args = await sub_hooks.pre_tool_use(
                            tc.name, dict(tc.arguments)
                        )
                        exec_args = hook_args if hook_args is not None else tc.arguments
                        if not ok_hook:
                            res = {
                                "ok": False,
                                "blocked_by_hook": True,
                                "error": hook_reason or "被安全护栏拦截",
                                "duration_ms": 0.0,
                            }
                        elif cancel_ev is not None:
                            et = asyncio.create_task(
                                sub_registry.execute(name=tc.name, arguments=exec_args, settings=settings)
                            )
                            cw2 = asyncio.create_task(cancel_ev.wait())
                            done_e, _ = await asyncio.wait({et, cw2}, return_when=asyncio.FIRST_COMPLETED)
                            if cw2 in done_e and et not in done_e:
                                et.cancel()
                                with contextlib.suppress(BaseException):
                                    await asyncio.wait_for(et, timeout=1.5)
                                res = {"ok": False, "cancelled": True, "error": "子 Agent 操作已中止", "duration_ms": 0.0}
                            else:
                                cw2.cancel()
                                res = et.result()
                        else:
                            res = await sub_registry.execute(
                                name=tc.name, arguments=exec_args, settings=settings
                            )
                    tool_recaps.append(f"{tc.name}: {_summarize_tool_result(tc.name, res)}")
                    out_text = _format_tool_output_with_spill(
                        res,
                        repo_root=self.repo_root,
                        call_id=tc.id,
                        max_inline_chars=5000,
                    )
                    is_loop = (
                        ok_hook
                        and not res.get("cancelled")
                        and loop_detector.observe(tc.name, exec_args, _normalize_result_for_loop_detect(res)) == "warn"
                    )
                    if is_loop:
                        out_text += f"\n\n[Loop Detector Warning] {LOOP_WARNING_MESSAGE}"
                    if ok_hook and not res.get("cancelled"):
                        out_text, _ = await sub_hooks.post_tool_use(tc.name, exec_args, res, out_text, is_loop)
                    msgs.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "name": tc.name,
                            "content": out_text,
                        }
                    )
                    if res.get("cancelled"):
                        break
                continue
            reply = resp.content.strip()
            break
        if not reply and not (cancel_ev and cancel_ev.is_set()):
            msgs[:] = _sanitize_llm_messages(msgs)
            msgs.append(
                {
                    "role": "user",
                    "content": "已达子 Agent 步数上限，请立即停止调用工具，总结你的实测结果、关键发现与下一步建议。",
                }
            )
            wrap = await _complete_with_retry([])
            if wrap.usage:
                await _record_sub_usage(wrap.usage)
            if not wrap.raw_error and wrap.content.strip():
                reply = wrap.content.strip()
        return {
            "ok": True,
            "agent_id": profile["id"],
            "agent_name": profile["name"],
            "model": brain_cfg.model,
            "steps": steps,
            "tool_calls": len(tool_recaps),
            "tools_summary": tool_recaps[-30:],
            "usage": sub_usage,
            "response": reply[:8000],
        }

    def _build_runtime_directives(self, settings: AgentRuntimeSettings, role_extra: str = "") -> str:
        lines = ["## 当前运行配置（Harness 与协作模式约束）"]
        lines.append(f"- {EFFORT_PRESETS[settings.reasoning_effort]['directive']}")
        mode = canonical_agent_mode(settings.agent_mode)
        if mode == "plan":
            lines.append(
                "- **【当前模式：规划审阅模式 (Plan & Review · 只读)】**：\n"
                "  1. 你当前仅允许执行只读侦察、读取题包/日志、检索离线知识库 (`search_knowledge` / `load_ctf_skill`) 与分析源码；\n"
                "  2. **严禁**启动求解任务、修改/写入工作区文件、执行攻击脚本或提交 Flag；\n"
                "  3. 输出结构化的《攻击面拆解与多路攻坚计划》（列出每道题优先级、候选漏洞面、建议派发模型与验证路径），等待用户确认后再切回自主指挥官或难题多路攻坚模式执行。"
            )
        elif mode == "swarm_race":
            lines.append(
                "- **【当前模式：难题多路攻坚模式 (Swarm Race)】**：\n"
                "  1. 先用 1–3 步快速完成【规划审阅】（读题/查日志/查离线知识库 + `load_ctf_skill`），明确列出 2–3 条相互独立的攻击假设；\n"
                "  2. 调用 `start_solve_job(mode=\"single\", challenge=..., models=[...], initial_hypotheses=[...与各并发实例一一对应的正交攻击假设...])` 启动多路 Docker UnifiedSolver 第 0 步正交分流竞速；遇到卡点时先用 `inspect_solver_transcript` 诊断具体工具输出，再用 `guide_solve_job(target_agent=...)` 精准纠偏；\n"
                "  3. 用 `wait_for_solve_jobs` 监听结果，任意一路拿到已核验 Flag 立即提交并 `stop_solve_job` 止损释放资源。"
            )
        else:
            lines.append(
                "- **【当前模式：自主指挥官模式 (Auto Coordinator)】**：\n"
                "  - 全权统筹整场赛事：评估题目优先级 → 按需调用 `load_ctf_skill(domain)` → 建题并并发派发多个 Docker UnifiedSolver → `wait_for_solve_jobs` 监听 → 收到卡点/跑偏预警后用 `guide_solve_job` 中途纠偏；\n"
                f"  - **长时未解自动升级规则**：若某题连续运行超过 {settings.auto_escalate_stall_steps} 步 / {settings.auto_escalate_stall_seconds} 秒仍无突破，自动先做【规划审阅】复盘已有证据与排除项，再升级为【难题多路攻坚（多模型 Swarm Race）】！"
            )
        if settings.plan_before_execute and mode != "plan":
            lines.append("- **【先规划再执行 (Plan Before Execute)】**：执行变更/开题/求解操作前，先在文本中给出简明作战计划，再依次调用工具。")
        if role_extra:
            lines.append(f"- **【阶段协同职责】**：\n{role_extra}")
        lines.append(
            f"- 审批策略：`{settings.approval_policy}` | 默认平台：`{settings.default_platform}` | "
            f"默认模型：`{', '.join(settings.default_models)}` | 自动提交：`{'开启' if settings.allow_submit_by_default else '关闭(演练)'}`"
        )
        if os.name == "nt":
            lines.append(
                "- **宿主机环境**：Windows（`run_shell` 运行在 **PowerShell**）。禁止使用 `head` / `ls -la` / `2>/dev/null` 等 Linux 专有语法；多行脚本统一用 `write_workspace_file` 写到 `work/<题号>/` 再 `python` 运行，局部改代码优先用 `patch_workspace_file`。"
            )
        else:
            lines.append(
                "- **宿主机环境**：Linux/macOS（`run_shell` 运行在 `/bin/sh`）；临时脚本建议按题号放 `work/<题号>/`，局部改代码优先用 `patch_workspace_file`。"
            )
        env_cfg = load_solver_env_config(self.store)
        custom_keys = sorted((env_cfg.custom_env_vars or {}).keys())
        if custom_keys:
            lines.append(
                f"- **已注入自定义环境变量（仅列键名，可在 `run_shell` 中直接读取 `$env:KEY` / `os.environ['KEY']`）**：`{', '.join(custom_keys)}`"
            )
        lang_map = {
            "zh": "默认使用清晰干练的结构化中文回复。",
            "en": "Respond concisely in structured English.",
            "bilingual": "以中文为主，关键安全术语保留英文对照。",
        }
        lines.append(f"- 输出语言：{lang_map[settings.response_language]}")
        if settings.custom_instructions.strip():
            lines.append(f"\n### 用户自定义全局指令\n{settings.custom_instructions.strip()}")
        return "\n".join(lines)

    def _build_memory_context(self, settings: AgentRuntimeSettings) -> str:
        if not settings.memory_enabled:
            return "## 长期记忆\n- 当前已关闭长期记忆。"
        mems = self.store.list_memories(limit=15)
        if not mems:
            return "## 长期记忆\n- 暂无保存的记忆；可调用 `save_operator_memory` 记录重要线索或偏好。"
        lines = [f"## 长期记忆（共加载 {len(mems)} 条）"]
        for m in mems:
            lines.append(f"- [{m['category']}] {m['content']}")
        return "\n".join(lines)

    def _build_runtime_context_block(
        self,
        active_challenge: str | None,
        settings: AgentRuntimeSettings,
        thread_id: str = "",
    ) -> str:
        """Dynamic per-turn workspace + competition board snapshot attached ONLY to current user message."""
        ch_root = Path(settings.challenges_dir or "challenges")
        if not ch_root.is_absolute():
            ch_root = self.repo_root / ch_root
        items = scan_challenges(ch_root)
        active_jobs = [j for j in self.job_manager.list_jobs(limit=10) if j.get("running")]
        lines = [
            "<runtime_context>",
            f"工作区题库快照：共 {len(items)} 道本地题，活动中求解器任务 {len(active_jobs)} 个",
        ]
        if active_challenge:
            lines.append(f"- 当前会话聚焦题目: `{active_challenge}`")
        for j in active_jobs[:5]:
            lines.append(
                f"- 🟢 运行中任务: `run_id={j['run_id']}` ({j['mode']} / {j.get('challenge') or j.get('platform')})"
            )
        for c in items[:15]:
            wu = "有题解" if c.get("has_writeup") else "无题解"
            lines.append(f"- `{c['dir_name']}` [{c['category']}] state={c['state']} ({wu})")
        if len(items) > 15:
            lines.append(f"- ... 另有 {len(items) - 15} 道题目，可调用 `list_challenges` 检索")
        if thread_id:
            board = self.store.list_board_items(thread_id)
            synced_board = False
            for b in board:
                rid = str(b.get("solver_run_id") or "").strip()
                if not rid or b.get("status") != "solving":
                    continue
                job = self.job_manager.get_job(rid)
                if job and not job.get("running"):
                    raw_sum = job.get("summary")
                    summary_d: dict[str, Any] = raw_sum if isinstance(raw_sum, dict) else {}
                    self.store.sync_board_for_solver_run(
                        solver_run_id=rid,
                        job_status=str(job.get("status") or "completed"),
                        flags_detected=list(job.get("flags_detected") or []),
                        error_hint=str(summary_d.get("fatal_error") or ""),
                    )
                    synced_board = True
            if synced_board:
                board = self.store.list_board_items(thread_id)
            if board:
                lines.append("\n<competition_board>")
                lines.append("| 题目 | 分类 | 状态 | 靶机 | run_id | Flag/已提交 | 备注 |")
                lines.append("|---|---|---|---|---|---|---|")
                for b in board[:25]:
                    flag_disp = (
                        f"{'✅' if b['submitted'] else '🏁'}{b['candidate_flag'][:28]}"
                        if b["candidate_flag"]
                        else ("✅已提交" if b["submitted"] else "-")
                    )
                    lines.append(
                        f"| {b['challenge_name']} | {b['category']} | {b['status']} | "
                        f"{b['endpoint'][:32] or '-'} | {b['solver_run_id'] or '-'} | "
                        f"{flag_disp} | {b['notes'][:48] or '-'} |"
                    )
                lines.append("</competition_board>")
        lines.append("</runtime_context>")
        return "\n".join(lines)

    def _build_system_prompt(
        self,
        settings: AgentRuntimeSettings,
        role_extra: str = "",
        agent_profile: dict[str, Any] | None = None,
    ) -> str:
        """Build a 100% static session System Prompt so KV Prefix Cache stays warm across turns and steps."""
        profile = agent_profile or self._resolve_agent_profile("ctco")
        persona_lines = [
            f"- **Agent 名称**: {profile.get('name', 'CTCO')} (`{profile.get('id', 'ctco')}` · engine=`{profile.get('engine', 'ctco')}`)"
        ]
        if profile.get("description"):
            persona_lines.append(f"- **定位**: {profile['description']}")
        if profile.get("system_prompt"):
            persona_lines.append(f"\n{profile['system_prompt']}")
        return SYSTEM_PROMPT_TEMPLATE.format(
            agent_persona="\n".join(persona_lines),
            runtime_directives=self._build_runtime_directives(settings, role_extra=role_extra),
            memory_context=self._build_memory_context(settings),
        )

    def _archive_transcript(
        self, thread_id: str, messages: list[dict[str, Any]], *, reason: str = "compaction"
    ) -> str:
        """Append pre-compaction messages to `.runtime/transcripts/<thread_id>.jsonl`."""
        safe_tid = _SAFE_FILE_ID_RE.sub("_", thread_id or "thread")[:64]
        rel_path = f".runtime/transcripts/{safe_tid}.jsonl"
        ok = archive_transcript_jsonl(
            self.repo_root / ".runtime" / "transcripts" / f"{safe_tid}.jsonl",
            messages,
            reason=reason,
        )
        return rel_path if ok else ""

    async def _compact_messages_llm(
        self,
        *,
        thread_id: str,
        brain: LLMBrainClient,
        working_messages: list[dict[str, Any]],
        context_window: int,
        latest_prompt_tokens: int = 0,
        threshold_pct: int = 72,
        persist_to_ledger: bool = True,
        asst_msg_id: str = "",
    ) -> tuple[bool, str]:
        """Delegate threshold LLM compaction to the shared `backend.runtime` primitive."""
        safe_tid = _SAFE_FILE_ID_RE.sub("_", thread_id or "thread")[:64]
        rel_path = f".runtime/transcripts/{safe_tid}.jsonl"
        did_compact, summary_text, keep_tail = await compact_messages_llm(
            brain=brain,
            working_messages=working_messages,
            context_window=context_window,
            latest_prompt_tokens=latest_prompt_tokens,
            threshold_pct=threshold_pct,
            keep_tail=8,
            archive_path=self.repo_root / ".runtime" / "transcripts" / f"{safe_tid}.jsonl",
            archive_display_path=rel_path,
        )
        if did_compact and persist_to_ledger:
            self.store.append_llm_compaction(
                thread_id,
                summary_text=summary_text,
                keep_tail=keep_tail,
                chat_message_id=asst_msg_id,
            )
        return did_compact, (rel_path if did_compact else "")

    def _legacy_rows_to_llm_items(
        self,
        rows: list[dict[str, Any]],
        settings: AgentRuntimeSettings,
    ) -> list[dict[str, Any]]:
        """Convert legacy UI `chat_messages` rows into LLM message items (backward compatibility)."""
        compact_idx = -1
        for i, r in enumerate(rows):
            if r["role"] == "system_summary" or (r.get("metadata") or {}).get("is_compaction"):
                compact_idx = i
        if compact_idx >= 0:
            rows = rows[compact_idx:]

        window = settings.context_window_turns if settings.auto_compaction else 100
        recent = rows[-window:]
        img_user_indices = [
            i
            for i, row in enumerate(recent)
            if row["role"] == "user" and bool((row.get("metadata") or {}).get("images"))
        ]
        keep_img_indices = set(img_user_indices[-4:])
        msgs: list[dict[str, Any]] = []
        for idx, r in enumerate(recent):
            role = r["role"]
            if role == "system_summary":
                msgs.append({"role": "user", "content": f"【此前对话的 /compact 智能压缩摘要】\n{r['content']}"})
                continue
            if role not in {"user", "assistant"}:
                continue
            content = r["content"]
            if role == "assistant" and r.get("tool_events"):
                rich_recap = _summarize_tool_events_rich(
                    r["tool_events"],
                    step_notes=(r.get("metadata") or {}).get("step_notes"),
                    max_chars=6000,
                )
                content = f"{content}\n\n[上轮已执行工具与成果摘要]\n{rich_recap}"
            entry: dict[str, Any] = {"role": role, "content": content}
            if role == "user" and settings.enable_image_upload and settings.image_send_to_brain and idx in keep_img_indices:
                hist_imgs = (r.get("metadata") or {}).get("images") or []
                if hist_imgs:
                    entry["images"] = hist_imgs
            msgs.append(entry)
        return _sanitize_llm_messages(msgs)

    def _load_history_for_llm(
        self,
        thread_id: str,
        settings: AgentRuntimeSettings,
        current_turn_images: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        structured = self.store.list_llm_items(thread_id, after_last_compaction=True)
        if structured:
            allow_imgs = bool(settings.enable_image_upload and settings.image_send_to_brain)
            img_user_indices = [
                i
                for i, item in enumerate(structured)
                if item.get("role") == "user" and bool(item.get("images"))
            ]
            keep_img_indices = set(img_user_indices[-4:]) if allow_imgs else set()
            processed: list[dict[str, Any]] = []
            for idx, item in enumerate(structured):
                copied = dict(item)
                if copied.get("images") and idx not in keep_img_indices:
                    copied.pop("images", None)
                processed.append(copied)
            if allow_imgs and current_turn_images:
                for item in reversed(processed):
                    if item.get("role") == "user":
                        if not item.get("images"):
                            item["images"] = current_turn_images
                        break
            return _sanitize_llm_messages(processed)

        rows = self.store.list_chat_messages(thread_id)
        msgs = self._legacy_rows_to_llm_items(rows, settings)
        if current_turn_images and settings.enable_image_upload and settings.image_send_to_brain:
            for m in reversed(msgs):
                if m.get("role") == "user":
                    m["images"] = current_turn_images
                    break
        return msgs

    async def compact_thread(
        self,
        thread_id: str,
        *,
        brain_override: BrainConfig | None = None,
    ) -> dict[str, Any]:
        structured = self.store.list_llm_items(thread_id, after_last_compaction=True)
        rows = self.store.list_chat_messages(thread_id)
        if not structured and not rows:
            return {"ok": False, "error": "当前对话为空，无需压缩。"}

        keep_tail: list[dict[str, Any]] = []
        archive_rel = ""
        if structured:
            before_tokens = _estimate_messages_tokens(structured)
            if len(structured) > 8:
                split_idx = _find_compaction_split(structured, keep_tail=6)
                to_summarize = structured[:split_idx] if split_idx > 1 else structured
                keep_tail = structured[split_idx:] if split_idx > 1 else []
            else:
                to_summarize = structured
            archive_rel = self._archive_transcript(thread_id, to_summarize, reason="manual_compact")
            transcript = _render_messages_for_compaction(to_summarize, max_chars=28000)
            compacted_count = len(to_summarize)
        else:
            start_i = 0
            for idx, r in enumerate(rows):
                if r["role"] == "system_summary" or (r.get("metadata") or {}).get("is_compaction"):
                    start_i = idx
            active_rows = rows[start_i:]
            before_tokens = sum(
                estimate_text_tokens(r.get("content", ""))
                + estimate_text_tokens(json.dumps(r.get("tool_events") or [], ensure_ascii=False))
                for r in active_rows
            )
            parts: list[str] = []
            for r in active_rows:
                t_recap = ""
                if r.get("tool_events"):
                    t_recap = "\n" + _summarize_tool_events_rich(
                        r["tool_events"],
                        step_notes=(r.get("metadata") or {}).get("step_notes"),
                        max_chars=12000,
                    )
                parts.append(f"[{r['role']}] {r['content'][:2000]}{t_recap}")
            transcript = "\n\n".join(parts)[-28000:]
            archive_rel = self._archive_transcript(
                thread_id,
                [{"role": r["role"], "content": r.get("content", "")} for r in active_rows],
                reason="manual_compact_legacy",
            )
            compacted_count = len(active_rows)

        brain_cfg = brain_override or load_brain_config(self.store)
        summary_text = ""
        used_llm = False
        if brain_cfg.is_configured():
            brain = LLMBrainClient(brain_cfg, transport=self.transport)
            resp = await brain.complete(
                system_prompt=COMPACTION_SYSTEM_PROMPT,
                messages=[{"role": "user", "content": transcript}],
                tools=[],
                reasoning_effort="low",
            )
            if not resp.raw_error and resp.content.strip():
                summary_text = resp.content.strip()
                used_llm = True

        if not summary_text:
            if structured:
                summary_text = "### 阶段性对话上下文压缩摘要\n" + _render_messages_for_compaction(
                    structured[-6:], max_chars=2000
                )
            else:
                bullets = [f"- [{r['role']}] {r['content'][:180]}" for r in rows[-6:]]
                summary_text = "### 阶段性对话上下文压缩摘要\n" + "\n".join(bullets)

        if archive_rel:
            summary_text += (
                f"\n\n> 完整历史归档：`{archive_rel}`（共压缩 {compacted_count} 条记录，保留最近 {len(keep_tail)} 条原文消息）。"
            )

        after_tokens = estimate_text_tokens(summary_text) + _estimate_messages_tokens(keep_tail)
        ctx_win = get_context_window(brain_cfg.model, brain_cfg.is_local_endpoint())
        compact_msg_id = new_id("msg")
        self.store.append_llm_compaction(
            thread_id,
            summary_text=summary_text,
            keep_tail=keep_tail,
            chat_message_id=compact_msg_id,
        )
        saved = self.store.append_chat_message(
            msg_id=compact_msg_id,
            thread_id=thread_id,
            role="system_summary",
            content=summary_text,
            metadata={
                "is_compaction": True,
                "used_llm": used_llm,
                "compacted_messages": compacted_count,
                "kept_tail_items": len(keep_tail),
                "archive_path": archive_rel,
                "before_tokens_est": before_tokens,
                "after_tokens_est": after_tokens,
                "context_window": ctx_win,
                "saved_pct": round(max(0.0, (1.0 - after_tokens / max(before_tokens, 1)) * 100.0), 1),
            },
        )
        return {
            "ok": True,
            "message": saved,
            "before_tokens": before_tokens,
            "after_tokens": after_tokens,
            "archive_path": archive_rel,
        }

    async def _run_react_subloop(
        self,
        *,
        brain: LLMBrainClient,
        brain_cfg: BrainConfig,
        settings: AgentRuntimeSettings,
        thread_id: str,
        system_prompt: str,
        working_messages: list[dict[str, Any]],
        allowed_tools: set[str] | None,
        agent_role: str | None,
        role_title_override: str | None,
        cancel_event: asyncio.Event | None,
        steer_queue: asyncio.Queue[dict[str, Any]] | None,
        approval_broker: ApprovalBroker | None,
        all_tool_events: list[dict[str, Any]],
        all_thinking: list[str],
        all_step_notes: list[dict[str, Any]],
        usage_acc: dict[str, Any],
        max_steps: int = 200,
        persist_to_ledger: bool = True,
        asst_msg_id: str = "",
    ) -> AsyncIterator[dict[str, Any]]:
        tool_schemas = self.registry.get_tool_schemas(settings=settings, allowed_names=allowed_tools)
        final_text = ""
        steps_used = 0
        role_label = role_title_override or (
            TEAM_ROLE_DEFS[agent_role]["title"] if agent_role in TEAM_ROLE_DEFS else ""
        )
        role_prefix = f"[{role_label}] " if role_label else ""
        loop_detector = LoopDetector(window=12, warn_threshold=3)
        hooks = CoordinatorHooks(store=self.store, job_manager=self.job_manager, thread_id=thread_id)
        warned_vision_drop = False

        def _drain_steer() -> list[dict[str, Any]]:
            steered: list[dict[str, Any]] = []
            if not steer_queue:
                return steered
            while True:
                try:
                    steered.append(steer_queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            ev_s = _ACTIVE_STEER_EVENT.get()
            if ev_s is not None:
                ev_s.clear()
            return steered

        step = 0
        last_prompt_tokens = 0
        while step < max_steps:
            if cancel_event and cancel_event.is_set():
                final_text = (
                    f"{final_text}\n\n> ⏹️ 已在运行中途手动停止（已保留以上 {len(all_tool_events)} 次已完成操作与证据）。"
                    f"{_build_stop_checkpoint_summary(all_tool_events)}"
                ).strip()
                break

            drained = _drain_steer()
            sys_msgs = [m for m in drained if m.get("is_system_event")]
            user_msgs = [m for m in drained if not m.get("is_system_event")]
            if sys_msgs:
                # Deduplicate & batch all subagent system alerts arrived before this step into one clean card
                unique_lines: list[str] = []
                for sm in sys_msgs:
                    txt = str(sm.get("content") or "").strip()
                    if txt and txt not in unique_lines:
                        unique_lines.append(txt)
                if unique_lines:
                    merged_sys = "\n".join(f"- {ln}" for ln in unique_lines) if len(unique_lines) > 1 else unique_lines[0]
                    steer_item = {
                        "role": "user",
                        "content": f"<subagent_notification>\n{merged_sys}\n</subagent_notification>",
                    }
                    working_messages.append(steer_item)
                    if persist_to_ledger:
                        self.store.append_llm_items(
                            thread_id, [steer_item], chat_message_id=asst_msg_id
                        )
                    note_rec = {
                        "id": new_id("note"),
                        "step": step + 1,
                        "agent_role": agent_role,
                        "before_call_id": "",
                        "kind": "text",
                        "text": f"📣 **子代理自动汇报**：\n{merged_sys}" if len(unique_lines) > 1 else f"📣 **子代理自动汇报**：{merged_sys}",
                    }
                    all_step_notes.append(note_rec)
                    yield {"event": "assistant_note", "data": note_rec}
                    yield {
                        "event": "status",
                        "data": {
                            "step": step + 1,
                            "model": brain_cfg.model,
                            "agent_role": agent_role,
                            "message": f"{role_prefix}📣 收到求解器子代理自动汇报，正在调度处理...",
                        },
                    }
            for s_msg in user_msgs:
                steer_item = {
                    "role": "user",
                    "content": f"【用户在运行途中实时追加了新指令，请立即响应】\n{s_msg['content']}",
                }
                working_messages.append(steer_item)
                if persist_to_ledger:
                    self.store.append_llm_items(
                        thread_id,
                        [steer_item],
                        chat_message_id=str(s_msg.get("id") or asst_msg_id),
                    )
                yield {"event": "user_steered", "data": s_msg}

            if settings.auto_compaction:
                compact_coro = self._compact_messages_llm(
                    thread_id=thread_id,
                    brain=brain,
                    working_messages=working_messages,
                    context_window=int(
                        usage_acc.get("context_window")
                        or get_context_window(brain_cfg.model, brain_cfg.is_local_endpoint())
                    ),
                    latest_prompt_tokens=last_prompt_tokens,
                    threshold_pct=settings.auto_compact_threshold_pct,
                    persist_to_ledger=persist_to_ledger,
                    asst_msg_id=asst_msg_id,
                )
                if cancel_event is not None:
                    c_task = asyncio.create_task(compact_coro)
                    stop_w = asyncio.create_task(cancel_event.wait())
                    done_c, _ = await asyncio.wait(
                        {c_task, stop_w}, return_when=asyncio.FIRST_COMPLETED
                    )
                    if stop_w in done_c and c_task not in done_c:
                        c_task.cancel()
                        with contextlib.suppress(BaseException):
                            await c_task
                        did_compact, archive_rel = False, ""
                    else:
                        stop_w.cancel()
                        did_compact, archive_rel = c_task.result()
                else:
                    did_compact, archive_rel = await compact_coro
                if cancel_event and cancel_event.is_set():
                    final_text = (
                        f"{final_text}\n\n> ⏹️ 已在运行中途手动停止（已保留以上 {len(all_tool_events)} 次已完成操作与证据）。"
                        f"{_build_stop_checkpoint_summary(all_tool_events)}"
                    ).strip()
                    break
                if did_compact:
                    last_prompt_tokens = 0
                    arch_note = f"（原文归档至 {archive_rel}）" if archive_rel else ""
                    yield {
                        "event": "status",
                        "data": {
                            "step": step,
                            "model": brain_cfg.model,
                            "agent_role": agent_role,
                            "message": f"{role_prefix}🗜️ 上下文触发阈值，已完成 6 栏结构化压缩并保留近期原文{arch_note}，继续执行...",
                        },
                    }

            step += 1
            steps_used = step
            yield {
                "event": "status",
                "data": {
                    "step": step,
                    "model": brain_cfg.model,
                    "agent_role": agent_role,
                    "message": f"{role_prefix}大脑 {brain_cfg.model} ({settings.reasoning_effort}) 推理中（第 {step} 步）...",
                },
            }

            delta_q: asyncio.Queue[tuple[str, str] | None] = asyncio.Queue()

            async def _on_delta(
                kind: str,
                chunk: str,
                q: asyncio.Queue[tuple[str, str] | None] = delta_q,
            ) -> None:
                if kind == "thinking_delta" and not settings.show_thinking_trace:
                    return
                await q.put((kind, chunk))

            async def _call_llm(
                q: asyncio.Queue[tuple[str, str] | None] = delta_q,
            ) -> Any:
                try:
                    r = await brain.complete(
                        system_prompt=system_prompt,
                        messages=working_messages,
                        tools=tool_schemas,
                        reasoning_effort=settings.reasoning_effort,
                        on_delta=_on_delta,
                    )
                    if r.raw_error and settings.auto_retry_on_error and any(
                        k in r.raw_error for k in ("429", "502", "503", "504", "timeout", "Connection")
                    ):
                        await q.put(("content_reset", ""))
                        await asyncio.sleep(1.0)
                        r = await brain.complete(
                            system_prompt=system_prompt,
                            messages=working_messages,
                            tools=tool_schemas,
                            reasoning_effort=settings.reasoning_effort,
                            on_delta=_on_delta,
                        )
                    return r
                finally:
                    await q.put(None)

            llm_task = asyncio.create_task(_call_llm())
            cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event else None
            streamed_any_content = False

            while True:
                if cancel_event and cancel_event.is_set():
                    llm_task.cancel()
                    break
                get_task = asyncio.create_task(delta_q.get())
                wait_set: set[asyncio.Task[Any]] = {get_task}
                if cancel_task:
                    wait_set.add(cancel_task)
                done, _ = await asyncio.wait(wait_set, return_when=asyncio.FIRST_COMPLETED)
                if cancel_task and cancel_task in done:
                    get_task.cancel()
                    llm_task.cancel()
                    break
                item = get_task.result()
                if item is None:
                    break
                dkind, dchunk = item
                if dkind == "content_reset":
                    streamed_any_content = False
                    yield {"event": "content_reset", "data": {"step": step, "agent_role": agent_role}}
                    continue
                if dkind == "content_delta":
                    streamed_any_content = True
                yield {"event": dkind, "data": {"step": step, "agent_role": agent_role, "delta": dchunk}}

            if cancel_task and not cancel_task.done():
                cancel_task.cancel()

            if cancel_event and cancel_event.is_set():
                final_text = (
                    f"{final_text}\n\n> ⏹️ 已在运行中途手动停止（已保留以上 {len(all_tool_events)} 次已完成操作与证据）。"
                    f"{_build_stop_checkpoint_summary(all_tool_events)}"
                ).strip()
                break

            resp = await llm_task

            if resp.usage:
                pt = int(resp.usage.get("prompt_tokens") or 0)
                cpt = int(resp.usage.get("cached_prompt_tokens") or 0)
                ct = int(resp.usage.get("completion_tokens") or 0)
                last_prompt_tokens = pt
                usage_acc["prompt_tokens"] += pt
                usage_acc["cached_prompt_tokens"] = int(usage_acc.get("cached_prompt_tokens") or 0) + cpt
                usage_acc["completion_tokens"] += ct
                usage_acc["total_tokens"] = usage_acc["prompt_tokens"] + usage_acc["completion_tokens"]
                usage_acc["latest_context_tokens"] = pt + ct
                usage_acc["cache_hit_pct"] = round(
                    (usage_acc["cached_prompt_tokens"] / max(usage_acc["prompt_tokens"], 1)) * 100.0,
                    1,
                )
                usage_acc["context_window"] = int(
                    resp.usage.get("context_window")
                    or get_context_window(brain_cfg.model, brain_cfg.is_local_endpoint())
                )
                usage_acc["estimated_cost_usd"] = round(
                    usage_acc["estimated_cost_usd"]
                    + float(
                        resp.usage.get("estimated_cost_usd")
                        or estimate_cost_usd(
                            brain_cfg.model,
                            pt,
                            ct,
                            brain_cfg.is_local_endpoint(),
                            cached_prompt_tokens=cpt,
                        )
                    ),
                    6,
                )
                yield {"event": "usage_update", "data": dict(usage_acc)}

            if resp.raw_error:
                final_text = (
                    f"❌ **调用大脑模型 `{brain_cfg.model}` 失败**\n\n"
                    f"```\n{resp.raw_error}\n```\n\n"
                    "请点击右上角 **「配置大脑模型」** 检查 Base URL、API Key 或模型名后重试。"
                )
                yield {"event": "error", "data": {"message": resp.raw_error}}
                break

            if resp.vision_dropped and not warned_vision_drop:
                warned_vision_drop = True
                warn_txt = (
                    f"⚠️ 当前模型 `{brain_cfg.model}` 不支持图片输入（已自动剥离截图以纯文本继续）。"
                    "如需识别截图中的 Token / 题目信息，请切换支持视觉的模型或将关键文本粘贴到对话中。"
                )
                warn_note = {
                    "id": new_id("note"),
                    "step": step,
                    "agent_role": agent_role,
                    "before_call_id": resp.tool_calls[0].id if resp.tool_calls else "",
                    "kind": "text",
                    "text": warn_txt,
                }
                all_step_notes.append(warn_note)
                yield {"event": "assistant_note", "data": warn_note}

            if resp.thinking and settings.show_thinking_trace:
                tagged = f"{role_prefix}{resp.thinking}" if role_prefix else resp.thinking
                all_thinking.append(tagged)
                yield {
                    "event": "thinking",
                    "data": {"step": step, "agent_role": agent_role, "thinking": tagged},
                }

            if resp.tool_calls:
                first_call_id = resp.tool_calls[0].id
                note_text = resp.content.strip()
                if note_text:
                    note_rec = {
                        "id": new_id("note"),
                        "step": step,
                        "agent_role": agent_role,
                        "before_call_id": first_call_id,
                        "kind": "text",
                        "text": note_text,
                    }
                    all_step_notes.append(note_rec)
                    yield {"event": "assistant_note", "data": note_rec}
                elif resp.thinking and settings.show_thinking_trace:
                    think_rec = {
                        "id": new_id("note"),
                        "step": step,
                        "agent_role": agent_role,
                        "before_call_id": first_call_id,
                        "kind": "thinking",
                        "text": resp.thinking.strip(),
                    }
                    all_step_notes.append(think_rec)
                    yield {"event": "assistant_note", "data": think_rec}
                if streamed_any_content:
                    yield {"event": "content_reset", "data": {"step": step, "agent_role": agent_role}}
                asst_msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": resp.content,
                    "tool_calls": [tc.model_dump() for tc in resp.tool_calls],
                }
                if resp.thinking:
                    asst_msg["reasoning_content"] = resp.thinking
                working_messages.append(asst_msg)
                batch_tool_msgs: list[dict[str, Any]] = []

                for tc in resp.tool_calls:
                    if cancel_event and cancel_event.is_set():
                        break
                    label = TOOL_LABELS.get(tc.name, tc.name)
                    if approval_broker is not None:
                        async with approval_broker.lock:
                            if cancel_event and cancel_event.is_set():
                                break
                            need_ap, scope_key, ap_reason = approval_broker.check_needed(
                                tool_name=tc.name, settings=settings
                            )
                            if need_ap:
                                ap_id = new_id("apr")
                                ap_ev = approval_broker.create_request(approval_id=ap_id, scope_key=scope_key)
                                waiters: set[asyncio.Task[Any]] = set()
                                try:
                                    yield {
                                        "event": "approval_required",
                                        "data": {
                                            "approval_id": ap_id,
                                            "thread_id": thread_id,
                                            "call_id": tc.id,
                                            "tool_name": tc.name,
                                            "label": label,
                                            "scope_key": scope_key,
                                            "arguments": tc.arguments,
                                            "reason": ap_reason,
                                        },
                                    }
                                    waiters = {asyncio.create_task(ap_ev.wait())}
                                    if cancel_event:
                                        waiters.add(asyncio.create_task(cancel_event.wait()))
                                    await asyncio.wait(
                                        waiters, return_when=asyncio.FIRST_COMPLETED
                                    )
                                finally:
                                    for pw in waiters:
                                        if not pw.done():
                                            pw.cancel()
                                    slot = approval_broker.pending.pop(
                                        ap_id, {"decision": "deny", "reason": "cancelled"}
                                    )
                                if cancel_event and cancel_event.is_set():
                                    break
                                decision = str(slot["decision"])
                                yield {
                                    "event": "approval_resolved",
                                    "data": {
                                        "approval_id": ap_id,
                                        "decision": decision,
                                        "reason": slot.get("reason", ""),
                                    },
                                }
                                if decision == "deny":
                                    deny_msg = f"用户拒绝执行 `{label}`（{slot.get('reason') or '人工审批未通过'}）。"
                                    denied_ev = {
                                        "call_id": tc.id,
                                        "step": step,
                                        "agent_role": agent_role,
                                        "name": tc.name,
                                        "label": label,
                                        "ok": False,
                                        "duration_ms": 0,
                                        "arguments": tc.arguments,
                                        "summary": deny_msg,
                                        "result": {"denied_by_user": True, "reason": slot.get("reason", "")},
                                        "review_status": "dismissed",
                                    }
                                    all_tool_events.append(denied_ev)
                                    yield {"event": "tool_end", "data": denied_ev}
                                    denied_tool_msg = {
                                        "role": "tool",
                                        "tool_call_id": tc.id,
                                        "name": tc.name,
                                        "content": json.dumps(
                                            {"ok": False, "denied_by_user": True, "message": deny_msg},
                                            ensure_ascii=False,
                                        ),
                                    }
                                    working_messages.append(denied_tool_msg)
                                    batch_tool_msgs.append(denied_tool_msg)
                                    continue

                    yield {
                        "event": "tool_start",
                        "data": {
                            "call_id": tc.id,
                            "step": step,
                            "agent_role": agent_role,
                            "name": tc.name,
                            "label": label,
                            "arguments": tc.arguments,
                        },
                    }
                    hook_allowed, hook_reason, hook_args = await hooks.pre_tool_use(tc.name, dict(tc.arguments))
                    exec_args = hook_args if hook_args is not None else tc.arguments
                    if not hook_allowed:
                        tool_res: dict[str, Any] = {
                            "ok": False,
                            "blocked_by_hook": True,
                            "error": hook_reason or "被确定性安全/语法护栏拦截",
                            "duration_ms": 0.0,
                        }
                    else:
                        sub_ev_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
                        sub_q_token = _ACTIVE_SUBAGENT_EVENT_QUEUE.set(sub_ev_q)
                        sub_broker_token = _ACTIVE_APPROVAL_BROKER.set(approval_broker)
                        sub_settings_token = _ACTIVE_SETTINGS.set(settings)
                        sub_usage_token = _ACTIVE_USAGE_ACC.set(usage_acc)

                        async def _exec_with_sub_queue(
                            _name: str = tc.name,
                            _args: dict[str, Any] = exec_args,
                            _q: asyncio.Queue[dict[str, Any] | None] = sub_ev_q,
                        ) -> dict[str, Any]:
                            try:
                                return await self.registry.execute(
                                    name=_name, arguments=_args, settings=settings
                                )
                            finally:
                                await _q.put(None)

                        try:
                            exec_task = asyncio.create_task(_exec_with_sub_queue())
                            c_wait = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
                            cancelled_mid_tool = False
                            while True:
                                q_get = asyncio.create_task(sub_ev_q.get())
                                wait_set_t: set[asyncio.Task[Any]] = {q_get}
                                if c_wait is not None:
                                    wait_set_t.add(c_wait)
                                done_t, _ = await asyncio.wait(
                                    wait_set_t, return_when=asyncio.FIRST_COMPLETED
                                )
                                if c_wait is not None and c_wait in done_t and q_get not in done_t:
                                    q_get.cancel()
                                    exec_task.cancel()
                                    cancelled_mid_tool = True
                                    try:
                                        await asyncio.wait_for(exec_task, timeout=1.5)
                                    except BaseException:
                                        pass
                                    break
                                sub_ev = q_get.result()
                                if sub_ev is None:
                                    break
                                yield sub_ev
                            if c_wait is not None and not c_wait.done():
                                c_wait.cancel()
                            if cancelled_mid_tool:
                                tool_res = {
                                    "ok": False,
                                    "cancelled": True,
                                    "error": "操作已随停止信号中断",
                                    "duration_ms": 0.0,
                                }
                            else:
                                tool_res = await exec_task
                        finally:
                            _ACTIVE_USAGE_ACC.reset(sub_usage_token)
                            _ACTIVE_SETTINGS.reset(sub_settings_token)
                            _ACTIVE_APPROVAL_BROKER.reset(sub_broker_token)
                            _ACTIVE_SUBAGENT_EVENT_QUEUE.reset(sub_q_token)
                    summary = _summarize_tool_result(tc.name, tool_res)
                    ev_record = {
                        "call_id": tc.id,
                        "step": step,
                        "agent_role": agent_role,
                        "name": tc.name,
                        "label": label,
                        "ok": bool(tool_res.get("ok")),
                        "duration_ms": tool_res.get("duration_ms", 0),
                        "arguments": exec_args,
                        "summary": summary,
                        "result": tool_res.get("result") if tool_res.get("ok") else {"error": tool_res.get("error")},
                        "review_status": "pending",
                    }
                    all_tool_events.append(ev_record)
                    yield {"event": "tool_end", "data": ev_record}
                    if tc.name == "update_task_board" and tool_res.get("ok"):
                        yield {
                            "event": "board_updated",
                            "data": {"thread_id": thread_id, "items": self.store.list_board_items(thread_id)},
                        }
                    tool_text = _format_tool_output_with_spill(
                        tool_res,
                        repo_root=self.repo_root,
                        call_id=tc.id,
                        max_inline_chars=6000,
                    )
                    is_loop = (
                        hook_allowed
                        and loop_detector.observe(tc.name, exec_args, _normalize_result_for_loop_detect(tool_res)) == "warn"
                    )
                    if is_loop:
                        tool_text += f"\n\n[Loop Detector Warning] {LOOP_WARNING_MESSAGE}"
                        yield {
                            "event": "status",
                            "data": {
                                "step": step,
                                "model": brain_cfg.model,
                                "agent_role": agent_role,
                                "message": f"{role_prefix}🔁 检测到重复工具调用循环，已向模型注入换向提醒与离线知识提示...",
                            },
                        }
                    if hook_allowed and not tool_res.get("cancelled"):
                        tool_text, new_cands = await hooks.post_tool_use(
                            tc.name, exec_args, tool_res, tool_text, is_loop
                        )
                        if new_cands:
                            yield {
                                "event": "flag_candidate",
                                "data": {"thread_id": thread_id, "step": step, "flags": new_cands},
                            }
                    tool_msg = {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "name": tc.name,
                        "content": tool_text,
                    }
                    working_messages.append(tool_msg)
                    batch_tool_msgs.append(tool_msg)
                    if tool_res.get("cancelled"):
                        break

                if persist_to_ledger and batch_tool_msgs:
                    done_ids = {str(m.get("tool_call_id") or "") for m in batch_tool_msgs}
                    done_tcs = [
                        tc_d
                        for tc_d in (asst_msg.get("tool_calls") or [])
                        if isinstance(tc_d, dict) and str(tc_d.get("id") or "") in done_ids
                    ]
                    if done_tcs:
                        persisted_asst = {**asst_msg, "tool_calls": done_tcs}
                        self.store.append_llm_items(
                            thread_id,
                            [persisted_asst, *batch_tool_msgs],
                            chat_message_id=asst_msg_id,
                        )
                if cancel_event and cancel_event.is_set():
                    final_text = (
                        f"{final_text}\n\n> ⏹️ 已在运行中途手动停止（已保留以上 {len(all_tool_events)} 次已完成操作与证据）。"
                        f"{_build_stop_checkpoint_summary(all_tool_events)}"
                    ).strip()
                    break
                continue

            # Before concluding the turn, check if a user steer / subagent alert arrived during the final LLM step
            late_steers = _drain_steer()
            if late_steers and step < max_steps and not (cancel_event and cancel_event.is_set()):
                if resp.content.strip():
                    draft_asst = {"role": "assistant", "content": resp.content.strip()}
                    working_messages.append(draft_asst)
                    if persist_to_ledger:
                        self.store.append_llm_items(
                            thread_id, [draft_asst], chat_message_id=asst_msg_id
                        )
                    draft_note = {
                        "id": new_id("note"),
                        "step": step,
                        "agent_role": agent_role,
                        "before_call_id": "",
                        "kind": "text",
                        "text": resp.content.strip(),
                    }
                    all_step_notes.append(draft_note)
                    yield {"event": "assistant_note", "data": draft_note}
                # Re-enqueue drained items so top-of-loop processes & persists them uniformly
                if steer_queue is not None:
                    for item in late_steers:
                        steer_queue.put_nowait(item)
                continue

            final_text = resp.content.strip() or "（模型未输出正文）"
            if persist_to_ledger and agent_role is None and steps_used > 0:
                stop_note = await hooks.pre_stop_check()
                if stop_note:
                    final_text = f"{final_text}\n\n{stop_note}"
            break

        # Forced wrap-up summary when max_steps is reached so handoffs / final reply are never blank
        if not final_text and not (cancel_event and cancel_event.is_set()) and steps_used >= max_steps:
            yield {
                "event": "status",
                "data": {
                    "step": steps_used,
                    "model": brain_cfg.model,
                    "agent_role": agent_role,
                    "message": f"{role_prefix}已达本阶段步数上限 ({max_steps})，正在生成交接总结简报...",
                },
            }
            working_messages[:] = _sanitize_llm_messages(working_messages)
            working_messages.append(
                {
                    "role": "user",
                    "content": "已到达本阶段工具步数上限，请立即停止调用工具，仅基于以上真实工具返回结果整理一份精炼结构化的交接/阶段总结简报。",
                }
            )
            wrap_coro = brain.complete(
                system_prompt=system_prompt,
                messages=working_messages,
                tools=[],
                reasoning_effort=settings.reasoning_effort,
            )
            if cancel_event is not None:
                wt = asyncio.create_task(wrap_coro)
                cw_w = asyncio.create_task(cancel_event.wait())
                done_w, _ = await asyncio.wait({wt, cw_w}, return_when=asyncio.FIRST_COMPLETED)
                if cw_w in done_w and wt not in done_w:
                    wt.cancel()
                    with contextlib.suppress(BaseException):
                        await wt
                    wrap_resp = None
                    final_text = (
                        f"> ⏹️ 已在运行中途手动停止（已保留以上 {len(all_tool_events)} 次已完成操作与证据）。"
                        f"{_build_stop_checkpoint_summary(all_tool_events)}"
                    ).strip()
                else:
                    cw_w.cancel()
                    wrap_resp = wt.result()
            else:
                wrap_resp = await wrap_coro
            if wrap_resp is not None:
                if wrap_resp.usage:
                    pt = int(wrap_resp.usage.get("prompt_tokens") or 0)
                    ct = int(wrap_resp.usage.get("completion_tokens") or 0)
                    usage_acc["prompt_tokens"] += pt
                    usage_acc["completion_tokens"] += ct
                    usage_acc["total_tokens"] = usage_acc["prompt_tokens"] + usage_acc["completion_tokens"]
                    usage_acc["latest_context_tokens"] = pt + ct
                    yield {"event": "usage_update", "data": dict(usage_acc)}
                if not wrap_resp.raw_error and wrap_resp.content.strip():
                    final_text = wrap_resp.content.strip()
                else:
                    final_text = f"（本阶段已执行 {steps_used} 步并自动交棒，请结合工具记录继续推进。）"

        yield {"event": "_subloop_done", "data": {"content": final_text, "steps": steps_used}}

    async def run_turn_stream(
        self,
        *,
        thread_id: str,
        user_message: str,
        challenge_name: str | None = None,
        agent_id: str | None = None,
        images: list[dict[str, Any]] | None = None,
        cancel_event: asyncio.Event | None = None,
        steer_queue: asyncio.Queue[dict[str, Any]] | None = None,
        steer_event: asyncio.Event | None = None,
        approval_broker: ApprovalBroker | None = None,
        settings_override: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        thr = self.store.get_chat_thread(thread_id)
        if not thr:
            thr = self.store.create_chat_thread(
                thread_id=thread_id,
                title=user_message[:28] or "新 CTCO 协调对话",
                challenge_name=challenge_name,
                agent_id=agent_id or "ctco",
            )
        else:
            patch_ch = challenge_name is not None and challenge_name != thr.get("challenge_name")
            patch_ag = bool(agent_id) and agent_id != thr.get("agent_id")
            if patch_ch or patch_ag:
                thr = (
                    self.store.update_chat_thread(
                        thread_id,
                        challenge_name=challenge_name if patch_ch else None,
                        update_challenge=patch_ch,
                        agent_id=agent_id if patch_ag else None,
                    )
                    or thr
                )
        active_challenge = thr.get("challenge_name")
        agent_profile = self._resolve_agent_profile(agent_id or thr.get("agent_id"))
        agent_allowed_tools = resolve_allowed_tools_for_agent(agent_profile)

        settings = load_runtime_settings(self.store)
        if agent_profile.get("reasoning_effort") in {"off", "low", "medium", "high", "max"}:
            settings = AgentRuntimeSettings.model_validate(
                {**settings.model_dump(), "reasoning_effort": agent_profile["reasoning_effort"]}
            )
        if settings_override:
            merged_rt = {**settings.model_dump(), **settings_override}
            settings = AgentRuntimeSettings.model_validate(merged_rt)

        stored_images = [
            {
                "name": str(im.get("name") or f"image_{i + 1}.png"),
                "mime_type": str(im.get("mime_type") or "image/png"),
                "data_url": str(im.get("data_url") or ""),
            }
            for i, im in enumerate(images or [])
            if im.get("data_url")
        ]
        user_msg_saved = self.store.append_chat_message(
            msg_id=new_id("msg"),
            thread_id=thread_id,
            role="user",
            content=user_message,
            metadata={"images": stored_images} if stored_images else {},
        )
        if thr["title"] in {"新 CTCO 协调对话", "新 CTF 协作对话"} and user_message.strip():
            self.store.update_chat_thread(thread_id, title=user_message.strip()[:30])

        yield {"event": "user_message", "data": user_msg_saved}

        brain_cfg = self._brain_for_agent(agent_profile)
        if not brain_cfg.is_configured():
            notice = (
                "⚠️ **尚未配置 LLM 大脑模型**\n\n"
                "请点击右上角 **「配置大脑模型」** 填入 DeepSeek / OpenAI / Claude / Gemini API Key，或选择本机 Ollama 后再发任务。"
            )
            asst_saved = self.store.append_chat_message(
                msg_id=new_id("msg"),
                thread_id=thread_id,
                role="assistant",
                content=notice,
                metadata={"provider": brain_cfg.provider, "model": brain_cfg.model, "steps": 0},
            )
            yield {"event": "assistant_message", "data": asst_saved}
            yield {"event": "done", "data": {"thread_id": thread_id}}
            return

        brain = LLMBrainClient(brain_cfg, transport=self.transport)
        all_tool_events: list[dict[str, Any]] = []
        all_thinking: list[str] = []
        all_step_notes: list[dict[str, Any]] = []
        usage_acc: dict[str, Any] = {
            "prompt_tokens": 0,
            "cached_prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "latest_context_tokens": 0,
            "context_window": get_context_window(brain_cfg.model, brain_cfg.is_local_endpoint()),
            "cache_hit_pct": 0.0,
            "estimated_cost_usd": 0.0,
        }
        total_steps = 0
        final_content = ""
        asst_msg_id = new_id("msg")
        persisted_final_assistant = False

        # One-time seamless backfill for legacy threads created before `thread_llm_items` existed
        if not self.store.list_llm_items(thread_id, after_last_compaction=False):
            prior_ui_rows = [
                r
                for r in self.store.list_chat_messages(thread_id)
                if r["id"] != user_msg_saved["id"]
            ]
            if prior_ui_rows:
                legacy_items = self._legacy_rows_to_llm_items(prior_ui_rows, settings)
                if legacy_items:
                    self.store.append_llm_items(
                        thread_id,
                        legacy_items,
                        chat_message_id=prior_ui_rows[-1]["id"],
                    )

        runtime_ctx = await asyncio.to_thread(
            self._build_runtime_context_block, active_challenge, settings, thread_id=thread_id
        )
        llm_user_content = f"{user_message}\n\n{runtime_ctx}" if runtime_ctx else user_message
        llm_user_item: dict[str, Any] = {"role": "user", "content": llm_user_content}
        if stored_images and settings.enable_image_upload and settings.image_send_to_brain:
            llm_user_item["images"] = stored_images
        self.store.append_llm_items(
            thread_id, [llm_user_item], chat_message_id=user_msg_saved["id"]
        )

        base_history = self._load_history_for_llm(
            thread_id, settings, current_turn_images=stored_images
        )

        cancel_token = _ACTIVE_CANCEL_EVENT.set(cancel_event)
        steer_token = _ACTIVE_STEER_EVENT.set(steer_event)
        thread_token = _ACTIVE_THREAD_ID.set(thread_id)
        broker_token = _ACTIVE_APPROVAL_BROKER.set(approval_broker)
        settings_token = _ACTIVE_SETTINGS.set(settings)
        usage_token = _ACTIVE_USAGE_ACC.set(usage_acc)
        effective_mode = canonical_agent_mode(settings.agent_mode)
        effective_allowed_tools = agent_allowed_tools
        if effective_mode == "plan":
            # Enforce read-only tool boundary in Plan & Review mode
            base_tools = (
                set(agent_allowed_tools)
                if agent_allowed_tools is not None
                else set(TOOL_LABELS.keys())
            )
            effective_allowed_tools = base_tools - APPROVAL_GATED_TOOLS - {"delegate_to_agent", "guide_solve_job"}
        try:
            if settings.agent_mode == "team":
                team_roles = ("recon_analyst", "exploit_dev", "verifier_writer")
                team_messages = list(base_history)
                for idx_r, role_key in enumerate(team_roles):
                    if cancel_event and cancel_event.is_set():
                        break
                    rdef = TEAM_ROLE_DEFS[role_key]
                    yield {"event": "team_role", "data": {"role": role_key, "title": rdef["title"]}}
                    yield {"event": "content_reset", "data": {}}
                    sys_prompt = self._build_system_prompt(
                        settings, role_extra=rdef["instruction"], agent_profile=agent_profile
                    )
                    role_tools = (
                        rdef["tools"] & agent_allowed_tools
                        if agent_allowed_tools is not None
                        else rdef["tools"]
                    )
                    team_messages[:] = _sanitize_llm_messages(team_messages)
                    role_text = ""
                    role_step_cap = (
                        settings.max_steps_team_recon
                        if role_key == "recon_analyst"
                        else settings.max_steps_team_exploit
                        if role_key == "exploit_dev"
                        else settings.max_steps_team_verifier
                    )
                    async for ev in self._run_react_subloop(
                        brain=brain,
                        brain_cfg=brain_cfg,
                        settings=settings,
                        thread_id=thread_id,
                        system_prompt=sys_prompt,
                        working_messages=team_messages,
                        allowed_tools=role_tools,
                        agent_role=role_key,
                        role_title_override=rdef["title"],
                        cancel_event=cancel_event,
                        steer_queue=steer_queue,
                        approval_broker=approval_broker,
                        all_tool_events=all_tool_events,
                        all_thinking=all_thinking,
                        all_step_notes=all_step_notes,
                        usage_acc=usage_acc,
                        max_steps=int(role_step_cap),
                        persist_to_ledger=True,
                        asst_msg_id=asst_msg_id,
                    ):
                        if ev["event"] == "_subloop_done":
                            role_text = str(ev["data"]["content"])
                            total_steps += int(ev["data"]["steps"])
                        else:
                            yield ev
                    final_content = role_text
                    if role_text:
                        asst_handoff = {
                            "role": "assistant",
                            "content": f"【{rdef['title']} 阶段汇报】\n\n{role_text}",
                        }
                        team_messages.append(asst_handoff)
                        self.store.append_llm_items(
                            thread_id, [asst_handoff], chat_message_id=asst_msg_id
                        )
                        if idx_r == len(team_roles) - 1 or (cancel_event and cancel_event.is_set()):
                            persisted_final_assistant = True
                    if idx_r + 1 < len(team_roles) and not (cancel_event and cancel_event.is_set()):
                        next_title = TEAM_ROLE_DEFS[team_roles[idx_r + 1]]["title"]
                        handoff_user = {
                            "role": "user",
                            "content": (
                                f"请由下一棒【{next_title}】接手继续执行。"
                                "上方已完整保留前序队友的全部真实工具调用参数、工具返回与阶段汇报，请直接在此基础上推进，无需重复已完成的只读探测。"
                            ),
                        }
                        team_messages.append(handoff_user)
                        self.store.append_llm_items(
                            thread_id, [handoff_user], chat_message_id=asst_msg_id
                        )
            elif settings.agent_mode == "parallel":
                # True concurrent 3-way read-only recon fan-out via asyncio.create_task + shared event queue
                fan_q: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
                sub_reports: dict[str, str] = {}
                sub_steps: dict[str, int] = {}

                async def _run_one_parallel(sdef: dict[str, Any]) -> None:
                    role_key = str(sdef["role"])
                    await fan_q.put(("ev", {"event": "team_role", "data": {"role": role_key, "title": sdef["title"]}}))
                    sp = self._build_system_prompt(
                        settings, role_extra=sdef["instruction"], agent_profile=agent_profile
                    )
                    sub_tools = (
                        sdef["tools"] & agent_allowed_tools
                        if agent_allowed_tools is not None
                        else sdef["tools"]
                    )
                    local_text = ""
                    local_steps = 0
                    try:
                        async for ev in self._run_react_subloop(
                            brain=brain,
                            brain_cfg=brain_cfg,
                            settings=settings,
                            thread_id=thread_id,
                            system_prompt=sp,
                            working_messages=list(base_history),
                            allowed_tools=sub_tools,
                            agent_role=role_key,
                            role_title_override=sdef["title"],
                            cancel_event=cancel_event,
                            steer_queue=None,
                            approval_broker=approval_broker,
                            all_tool_events=all_tool_events,
                            all_thinking=all_thinking,
                            all_step_notes=all_step_notes,
                            usage_acc=usage_acc,
                            max_steps=int(settings.max_steps_parallel),
                            persist_to_ledger=False,
                            asst_msg_id=asst_msg_id,
                        ):
                            if ev["event"] == "_subloop_done":
                                local_text = str(ev["data"]["content"])
                                local_steps = int(ev["data"]["steps"])
                            elif ev["event"] not in {"content_delta", "content_reset"}:
                                await fan_q.put(("ev", ev))
                    except Exception as exc:
                        local_text = f"子代理异常: {exc}"
                    sub_reports[role_key] = f"### {sdef['title']}\n\n{local_text}"
                    sub_steps[role_key] = local_steps
                    await fan_q.put(("sub_done", {"role": role_key}))

                tasks = [asyncio.create_task(_run_one_parallel(sdef)) for sdef in PARALLEL_SUBAGENT_DEFS]
                finished_count = 0
                while finished_count < len(tasks):
                    item = await fan_q.get()
                    if item is None:
                        break
                    kind_tag, payload_ev = item
                    if kind_tag == "sub_done":
                        finished_count += 1
                    else:
                        yield payload_ev
                await asyncio.gather(*tasks, return_exceptions=True)
                total_steps += sum(sub_steps.values())
                ordered_reports = [
                    sub_reports[sdef["role"]]
                    for sdef in PARALLEL_SUBAGENT_DEFS
                    if sdef["role"] in sub_reports
                ]
                if cancel_event and cancel_event.is_set():
                    final_content = (
                        f"> ⏹️ 已在并发巡检中途手动停止（已保留以上 {len(all_tool_events)} 次已完成操作与证据）。"
                        f"{_build_stop_checkpoint_summary(all_tool_events)}"
                    ).strip()
                else:
                    yield {"event": "content_reset", "data": {}}
                    synth_prompt = self._build_system_prompt(
                        settings,
                        role_extra=(
                            "你是并发汇总官：请综合 3 路只读并发巡检子代理的真实核查简报，给出统一清晰、可立即落地的行动结论。"
                            "注意：并发巡检子代理仅被分配只读权限，切勿将此误判为主协调器缺少 http/shell 工具。"
                        ),
                        agent_profile=agent_profile,
                    )
                    synth_user_msg = {
                        "role": "user",
                        "content": "【3 路并发巡检子代理核查结果】\n\n" + "\n\n---\n\n".join(ordered_reports),
                    }
                    self.store.append_llm_items(
                        thread_id, [synth_user_msg], chat_message_id=asst_msg_id
                    )
                    synth_msgs = _sanitize_llm_messages([*base_history, synth_user_msg])
                    async for ev in self._run_react_subloop(
                        brain=brain,
                        brain_cfg=brain_cfg,
                        settings=settings,
                        thread_id=thread_id,
                        system_prompt=synth_prompt,
                        working_messages=synth_msgs,
                        allowed_tools=set(),
                        agent_role="verifier_writer",
                        role_title_override="⚡ 并发总控汇总",
                        cancel_event=cancel_event,
                        steer_queue=steer_queue,
                        approval_broker=approval_broker,
                        all_tool_events=all_tool_events,
                        all_thinking=all_thinking,
                        all_step_notes=all_step_notes,
                        usage_acc=usage_acc,
                        max_steps=4,
                        persist_to_ledger=True,
                        asst_msg_id=asst_msg_id,
                    ):
                        if ev["event"] == "_subloop_done":
                            final_content = str(ev["data"]["content"])
                            total_steps += int(ev["data"]["steps"])
                        else:
                            yield ev
            else:
                sys_prompt = self._build_system_prompt(
                    settings, agent_profile=agent_profile
                )
                used_native_claude = False
                if (
                    agent_profile.get("engine") == "claude"
                    and not agent_profile.get("base_url_override")
                    and not agent_profile.get("protocol_override")
                    and self.transport is None
                ):
                    yield {
                        "event": "status",
                        "data": {"step": 1, "model": "claude-sdk", "message": "正在尝试使用本机 Claude Code SDK 引擎执行..."},
                    }
                    chunk_q: asyncio.Queue[str | None] = asyncio.Queue()

                    async def _push_sdk_chunk(txt: str) -> None:
                        await chunk_q.put(txt)

                    async def _run_sdk() -> tuple[bool, str, str]:
                        try:
                            return await self._try_claude_sdk_turn(
                                system_prompt=sys_prompt,
                                history=base_history,
                                user_prompt=user_message,
                                model_override=str(agent_profile.get("model_override") or ""),
                                cancel_event=cancel_event,
                                on_chunk=_push_sdk_chunk,
                            )
                        finally:
                            await chunk_q.put(None)

                    sdk_task = asyncio.create_task(_run_sdk())
                    sdk_cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event else None
                    while True:
                        if cancel_event and cancel_event.is_set():
                            sdk_task.cancel()
                            break
                        gt = asyncio.create_task(chunk_q.get())
                        wset: set[asyncio.Task[Any]] = {gt}
                        if sdk_cancel_task:
                            wset.add(sdk_cancel_task)
                        done_s, _ = await asyncio.wait(wset, return_when=asyncio.FIRST_COMPLETED)
                        if sdk_cancel_task and sdk_cancel_task in done_s:
                            gt.cancel()
                            sdk_task.cancel()
                            break
                        piece = gt.result()
                        if piece is None:
                            break
                        yield {"event": "content_delta", "data": {"step": 1, "delta": piece}}
                    if sdk_cancel_task and not sdk_cancel_task.done():
                        sdk_cancel_task.cancel()
                    if cancel_event and cancel_event.is_set():
                        with contextlib.suppress(BaseException):
                            await asyncio.wait_for(sdk_task, timeout=1.0)
                        used_native_claude = True
                        final_content = "> ⏹️ 已在 Claude SDK 执行中途手动停止。"
                        total_steps = 1
                    else:
                        ok_sdk, sdk_text, sdk_err = await sdk_task
                        if ok_sdk:
                            used_native_claude = True
                            final_content = sdk_text
                            total_steps = 1
                        else:
                            yield {"event": "content_reset", "data": {}}
                            yield {
                                "event": "status",
                                "data": {
                                    "step": 1,
                                    "model": brain_cfg.model,
                                    "message": f"本机 Claude SDK 未就绪 ({sdk_err[:60]})，自动回退至大脑 {brain_cfg.model} + 全套 CTCO 工具执行...",
                                },
                            }
                if not used_native_claude:
                    async for ev in self._run_react_subloop(
                        brain=brain,
                        brain_cfg=brain_cfg,
                        settings=settings,
                        thread_id=thread_id,
                        system_prompt=sys_prompt,
                        working_messages=list(base_history),
                        allowed_tools=effective_allowed_tools,
                        agent_role=None,
                        role_title_override=None,
                        cancel_event=cancel_event,
                        steer_queue=steer_queue,
                        approval_broker=approval_broker,
                        all_tool_events=all_tool_events,
                        all_thinking=all_thinking,
                        all_step_notes=all_step_notes,
                        usage_acc=usage_acc,
                        max_steps=int(settings.max_steps_standard),
                        persist_to_ledger=True,
                        asst_msg_id=asst_msg_id,
                    ):
                        if ev["event"] == "_subloop_done":
                            final_content = str(ev["data"]["content"])
                            total_steps += int(ev["data"]["steps"])
                        else:
                            yield ev
        finally:
            _ACTIVE_USAGE_ACC.reset(usage_token)
            _ACTIVE_SETTINGS.reset(settings_token)
            _ACTIVE_APPROVAL_BROKER.reset(broker_token)
            _ACTIVE_THREAD_ID.reset(thread_token)
            _ACTIVE_STEER_EVENT.reset(steer_token)
            _ACTIVE_CANCEL_EVENT.reset(cancel_token)

        # Guard against thread deletion while the background turn was unwinding (avoid FK IntegrityError)
        if self.store.get_chat_thread(thread_id) is None:
            yield {"event": "done", "data": {"thread_id": thread_id, "deleted": True}}
            return

        if final_content and not persisted_final_assistant:
            self.store.append_llm_items(
                thread_id,
                [{"role": "assistant", "content": final_content}],
                chat_message_id=asst_msg_id,
            )

        asst_saved = self.store.append_chat_message(
            msg_id=asst_msg_id,
            thread_id=thread_id,
            role="assistant",
            content=final_content,
            thinking="\n\n---\n\n".join(all_thinking),
            tool_events=all_tool_events,
            metadata={
                "agent_id": agent_profile["id"],
                "agent_name": agent_profile["name"],
                "provider": brain_cfg.provider,
                "model": brain_cfg.model,
                "reasoning_effort": settings.reasoning_effort,
                "agent_mode": settings.agent_mode,
                "steps": total_steps,
                "usage": usage_acc,
                "step_notes": all_step_notes,
            },
        )
        yield {"event": "assistant_message", "data": asst_saved}
        yield {"event": "done", "data": {"thread_id": thread_id}}
