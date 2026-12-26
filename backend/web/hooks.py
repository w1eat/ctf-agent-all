"""Deterministic lifecycle hooks (PreToolUse / PostToolUse / PreStop) and Auto-RAG for CTCO."""

from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any

from backend.skills_catalog import extract_stuck_keywords
from backend.web.job_manager import SolveJobManager
from backend.web.store import WebUIStore
from backend.web.tools import build_knowledge_service

_ENV_DUMP_RE = re.compile(
    r"(?i)(?:^|[;&|]\s*)(?:"
    r"(?:cat|type|get-content|gc|more|less|head|tail)\s+[^\s;|&]*\.env(?:\b|\.)"
    r"|(?:get-childitem|gci|dir|ls)\s+env:"
    r"|(?:printenv|env)\s*(?:$|[;&|])"
    r")"
)
_SECRET_ECHO_RE = re.compile(
    r"(?i)(?:echo|write-output|write-host|print)\s+[^\n]*(?:DEEPSEEK_API_KEY|OPENAI_API_KEY|ANTHROPIC_API_KEY|GEMINI_API_KEY|CTFD_TOKEN)"
)
_WIN_BROKEN_CMD_RE = re.compile(
    r"(?i)^(?:ls\s+-[la]+|head\s+-n\s*\d+|tail\s+-n\s*\d+)\b"
)
_SHELL_SLEEP_RE = re.compile(
    r"(?i)^\s*(?:start-sleep\b|sleep\s+\d+|timeout\s+/t\s+\d+|python(?:\d)?\s+-c\s+['\"][^'\"]*time\.sleep\()"
)
_FLAG_CANDIDATE_RE = re.compile(
    r"\b(?:flag|ctf|dasctf|tsec|hwb|qwb|sctf|htb|picoctf|ciscn|wmctf|0ctf|iscc|xctf|nctf|rctf|actf|d3ctf|corctf|sekaictf|uiuctf|hitcon)\{[A-Za-z0-9_\-!@#$%^&*+=:/.,?~]{4,160}\}",
    re.IGNORECASE,
)
_PLACEHOLDER_FLAGS = frozenset({
    "flag{...}",
    "flag{flag}",
    "flag{test}",
    "flag{example}",
    "flag{placeholder}",
    "flag{xxxx}",
    "ctf{flag}",
    "ctf{test}",
    "ctf{example}",
    "ctf{placeholder}",
    "dasctf{...}",
})


class CoordinatorHooks:
    """Deterministic guardrails that enforce safety, platform syntax, flag capture, and Auto-RAG."""

    def __init__(
        self,
        *,
        store: WebUIStore,
        job_manager: SolveJobManager,
        thread_id: str,
        enable_auto_rag: bool = True,
    ) -> None:
        self.store = store
        self.job_manager = job_manager
        self.thread_id = thread_id
        self.enable_auto_rag = enable_auto_rag
        self.detected_flags: list[str] = []
        self.rejected_flags: set[str] = set()
        self._auto_rag_queries_done: set[str] = set()
        self._steps_since_job_check: int = 0
        self._surfaced_finished_runs: set[str] = set()

    def record_rejected_flag(self, flag: str) -> None:
        cleaned = flag.strip()
        if cleaned:
            self.rejected_flags.add(cleaned)

    async def pre_tool_use(
        self,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> tuple[bool, str | None, dict[str, Any] | None]:
        """Validate tool calls deterministically before execution."""
        if tool_name == "run_shell":
            cmd = str(arguments.get("command") or "").strip()
            if _ENV_DUMP_RE.search(cmd) or _SECRET_ECHO_RE.search(cmd):
                return (
                    False,
                    "安全护栏拦截：禁止在终端直接打印 `.env` 或原始 API Key / 全部环境变量。"
                    "如需在脚本中使用已注入的环境变量，请直接通过 `$env:KEY` 或 `os.environ['KEY']` 传入请求，不要打印明文。",
                    None,
                )
            if _SHELL_SLEEP_RE.search(cmd):
                return (
                    False,
                    "禁止在 `run_shell` 中执行阻塞式 `Start-Sleep` / `sleep` 盲等！"
                    "请改用事件驱动工具 `wait_for_solve_jobs(timeout_sec=60)`：只要任意子代理出 Flag/结束或用户追加指令，它会 0ms 立即唤醒并返回最新状态。",
                    None,
                )
            if os.name == "nt" and _WIN_BROKEN_CMD_RE.search(cmd):
                return (
                    False,
                    "宿主机为 Windows PowerShell，直接执行 Linux 的 `ls -la` / `head -n` / `tail -n` 会报错。"
                    "请改用 `list_workspace_files` / `read_workspace_file` 或 PowerShell 语法（如 `Get-ChildItem` / `Select-Object -First 20`）。",
                    None,
                )

        if tool_name == "http_request" and self.rejected_flags:
            blob = json.dumps(arguments, ensure_ascii=False)
            for rej in self.rejected_flags:
                if rej and rej in blob:
                    return (
                        False,
                        f"重复提交护栏拦截：候选值 `{rej}` 在本会话已确认被拒绝，请先复核推导逻辑再提交新的候选值。",
                        None,
                    )
        return True, None, None

    async def post_tool_use(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        raw_result: Any,
        formatted_output: str,
        is_loop: bool,
    ) -> tuple[str, list[str]]:
        """Scan outputs for candidate flags, record rejections, and run Auto-RAG when stuck."""
        out = formatted_output
        new_flags: list[str] = []

        # 1. Track rejected submissions from HTTP submit endpoints
        if tool_name == "http_request":
            url_l = str(arguments.get("url") or "").lower()
            out_l = out.lower()
            if "submit" in url_l and any(
                k in out_l for k in ('"correct": false', '"correct":false', "incorrect", "wrong flag")
            ):
                for m in _FLAG_CANDIDATE_RE.finditer(json.dumps(arguments, ensure_ascii=False)):
                    self.record_rejected_flag(m.group(0))

        # 2. Automatic candidate flag extraction
        if tool_name not in {"list_challenges", "search_knowledge", "read_knowledge_doc"}:
            for match in _FLAG_CANDIDATE_RE.finditer(out):
                cand = match.group(0).strip()
                if cand.lower() in _PLACEHOLDER_FLAGS:
                    continue
                if cand not in self.detected_flags:
                    self.detected_flags.append(cand)
                    new_flags.append(cand)
            if new_flags:
                out += (
                    f"\n\n[Hook · 自动捕获候选 Flag] 本次输出中检测到未核验候选：`{', '.join(new_flags[:3])}`。"
                    "请先验证来源真实性，并通过 `update_task_board` 更新作战看板。"
                )

        # 3. Auto-RAG on Stuck: when LoopDetector fires, automatically query offline knowledge
        if is_loop and self.enable_auto_rag:
            kw = extract_stuck_keywords(out)
            if kw and kw not in self._auto_rag_queries_done:
                self._auto_rag_queries_done.add(kw)
                try:
                    svc = build_knowledge_service()
                    res = await asyncio.to_thread(svc.search, kw, limit=2)
                    hits = (
                        list(res)
                        if isinstance(res, list)
                        else ((res.get("results") or res.get("hits") or []) if isinstance(res, dict) else [])
                    )
                    if hits:
                        lines = [
                            f"- `{h.get('document_id') or h.get('id')}` {h.get('title', '')}: {str(h.get('snippet') or '')[:160]}"
                            for h in hits[:2]
                            if isinstance(h, dict)
                        ]
                        if lines:
                            out += (
                                f"\n\n[Auto-RAG 卡点自动检索 `{kw}`]\n"
                                + "\n".join(lines)
                                + "\n可调用 `read_knowledge_doc` 查阅详情以换取新思路。"
                            )
                except Exception:
                    pass

        # 4. Anti-Duplication & Active-Solver Pulse: immediately surface finished/flagged subagents
        if tool_name in {
            "list_solve_jobs",
            "get_solve_job_logs",
            "start_solve_job",
            "stop_solve_job",
            "wait_for_solve_jobs",
            "guide_solve_job",
        }:
            self._steps_since_job_check = 0
        elif tool_name in {"run_shell", "write_workspace_file", "patch_workspace_file", "http_request"}:
            self._steps_since_job_check += 1
            linked_ids = self.store.list_thread_linked_run_ids(self.thread_id)
            if linked_ids:
                board_by_run = {
                    str(b.get("solver_run_id") or ""): b
                    for b in self.store.list_board_items(self.thread_id)
                    if b.get("solver_run_id")
                }
                ready_alerts: list[str] = []
                active_names: list[str] = []
                for rid in linked_ids:
                    job = self.job_manager.get_job(rid)
                    if not job:
                        continue
                    b_row = board_by_run.get(rid)
                    already_done_on_board = bool(
                        b_row and (b_row.get("submitted") or b_row.get("status") == "solved")
                    )
                    ch = str(job.get("challenge") or rid)
                    flags = list(job.get("flags_detected") or [])
                    if job.get("running"):
                        active_names.append(f"{ch}({rid[:8]})")
                        if flags and not already_done_on_board and f"flag:{rid}" not in self._surfaced_finished_runs:
                            self._surfaced_finished_runs.add(f"flag:{rid}")
                            ready_alerts.append(
                                f"🏁 `{ch}` (`run_id={rid}`) 已检测到 Flag: {' | '.join(flags[-2:])}"
                            )
                    elif not already_done_on_board and rid not in self._surfaced_finished_runs:
                        self._surfaced_finished_runs.add(rid)
                        if flags:
                            ready_alerts.append(
                                f"✅ `{ch}` (`run_id={rid}`) 已完成并拿到 Flag: {' | '.join(flags[-2:])} — 请立即核实提交并释放该题容器！"
                            )
                        else:
                            st = str(job.get("status") or "finished")
                            ready_alerts.append(
                                f"ℹ️ `{ch}` (`run_id={rid}`) 已结束（status={st}，未出 Flag）— 请查看日志决定重试或换题。"
                            )
                if ready_alerts:
                    self._steps_since_job_check = 0
                    out += "\n\n[Hook · 子代理实时回报]\n" + "\n".join(ready_alerts)
                elif active_names and self._steps_since_job_check >= 5:
                    self._steps_since_job_check = 0
                    out += (
                        f"\n\n[Hook · 调度防重复提醒] 后台求解器正在攻关：`{', '.join(active_names[:4])}`。"
                        "请勿在主对话手动重复探测已派发给求解器的题目；可先处理其他题目或巡检日志。"
                    )

        return out, new_flags

    async def pre_stop_check(self) -> str | None:
        """Return a concise non-blocking reminder if board items or finished jobs still need attention."""
        board = self.store.list_board_items(self.thread_id)
        active_board = [b["challenge_name"] for b in board if b["status"] in {"solving", "candidate"}]
        unreported_flags: list[str] = []
        for j in self.job_manager.list_jobs(limit=15, thread_id=self.thread_id):
            if j.get("flags_detected") and not any(
                b["solver_run_id"] == j["run_id"] and (b["submitted"] or b["status"] == "solved")
                for b in board
            ):
                unreported_flags.append(f"{j.get('challenge') or j['run_id']} ({j['run_id']})")
        notes: list[str] = []
        if unreported_flags:
            notes.append(f"检测到以下求解任务已有候选 Flag 线索待核实/提交：`{', '.join(unreported_flags[:4])}`")
        if active_board:
            notes.append(f"作战看板中仍有推进中题目：`{', '.join(active_board[:6])}`")
        if not notes:
            return None
        return "> 🧭 **Runtime 自检**：" + "；".join(notes) + "。"
