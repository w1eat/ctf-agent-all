"""Starlette ASGI control plane for the CTF-Agent Web UI and conversational operator agent."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from backend.config import Settings
from backend.external_knowledge import ExternalKnowledge
from backend.local_knowledge import KNOWLEDGE_INBOX_DIR, LocalKnowledge, approve_draft
from backend.models import DEFAULT_MODELS
from backend.web.agent_registry import (
    AGENT_TEMPLATES,
    ALL_TOOL_GROUPS,
    ensure_builtin_agents,
    mask_agent_view,
    validate_and_save_agent,
)
from backend.web.chat_agent import CtfOperatorChatAgent
from backend.web.chat_run_manager import ChatRunManager
from backend.web.env_config import load_solver_env_config, save_solver_env_config
from backend.web.job_manager import SolveJobManager
from backend.web.llm_brain import (
    BRAIN_PRESETS,
    BrainConfig,
    LLMBrainClient,
    detect_local_ollama_models,
    load_brain_config,
    save_brain_config,
)
from backend.web.runtime_settings import (
    COLLABORATION_MODES,
    EFFORT_PRESETS,
    EXPERT_DOMAIN_PROMPTS,
    load_runtime_settings,
    reset_runtime_settings,
    save_runtime_settings,
)
from backend.web.store import DEFAULT_WEB_DB_PATH, WebUIStore, new_id
from backend.web.tools import (
    build_knowledge_service,
    create_challenge_package,
    decode_base64_attachment,
    delete_challenge_package,
    delete_solver_mcp_server,
    inspect_challenge_detail,
    inspect_recent_traces,
    inspect_sandbox_status,
    inspect_solver_mcp_config,
    list_curated_local_docs,
    list_inbox_drafts,
    read_safe_challenge_file,
    save_challenge_attachment,
    scan_challenges,
    upsert_solver_mcp_server,
)
from backend.writeup_cli import audit_writeups, run_backfill

_LOOPBACK_HOSTNAMES = {"127.0.0.1", "localhost", "::1", "[::1]", "testserver"}
_LOCAL_DEV_ORIGINS = {
    "http://127.0.0.1:5173",
    "http://localhost:5173",
    "http://127.0.0.1:4173",
    "http://localhost:4173",
    "http://127.0.0.1:8787",
    "http://localhost:8787",
}
_WRITE_HTTP_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _is_trusted_origin(origin: str, host_header: str) -> bool:
    orig = origin.strip()
    if not orig or orig.lower() == "null":
        return False
    parsed = urlparse(orig)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    origin_netloc = parsed.netloc.lower()
    host_norm = host_header.strip().lower()
    if host_norm and origin_netloc == host_norm:
        return True
    if host_norm and ":" not in host_norm:
        default_port = "443" if parsed.scheme == "https" else "80"
        if origin_netloc == f"{host_norm}:{default_port}":
            return True
    host_only = host_norm.split(":", 1)[0].strip("[]") if host_norm else ""
    return (not host_only or host_only in _LOOPBACK_HOSTNAMES) and orig.rstrip("/").lower() in _LOCAL_DEV_ORIGINS


class _CtcoSecurityMiddleware:
    """Pure-ASGI Origin CSRF protection & optional CTCO_UI_TOKEN authentication without buffering SSE."""

    def __init__(self, app: Any, *, expected_token: str = "") -> None:
        self.app = app
        self.expected_token = expected_token.strip()

    @staticmethod
    async def _send_json(send: Any, status_code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status_code,
                "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    def _extract_token(self, headers: dict[bytes, str], query_string: str) -> str:
        tok = headers.get(b"x-ctco-token", "").strip()
        if tok:
            return tok
        auth = headers.get(b"authorization", "").strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        if query_string:
            qs = parse_qs(query_string, keep_blank_values=False)
            q_tok = (qs.get("token") or qs.get("ui_token") or [""])[0].strip()
            if q_tok:
                return q_tok
        return ""

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        method = str(scope.get("method") or "GET").upper()
        if not path.startswith("/api/") or method == "OPTIONS":
            await self.app(scope, receive, send)
            return

        hdrs: dict[bytes, str] = {
            bytes(k).lower(): bytes(v).decode("latin-1", errors="replace")
            for k, v in (scope.get("headers") or [])
        }
        qs_raw = bytes(scope.get("query_string") or b"").decode("latin-1", errors="replace")
        provided_token = self._extract_token(hdrs, qs_raw)
        has_valid_token = bool(
            self.expected_token
            and provided_token
            and secrets.compare_digest(provided_token, self.expected_token)
        )

        # 1. Optional CTCO_UI_TOKEN authentication across all /api/* endpoints
        if self.expected_token and not has_valid_token:
            await self._send_json(
                send,
                401,
                {
                    "ok": False,
                    "auth_required": True,
                    "error": "访问受限：需要有效的 CTCO_UI_TOKEN 口令",
                },
            )
            return

        # 2. Cross-Origin / Cross-Site CSRF guard on state-changing API requests
        if method in _WRITE_HTTP_METHODS and not has_valid_token:
            sec_fetch_site = hdrs.get(b"sec-fetch-site", "").strip().lower()
            if sec_fetch_site == "cross-site":
                await self._send_json(
                    send,
                    403,
                    {"ok": False, "error": "已拦截跨站写请求 (Sec-Fetch-Site: cross-site)"},
                )
                return
            origin = hdrs.get(b"origin", "").strip()
            if origin and not _is_trusted_origin(origin, hdrs.get(b"host", "")):
                await self._send_json(
                    send,
                    403,
                    {"ok": False, "error": f"已拦截非同源写请求 (Origin: {origin})"},
                )
                return

        await self.app(scope, receive, send)


async def _json_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def create_app(
    *,
    store: WebUIStore | None = None,
    repo_root: Path | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    allow_local_exec: bool | None = None,
    ui_token: str | None = None,
) -> Starlette:
    root = (repo_root or Path.cwd()).resolve()
    ledger = store or WebUIStore(root / DEFAULT_WEB_DB_PATH)
    job_mgr = SolveJobManager(store=ledger, repo_root=root)
    resolved_ui_token = (
        ui_token if ui_token is not None else os.environ.get("CTCO_UI_TOKEN", "")
    ).strip()
    if allow_local_exec is None:
        allow_local_exec = os.environ.get("CTCO_DISABLE_LOCAL_EXEC", "").strip().lower() not in {"1", "true", "yes"}
    chat_agent = CtfOperatorChatAgent(
        store=ledger,
        job_manager=job_mgr,
        repo_root=root,
        transport=transport,
        allow_local_exec=allow_local_exec,
    )
    chat_run_mgr = ChatRunManager()

    def _on_solve_job_event(kind: str, payload: dict[str, Any]) -> None:
        """Auto-push solver flag/finish alerts to the active coordinator run & refresh UI board."""
        rid = str(payload.get("run_id") or "")
        ch = str(payload.get("challenge") or rid)
        status = str(payload.get("status") or "")
        flags = [str(f) for f in (payload.get("flags_detected") or []) if str(f).strip()]
        fatal = str(payload.get("fatal_error") or "")

        target_threads: set[str] = set()
        direct_tid = str(payload.get("thread_id") or "").strip()
        if direct_tid:
            target_threads.add(direct_tid)
        for t in payload.get("affected_threads") or []:
            if t:
                target_threads.add(str(t))
        # Fallback: match any currently running thread whose board references this run_id
        for running_tid in chat_run_mgr.running_thread_ids():
            if running_tid in target_threads:
                continue
            if any(b.get("solver_run_id") == rid for b in ledger.list_board_items(running_tid)):
                target_threads.add(running_tid)

        for tid in target_threads:
            run = chat_run_mgr.get_active_run(tid)
            if not run:
                continue
            board_items = ledger.list_board_items(tid)
            run.publish("board_updated", {"thread_id": tid, "items": board_items})
            if kind == "flag_detected":
                latest_flag = str(payload.get("latest_flag") or (flags[-1] if flags else ""))
                msg = (
                    f"求解器子代理 `{rid}`（题目 `{ch}`）已拿到 Flag：`{latest_flag}`。"
                    f"请立即调用 `get_solve_job_logs(run_id=\"{rid}\")` 核实详情并提交 Flag、释放该题靶机，不要再手动重复探测该题！"
                )
            elif kind == "solver_alert":
                raw_alert = payload.get("alert")
                alert: dict[str, Any] = raw_alert if isinstance(raw_alert, dict) else {}
                reason = str(alert.get("reason") or "求解器出现卡顿/异常")
                step_n = alert.get("step", "?")
                elapsed_s = alert.get("elapsed_sec", "?")
                suggest_esc = bool(alert.get("suggest_escalate"))
                action_hint = (
                    f"该题已长时未解或陷入瓶颈！请立即执行【规划审阅 + 难题多路攻坚】升级流程："
                    f"(1) 调用 `get_solve_job_logs(run_id=\"{rid}\")` + `search_knowledge` 复盘已有线索与排除项，输出简短的【复盘与攻击面规划】；"
                    f"(2) 若只需方向纠偏，直接 `guide_solve_job(run_id=\"{rid}\", guidance=...)`；"
                    f"(3) 若单路确已卡死，停止当前低效单路并调用 `start_solve_job(mode=\"single\", challenge=\"{ch}\", models=[...2~3个不同模型或思路...])` 启动多路 Swarm Race 并发攻坚！"
                    if suggest_esc
                    else f"请调用 `get_solve_job_logs(run_id=\"{rid}\")` 诊断问题：若是方向跑偏或格式报错，请直接调用 `guide_solve_job(run_id=\"{rid}\", guidance=...)` 实时纠偏（无需杀进程）；若是靶机 502/超时，请核查或重启靶机后通知它。"
                )
                msg = (
                    f"⚠️ 求解器子代理 `{rid}`（题目 `{ch}`，第 {step_n} 步 / {elapsed_s}s）发出异常/卡点预警：{reason}\n"
                    f"{action_hint}"
                )
            else:
                # Suppress redundant "please submit" push if we already pushed this run's flag or board is already solved/submitted
                board_done = any(
                    b.get("solver_run_id") == rid and (b.get("status") == "solved" or b.get("submitted"))
                    for b in board_items
                )
                if status == "completed" and (payload.get("already_notified_flags") or board_done):
                    continue
                detail = (
                    f"检测到 Flag: `{flags[-1]}`，请立即核实提交并关闭释放该题靶机、开下一道新题！"
                    if flags
                    else (
                        f"异常结束（{fatal[:160]}），请检查日志并决定重试或切换策略。"
                        if fatal
                        else "已结束（未检测到 Flag），请查看日志决定补充线索重派或跳过换题。"
                    )
                )
                msg = f"求解器子代理 `{rid}`（题目 `{ch}`）已结束，状态=`{status}`。{detail}"
            run.enqueue_steer(
                {
                    "id": new_id("sys"),
                    "is_system_event": True,
                    "event_kind": kind,
                    "run_id": rid,
                    "content": msg,
                }
            )

    job_mgr.set_job_event_callback(_on_solve_job_event)

    def _challenges_root() -> Path:
        rt = load_runtime_settings(ledger)
        p = Path(rt.challenges_dir or "challenges")
        return p.resolve() if p.is_absolute() else (root / p).resolve()

    # --- Health & Overview ---
    async def health(_req: Request) -> JSONResponse:
        ch_root = _challenges_root()
        challenges = await asyncio.to_thread(scan_challenges, ch_root)
        jobs = job_mgr.list_jobs(limit=20)
        rt = load_runtime_settings(ledger)
        mcp_info = await asyncio.to_thread(
            inspect_solver_mcp_config, root, rt.default_solver_mcp_config
        )
        return JSONResponse(
            {
                "ok": True,
                "service": "ctf-agent-ui",
                "version": "4.1.0",
                "auth_enabled": bool(resolved_ui_token),
                "environment": {
                    "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
                    "docker_available": bool(shutil.which("docker")),
                    "challenges_total": len(challenges),
                    "challenges_solved": sum(1 for c in challenges if c.get("state") == "solved"),
                    "writeups_count": sum(1 for c in challenges if c.get("has_writeup")),
                    "active_jobs": sum(1 for j in jobs if j.get("running")),
                    "solver_mcp_servers": list((mcp_info.get("servers") or {}).keys()),
                    "inbox_drafts": len(await asyncio.to_thread(list_inbox_drafts)),
                },
            }
        )

    # --- LLM Brain ---
    async def get_brain(_req: Request) -> JSONResponse:
        return JSONResponse(
            {
                "config": load_brain_config(ledger).masked_view(),
                "presets": BRAIN_PRESETS,
            }
        )

    async def update_brain(req: Request) -> JSONResponse:
        body = await _json_body(req)
        try:
            cfg = save_brain_config(ledger, body)
            return JSONResponse({"ok": True, "config": cfg.masked_view()})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def test_brain(req: Request) -> JSONResponse:
        body = await _json_body(req)
        try:
            current = load_brain_config(ledger)
            merged = current.model_dump()
            new_provider = str(body.get("provider") or merged.get("provider") or "")
            new_base = str(body.get("base_url") or merged.get("base_url") or "")
            provider_changed = (
                new_provider != current.provider
                or new_base.rstrip("/") != current.base_url.rstrip("/")
            )
            explicit_key = body.get("api_key")
            has_explicit_key = (
                explicit_key is not None
                and str(explicit_key).strip() != ""
                and "••••" not in str(explicit_key)
            )
            if provider_changed and not has_explicit_key:
                merged["api_key"] = ""
            for k, v in body.items():
                if k == "api_key":
                    if has_explicit_key:
                        merged["api_key"] = str(v).strip()
                elif k == "clear_api_key" and v:
                    merged["api_key"] = ""
                elif k in merged and v is not None:
                    merged[k] = v
            cfg = BrainConfig.model_validate(merged)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        res = await LLMBrainClient(cfg, transport=transport).test_connection()
        return JSONResponse(res)

    async def list_ollama_models(req: Request) -> JSONResponse:
        base_url = req.query_params.get("base_url", "http://127.0.0.1:11434")
        return JSONResponse(await detect_local_ollama_models(base_url=base_url))

    # --- Runtime Settings & Long-Term Memories ---
    async def get_settings(_req: Request) -> JSONResponse:
        return JSONResponse(
            {
                "settings": load_runtime_settings(ledger).model_dump(),
                "effort_presets": EFFORT_PRESETS,
                "expert_domains": EXPERT_DOMAIN_PROMPTS,
                "collaboration_modes": COLLABORATION_MODES,
                "available_solver_models": DEFAULT_MODELS,
            }
        )

    async def update_settings(req: Request) -> JSONResponse:
        body = await _json_body(req)
        try:
            cfg = save_runtime_settings(ledger, body)
            return JSONResponse({"ok": True, "settings": cfg.model_dump()})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def reset_settings_ep(_req: Request) -> JSONResponse:
        cfg = reset_runtime_settings(ledger)
        return JSONResponse({"ok": True, "settings": cfg.model_dump()})

    # --- UI-Managed Solver Credentials, Budgets & Infrastructure (replaces .env) ---
    async def get_env_config_ep(_req: Request) -> JSONResponse:
        return JSONResponse({"config": load_solver_env_config(ledger).masked_view()})

    async def update_env_config_ep(req: Request) -> JSONResponse:
        body = await _json_body(req)
        try:
            cfg = save_solver_env_config(ledger, body)
            return JSONResponse({"ok": True, "config": cfg.masked_view()})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def list_memories(_req: Request) -> JSONResponse:
        return JSONResponse(ledger.list_memories(limit=100))

    async def add_memory(req: Request) -> JSONResponse:
        body = await _json_body(req)
        content = str(body.get("content") or "").strip()
        if not content:
            return JSONResponse({"error": "content is required"}, status_code=400)
        saved = ledger.save_memory(
            memory_id=new_id("mem"),
            content=content,
            category=str(body.get("category") or "strategy"),
            source=str(body.get("source") or "user_direct"),
        )
        return JSONResponse({"saved": True, "memory": saved})

    async def delete_memory(req: Request) -> JSONResponse:
        mid = req.path_params["memory_id"]
        if not ledger.delete_memory(mid):
            return JSONResponse({"error": "Memory not found"}, status_code=404)
        return JSONResponse({"ok": True, "deleted": mid})

    async def clear_memories(_req: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "cleared": ledger.clear_memories()})

    # --- Chat Threads & Detached Re-attachable SSE ---
    async def list_chat_threads(_req: Request) -> JSONResponse:
        running_ids = chat_run_mgr.running_thread_ids()
        rows = ledger.list_chat_threads()
        for r in rows:
            r["is_running"] = r["id"] in running_ids
        return JSONResponse(rows)

    async def create_chat_thread(req: Request) -> JSONResponse:
        body = await _json_body(req)
        thr = ledger.create_chat_thread(
            thread_id=new_id("thr"),
            title=str(body.get("title") or "新 CTCO 协调对话"),
            challenge_name=body.get("challenge_name"),
            agent_id=str(body.get("agent_id") or "ctco"),
        )
        return JSONResponse(thr)

    async def get_chat_thread(req: Request) -> JSONResponse:
        tid = req.path_params["thread_id"]
        thr = ledger.get_chat_thread(tid)
        if not thr:
            return JSONResponse({"error": "Chat thread not found"}, status_code=404)
        active = chat_run_mgr.get_active_run(tid)
        return JSONResponse(
            {
                "thread": thr,
                "messages": ledger.list_chat_messages(tid),
                "active_run": active.get_snapshot() if active else None,
            }
        )

    async def patch_chat_thread(req: Request) -> JSONResponse:
        tid = req.path_params["thread_id"]
        body = await _json_body(req)
        updated = ledger.update_chat_thread(
            tid,
            title=body.get("title") if "title" in body else None,
            challenge_name=body.get("challenge_name") if "challenge_name" in body else None,
            update_challenge="challenge_name" in body,
            agent_id=body.get("agent_id") if "agent_id" in body else None,
        )
        if not updated:
            return JSONResponse({"error": "Chat thread not found"}, status_code=404)
        return JSONResponse(updated)

    async def delete_chat_thread(req: Request) -> JSONResponse:
        tid = req.path_params["thread_id"]
        await chat_run_mgr.stop_and_discard_thread(tid, timeout=2.0)
        cleaned_jobs = await job_mgr.cleanup_thread_jobs(tid)
        if not ledger.delete_chat_thread(tid):
            return JSONResponse({"error": "Chat thread not found"}, status_code=404)
        # Also remove archived transcript JSONL for this thread if present
        import re as _re

        safe_tid = _re.sub(r"[^A-Za-z0-9_.-]+", "_", tid)[:64]
        tr_file = root / ".runtime" / "transcripts" / f"{safe_tid}.jsonl"
        if tr_file.is_file():
            try:
                tr_file.unlink()
            except OSError:
                pass
        return JSONResponse({"ok": True, "deleted": tid, "deleted_jobs": cleaned_jobs})

    async def stop_chat_turn(req: Request) -> JSONResponse:
        tid = req.path_params["thread_id"]
        was_running = chat_run_mgr.stop_run(tid)
        stopped_jobs = await job_mgr.stop_thread_jobs(tid, wait_exit=False)
        return JSONResponse(
            {
                "ok": True,
                "thread_id": tid,
                "was_running": was_running,
                "stopped_jobs": stopped_jobs,
            }
        )

    async def steer_chat_turn(req: Request) -> JSONResponse:
        tid = req.path_params["thread_id"]
        body = await _json_body(req)
        run = chat_run_mgr.get_active_run(tid)
        if not run:
            return JSONResponse({"ok": False, "running": False, "message": "当前对话未在运行中。"})
        msg_text = str(body.get("message") or "").strip()
        if not msg_text:
            return JSONResponse({"error": "message is required"}, status_code=400)
        saved = ledger.append_chat_message(
            msg_id=new_id("msg"),
            thread_id=tid,
            role="user",
            content=msg_text,
            metadata={"steered_mid_run": True},
        )
        run.enqueue_steer(saved)
        return JSONResponse({"ok": True, "running": True, "queued": True, "message": saved})

    async def review_chat_tool(req: Request) -> JSONResponse:
        tid = req.path_params["thread_id"]
        body = await _json_body(req)
        updated = ledger.update_chat_tool_review(
            thread_id=tid,
            call_id=str(body.get("call_id") or ""),
            review_status=str(body.get("review_status") or "pending"),
            review_note=str(body.get("review_note") or ""),
        )
        if not updated:
            return JSONResponse({"error": "Tool event not found"}, status_code=404)
        return JSONResponse({"ok": True, "event": updated})

    async def approve_chat_tool(req: Request) -> JSONResponse:
        tid = req.path_params["thread_id"]
        body = await _json_body(req)
        broker = chat_run_mgr.get_broker(tid)
        ok = broker.resolve(
            approval_id=str(body.get("approval_id") or ""),
            decision=str(body.get("decision") or "deny"),
            reason=str(body.get("reason") or ""),
        )
        if not ok:
            return JSONResponse({"error": "Approval request expired or not found"}, status_code=404)
        return JSONResponse({"ok": True})

    async def compact_chat_thread(req: Request) -> JSONResponse:
        tid = req.path_params["thread_id"]
        if chat_run_mgr.get_active_run(tid):
            return JSONResponse(
                {"ok": False, "error": "当前对话正在执行中，请先停止后再压缩上下文"},
                status_code=409,
            )
        return JSONResponse(await chat_agent.compact_thread(tid))

    async def fork_chat_thread(req: Request) -> JSONResponse:
        tid = req.path_params["thread_id"]
        body = await _json_body(req)
        forked = ledger.fork_chat_thread(
            source_thread_id=tid,
            new_thread_id=new_id("thr"),
            up_to_message_id=body.get("up_to_message_id"),
        )
        if not forked:
            return JSONResponse({"error": "Source thread not found"}, status_code=404)
        return JSONResponse(forked)

    async def rewind_chat_thread(req: Request) -> JSONResponse:
        tid = req.path_params["thread_id"]
        if chat_run_mgr.get_active_run(tid):
            return JSONResponse(
                {"ok": False, "error": "当前对话正在执行中，请先停止后再回退重跑"},
                status_code=409,
            )
        body = await _json_body(req)
        res = ledger.rewind_chat_thread(
            thread_id=tid, from_message_id=str(body.get("from_message_id") or "")
        )
        if not res:
            return JSONResponse({"error": "Message not found"}, status_code=404)
        return JSONResponse(res)

    async def export_chat_markdown(req: Request) -> JSONResponse:
        tid = req.path_params["thread_id"]
        thr = ledger.get_chat_thread(tid)
        if not thr:
            return JSONResponse({"error": "Chat thread not found"}, status_code=404)
        msgs = ledger.list_chat_messages(tid)
        lines = [f"# CTCO 协调作战与操作记录 — {thr['title']}", ""]
        for m in msgs:
            asst_lbl = (m.get("metadata") or {}).get("agent_name") or "CTCO 协调器"
            role_lbl = "👤 用户指令" if m["role"] == "user" else f"🤖 {asst_lbl}"
            lines.append(f"## {role_lbl}\n")
            lines.append(m["content"])
            lines.append("")
            for ev in m.get("tool_events") or []:
                rev = ev.get("review_status", "pending")
                note = f"（备注：{ev.get('review_note')}）" if ev.get("review_note") else ""
                lines.append(
                    f"- **操作**: `{ev.get('label') or ev.get('name')}` | 耗时 `{ev.get('duration_ms', 0)} ms` | 结果: {ev.get('summary', '')} | 审查: `{rev}` {note}"
                )
            lines.append("")
        return JSONResponse({"thread_id": tid, "filename": f"ctco_{tid}.md", "markdown": "\n".join(lines)})

    def _enriched_board_items(tid: str) -> list[dict[str, Any]]:
        items = ledger.list_board_items(tid)
        # Reconcile any board row whose linked solver job has already finished or flagged
        synced_any = False
        for it in items:
            rid = str(it.get("solver_run_id") or "").strip()
            if not rid:
                continue
            job = job_mgr.get_job(rid)
            if not job:
                continue
            if not job.get("running") and it.get("status") == "solving":
                raw_sum = job.get("summary")
                summary_d: dict[str, Any] = raw_sum if isinstance(raw_sum, dict) else {}
                ledger.sync_board_for_solver_run(
                    solver_run_id=rid,
                    job_status=str(job.get("status") or "completed"),
                    flags_detected=list(job.get("flags_detected") or []),
                    error_hint=str(summary_d.get("fatal_error") or ""),
                )
                synced_any = True
        if synced_any:
            items = ledger.list_board_items(tid)
        out: list[dict[str, Any]] = []
        for it in items:
            row = dict(it)
            rid = str(row.get("solver_run_id") or "").strip()
            if rid:
                job = job_mgr.get_job(rid)
                if job:
                    raw_sum2 = job.get("summary")
                    summary_d2: dict[str, Any] = raw_sum2 if isinstance(raw_sum2, dict) else {}
                    row["solver_job_status"] = str(job.get("status") or "")
                    row["solver_job_running"] = bool(job.get("running"))
                    row["solver_fatal_error"] = str(summary_d2.get("fatal_error") or "")
            out.append(row)
        return out

    async def get_thread_board_ep(req: Request) -> JSONResponse:
        tid = req.path_params["thread_id"]
        return JSONResponse({"thread_id": tid, "items": _enriched_board_items(tid)})

    async def upsert_thread_board_ep(req: Request) -> JSONResponse:
        tid = req.path_params["thread_id"]
        if not ledger.get_chat_thread(tid):
            return JSONResponse({"ok": False, "error": "Chat thread not found"}, status_code=404)
        body = await _json_body(req)
        try:
            item = ledger.upsert_board_item(
                thread_id=tid,
                challenge_name=str(body.get("challenge_name") or ""),
                category=str(body["category"]) if body.get("category") is not None else None,
                status=str(body["status"]) if body.get("status") is not None else None,
                endpoint=str(body["endpoint"]) if body.get("endpoint") is not None else None,
                solver_run_id=str(body["solver_run_id"]) if body.get("solver_run_id") is not None else None,
                candidate_flag=str(body["candidate_flag"]) if body.get("candidate_flag") is not None else None,
                submitted=bool(body["submitted"]) if body.get("submitted") is not None else None,
                notes=str(body["notes"]) if body.get("notes") is not None else None,
            )
            return JSONResponse({"ok": True, "item": item, "items": _enriched_board_items(tid)})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def delete_thread_board_ep(req: Request) -> JSONResponse:
        tid = req.path_params["thread_id"]
        cname = req.path_params["challenge_name"]
        deleted = ledger.delete_board_item(tid, cname)
        return JSONResponse({"ok": deleted, "items": _enriched_board_items(tid)})

    async def get_job_structured_ep(req: Request) -> JSONResponse:
        rid = req.path_params["run_id"]
        try:
            limit = max(10, min(int(req.query_params.get("limit", "120")), 400))
        except ValueError:
            return JSONResponse({"error": "invalid limit"}, status_code=400)
        events = await asyncio.to_thread(job_mgr.read_structured_solver_events, rid, limit)
        return JSONResponse({"run_id": rid, "events": events})

    async def chat_stream(req: Request) -> StreamingResponse:
        tid = req.path_params["thread_id"]
        body = await _json_body(req)
        run = chat_run_mgr.start_run(
            thread_id=tid,
            stream_factory=lambda r: chat_agent.run_turn_stream(
                thread_id=tid,
                user_message=str(body.get("message") or ""),
                challenge_name=body.get("challenge_name"),
                agent_id=body.get("agent_id"),
                images=body.get("images") or [],
                cancel_event=r.cancel_event,
                steer_queue=r.steer_queue,
                steer_event=r.steer_notify_event,
                approval_broker=r.approval_broker,
                settings_override=body.get("settings_override"),
            ),
        )

        async def event_gen():
            async for item in run.subscribe_stream(from_seq=0, send_snapshot_first=False):
                if item is None:
                    yield ": keepalive\n\n"
                    continue
                seq, ev_name, ev_data = item
                yield f"id: {seq}\nevent: {ev_name}\ndata: {json.dumps(ev_data, ensure_ascii=False)}\n\n"

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def attach_chat_stream(req: Request) -> StreamingResponse:
        tid = req.path_params["thread_id"]
        run = chat_run_mgr.get_active_run(tid)
        if not run:
            async def empty_gen():
                yield f"event: idle\ndata: {json.dumps({'thread_id': tid, 'running': False})}\n\n"

            return StreamingResponse(
                empty_gen(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        async def event_gen():
            async for item in run.subscribe_stream(send_snapshot_first=True):
                if item is None:
                    yield ": keepalive\n\n"
                    continue
                seq, ev_name, ev_data = item
                yield f"id: {seq}\nevent: {ev_name}\ndata: {json.dumps(ev_data, ensure_ascii=False)}\n\n"

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # --- Challenges & Writeups ---
    async def list_challenges_ep(req: Request) -> JSONResponse:
        items = await asyncio.to_thread(scan_challenges, _challenges_root())
        cat = req.query_params.get("category", "").strip().lower()
        state = req.query_params.get("state", "").strip().lower()
        kw = req.query_params.get("q", "").strip().lower()
        out = []
        for it in items:
            if cat and str(it.get("category", "")).lower() != cat:
                continue
            if state and str(it.get("state", "")).lower() != state:
                continue
            if kw and kw not in (
                f"{it.get('name', '')} {it.get('dir_name', '')} {it.get('description_preview', '')}"
            ).lower():
                continue
            out.append(it)
        return JSONResponse({"total": len(out), "challenges": out})

    async def create_challenge_ep(req: Request) -> JSONResponse:
        body = await _json_body(req)
        try:
            res = await asyncio.to_thread(
                create_challenge_package,
                _challenges_root(),
                name=str(body.get("name") or ""),
                category=str(body.get("category") or "misc"),
                description=str(body.get("description") or ""),
                connection_info=str(body.get("connection_info") or ""),
                value=int(body.get("value") or 100),
                challenge_mode=str(body.get("challenge_mode") or "local"),
                files_map=body.get("files_map") if isinstance(body.get("files_map"), dict) else None,
            )
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def get_challenge_ep(req: Request) -> JSONResponse:
        name = req.path_params["name"]
        try:
            detail = await asyncio.to_thread(inspect_challenge_detail, _challenges_root(), name)
            return JSONResponse(detail)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def read_challenge_file_ep(req: Request) -> JSONResponse:
        name = req.path_params["name"]
        rel_path = req.query_params.get("path", "")
        try:
            data = await asyncio.to_thread(
                read_safe_challenge_file, _challenges_root(), name, rel_path
            )
            return JSONResponse(data)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def upload_challenge_file_ep(req: Request) -> JSONResponse:
        name = req.path_params["name"]
        body = await _json_body(req)
        filename = str(body.get("filename") or "").strip()
        b64 = str(body.get("content_base64") or "").strip()
        if not filename or not b64:
            return JSONResponse({"error": "filename and content_base64 are required"}, status_code=400)
        try:
            raw = decode_base64_attachment(b64)
            res = await asyncio.to_thread(
                save_challenge_attachment,
                _challenges_root(),
                challenge_name=name,
                filename=filename,
                raw_bytes=raw,
            )
            return JSONResponse(res)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def delete_challenge_ep(req: Request) -> JSONResponse:
        name = req.path_params["name"]
        # Stop any active solve jobs targeting this challenge before deleting its bind-mounted folder
        norm_name = name.strip().replace("\\", "/")
        for j in job_mgr.list_jobs(limit=50):
            if not j.get("running"):
                continue
            j_ch = str(j.get("challenge") or "").replace("\\", "/")
            if j_ch == norm_name or j_ch.endswith(f"/{norm_name}") or Path(j_ch).name == Path(norm_name).name:
                await job_mgr.stop_job(str(j["run_id"]), wait_exit=True)
        try:
            res = await asyncio.to_thread(delete_challenge_package, _challenges_root(), name)
            # Clear stale thread challenge_name bindings
            for thr in ledger.list_chat_threads(limit=200):
                tch = str(thr.get("challenge_name") or "").replace("\\", "/")
                if tch and (tch == norm_name or Path(tch).name == Path(norm_name).name):
                    ledger.update_chat_thread(thr["id"], challenge_name=None, update_challenge=True)
            return JSONResponse(res)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    # --- Solve Jobs (Live ctf-solve Runs) ---
    async def list_jobs_ep(req: Request) -> JSONResponse:
        tid = req.query_params.get("thread_id", "").strip() or None
        hist_runs, traces = await asyncio.gather(
            asyncio.to_thread(job_mgr.list_historical_state_runs, 20),
            asyncio.to_thread(inspect_recent_traces, root, 20),
        )
        return JSONResponse(
            {
                "jobs": job_mgr.list_jobs(limit=50, thread_id=tid),
                "historical_runs": hist_runs,
                "recent_traces": traces,
            }
        )

    async def prune_jobs_ep(req: Request) -> JSONResponse:
        tid = req.query_params.get("thread_id", "").strip() or None
        return JSONResponse(await job_mgr.prune_finished_jobs(thread_id=tid))

    async def delete_job_ep(req: Request) -> JSONResponse:
        run_id = req.path_params["run_id"]
        res = await job_mgr.delete_job(run_id)
        if not res.get("ok"):
            return JSONResponse(res, status_code=404)
        return JSONResponse(res)

    async def start_job_ep(req: Request) -> JSONResponse:
        body = await _json_body(req)
        rt = load_runtime_settings(ledger)
        env_cfg = load_solver_env_config(ledger)
        try:
            job = await job_mgr.start_job(
                mode=str(body.get("mode") or "single"),
                challenge=str(body.get("challenge") or ""),
                challenges_dir=str(body.get("challenges_dir") or rt.challenges_dir),
                platform=str(body.get("platform") or rt.default_platform),
                platform_url=str(body.get("platform_url") or ""),
                ctfd_token=str(body.get("ctfd_token") or ""),
                browser_profile=str(body.get("browser_profile") or ""),
                image=str(body.get("image") or ""),
                models=[str(m) for m in (body.get("models") or rt.default_models)],
                initial_hypotheses=[
                    str(h).strip() for h in (body.get("initial_hypotheses") or []) if str(h).strip()
                ],
                coordinator=str(body.get("coordinator") or rt.default_coordinator),
                coordinator_model=str(body.get("coordinator_model") or ""),
                coordinator_full_access=body.get("coordinator_full_access"),
                writeup_model=str(body.get("writeup_model") or ""),
                challenge_types=[str(x) for x in (body.get("challenge_types") or [])],
                solver_mcp_config=str(
                    body.get("solver_mcp_config")
                    if body.get("solver_mcp_config") is not None
                    else rt.default_solver_mcp_config
                ),
                max_challenges=int(
                    body["max_challenges"]
                    if body.get("max_challenges") is not None
                    else env_cfg.max_concurrent_challenges
                ),
                max_preparations=int(
                    body["max_preparations"]
                    if body.get("max_preparations") is not None
                    else env_cfg.preparation_concurrency
                ),
                login=bool(body.get("login", False)),
                allow_submit=bool(
                    body.get("allow_submit")
                    if body.get("allow_submit") is not None
                    else rt.allow_submit_by_default
                ),
                resume_run=str(body.get("resume_run") or ""),
                verbose=bool(body.get("verbose", False)),
            )
            return JSONResponse(job)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def get_job_ep(req: Request) -> JSONResponse:
        run_id = req.path_params["run_id"]
        job = job_mgr.get_job(run_id)
        if not job:
            return JSONResponse({"error": "Solve job not found"}, status_code=404)
        return JSONResponse(job)

    async def stop_job_ep(req: Request) -> JSONResponse:
        run_id = req.path_params["run_id"]
        return JSONResponse(await job_mgr.stop_job(run_id, wait_exit=False))

    async def message_job_ep(req: Request) -> JSONResponse:
        run_id = req.path_params["run_id"]
        body = await _json_body(req)
        msg_text = str(body.get("message") or body.get("guidance") or "").strip()
        if not msg_text:
            return JSONResponse({"error": "message is required"}, status_code=400)
        target_ch = str(body.get("challenge") or "").strip()
        target_ag = str(body.get("target_agent") or body.get("agent") or "").strip()
        job = job_mgr.get_job(run_id)
        if job and job.get("mode") == "single":
            return JSONResponse(
                job_mgr.send_solver_guidance(
                    run_id,
                    msg_text,
                    sender="operator",
                    challenge=target_ch,
                    target_agent=target_ag,
                )
            )
        if target_ch or target_ag:
            return JSONResponse(
                job_mgr.send_solver_guidance(
                    run_id,
                    msg_text,
                    sender="operator",
                    challenge=target_ch,
                    target_agent=target_ag,
                )
            )
        return JSONResponse(await job_mgr.send_operator_message(run_id, msg_text))

    async def guide_job_ep(req: Request) -> JSONResponse:
        run_id = req.path_params["run_id"]
        body = await _json_body(req)
        guidance = str(body.get("guidance") or body.get("message") or "").strip()
        if not guidance:
            return JSONResponse({"error": "guidance is required"}, status_code=400)
        target_ch = str(body.get("challenge") or "").strip()
        target_ag = str(body.get("target_agent") or body.get("agent") or "").strip()
        return JSONResponse(
            job_mgr.send_solver_guidance(
                run_id,
                guidance,
                sender="operator",
                challenge=target_ch,
                target_agent=target_ag,
            )
        )

    async def confirm_login_job_ep(req: Request) -> JSONResponse:
        run_id = req.path_params["run_id"]
        return JSONResponse(await job_mgr.confirm_login(run_id))

    async def stream_job_events_ep(req: Request) -> StreamingResponse:
        run_id = req.path_params["run_id"]
        live = job_mgr.get_live_job(run_id)
        if not live:
            row = job_mgr.get_job(run_id)

            async def static_gen():
                if row:
                    yield f"event: job_snapshot\ndata: {json.dumps(row, ensure_ascii=False)}\n\n"
                    for line in row.get("recent_logs") or []:
                        yield f"event: log\ndata: {json.dumps({'line': line}, ensure_ascii=False)}\n\n"
                yield f"event: job_finished\ndata: {json.dumps({'run_id': run_id, 'status': row.get('status') if row else 'not_found'}, ensure_ascii=False)}\n\n"

            return StreamingResponse(
                static_gen(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        async def live_gen():
            async for item in live.subscribe():
                if item is None:
                    yield ": keepalive\n\n"
                    continue
                yield f"id: {item['seq']}\nevent: {item['event']}\ndata: {json.dumps(item['data'], ensure_ascii=False)}\n\n"

        return StreamingResponse(
            live_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # --- Knowledge Base ---
    async def knowledge_status_ep(_req: Request) -> JSONResponse:
        def _load() -> dict[str, Any]:
            cfg = Settings()
            loc = dict(LocalKnowledge().status())
            loc["document_count"] = int(loc.get("documents") or 0)
            ext = dict(ExternalKnowledge(cfg.external_knowledge_dir).status())
            ext["document_count"] = int(ext.get("documents") or 0)
            return {
                "local": loc,
                "external": ext,
                "inbox_drafts": list_inbox_drafts(),
                "local_docs": list_curated_local_docs(),
            }

        return JSONResponse(await asyncio.to_thread(_load))

    async def knowledge_search_ep(req: Request) -> JSONResponse:
        q = req.query_params.get("q", "").strip()
        kind = req.query_params.get("kind", "").strip()
        try:
            limit = max(1, min(int(req.query_params.get("limit", "8")), 20))
        except ValueError:
            return JSONResponse({"error": "invalid limit"}, status_code=400)
        if not q:
            return JSONResponse({"results": [], "total": 0})
        svc = build_knowledge_service()
        res = await asyncio.to_thread(svc.search, q, kind=kind, limit=limit)
        items = list(res) if isinstance(res, list) else list((res.get("results") or []) if isinstance(res, dict) else [])
        return JSONResponse({"results": items, "total": len(items)})

    async def knowledge_read_ep(req: Request) -> JSONResponse:
        doc_id = req.query_params.get("document_id", "").strip()
        try:
            start = max(1, int(req.query_params.get("start_line", "1")))
            count = max(1, min(int(req.query_params.get("line_count", "150")), 400))
        except ValueError:
            return JSONResponse({"error": "invalid start_line or line_count"}, status_code=400)
        if not doc_id:
            return JSONResponse({"error": "document_id is required"}, status_code=400)
        svc = build_knowledge_service()
        try:
            res = await svc.read_async(doc_id, start_line=start, line_count=count)
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def knowledge_inbox_read_ep(req: Request) -> JSONResponse:
        fname = req.path_params["filename"]
        if "/" in fname or "\\" in fname or ".." in fname:
            return JSONResponse({"error": "Invalid filename"}, status_code=400)
        p = (KNOWLEDGE_INBOX_DIR / fname).resolve()
        if not p.is_relative_to(KNOWLEDGE_INBOX_DIR.resolve()) or not p.is_file():
            return JSONResponse({"error": "Draft not found"}, status_code=404)
        return JSONResponse({"filename": fname, "content": p.read_text(encoding="utf-8", errors="replace")})

    async def knowledge_approve_ep(req: Request) -> JSONResponse:
        body = await _json_body(req)
        fname = str(body.get("filename") or "").strip()
        if not fname or "/" in fname or "\\" in fname or ".." in fname:
            return JSONResponse({"error": "Invalid draft filename"}, status_code=400)
        operator_reviewed = bool(body.get("operator_reviewed", True))
        try:
            res = await asyncio.to_thread(
                approve_draft,
                fname,
                allow_operator_review=operator_reviewed,
            )
            return JSONResponse({"ok": True, "result": res})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def knowledge_index_local_ep(_req: Request) -> JSONResponse:
        try:
            res = await asyncio.to_thread(LocalKnowledge.index)
            return JSONResponse({"ok": True, "manifest": res})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def knowledge_sync_ep(req: Request) -> JSONResponse:
        body = await _json_body(req)
        ref = str(body.get("ref") or "main").strip() or "main"
        try:
            res = await asyncio.to_thread(
                ExternalKnowledge.sync, Settings().external_knowledge_dir, ref=ref
            )
            return JSONResponse({"ok": True, "result": res})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def knowledge_inbox_delete_ep(req: Request) -> JSONResponse:
        fname = req.path_params["filename"]
        if "/" in fname or "\\" in fname or ".." in fname:
            return JSONResponse({"error": "Invalid filename"}, status_code=400)
        p = (KNOWLEDGE_INBOX_DIR / fname).resolve()
        if not p.is_relative_to(KNOWLEDGE_INBOX_DIR.resolve()) or not p.is_file():
            return JSONResponse({"error": "Draft not found"}, status_code=404)
        p.unlink()
        return JSONResponse({"ok": True, "deleted": fname})

    # --- Writeup Audit & Backfill ---
    async def writeups_audit_ep(req: Request) -> JSONResponse:
        ch = req.query_params.get("challenge", "").strip()
        names = (ch,) if ch else ()
        rows = await asyncio.to_thread(audit_writeups, _challenges_root(), names)
        return JSONResponse({"total": len(rows), "rows": rows})

    async def writeups_backfill_ep(req: Request) -> JSONResponse:
        body = await _json_body(req)
        run_id = str(body.get("run_id") or "").strip()
        if not run_id:
            return JSONResponse({"error": "run_id is required"}, status_code=400)
        ch = str(body.get("challenge") or "").strip()
        names = (ch,) if ch else ()
        try:
            scheduled, messages = await run_backfill(
                run_id,
                _challenges_root(),
                root / "logs",
                model_spec=str(body.get("model_spec") or ""),
                force=bool(body.get("force", False)),
                challenge_names=names,
                upgrade_format=bool(body.get("upgrade_format", False)),
            )
            return JSONResponse({"ok": True, "scheduled": scheduled, "messages": messages})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    # --- Solver MCP & Plugins ---
    async def mcp_status_ep(_req: Request) -> JSONResponse:
        rt = load_runtime_settings(ledger)
        env_cfg = load_solver_env_config(ledger)
        mcp_info = await asyncio.to_thread(
            inspect_solver_mcp_config, root, rt.default_solver_mcp_config
        )
        sandbox_info = await asyncio.to_thread(
            inspect_sandbox_status, root, env_cfg.sandbox_image
        )
        plugin_dir = root / "plugins" / "ctf-agent-solver"
        return JSONResponse(
            {
                "docker_cli": shutil.which("docker") or "",
                "sandbox": sandbox_info,
                "mcp": mcp_info,
                "plugin_present": plugin_dir.is_dir(),
                "plugin_path": str(plugin_dir) if plugin_dir.is_dir() else "",
            }
        )

    async def upsert_mcp_server_ep(req: Request) -> JSONResponse:
        server_name = req.path_params["server_name"]
        body = await _json_body(req)
        rt = load_runtime_settings(ledger)
        try:
            updated = await asyncio.to_thread(
                upsert_solver_mcp_server,
                root,
                config_path=rt.default_solver_mcp_config,
                server_name=server_name,
                spec=body,
            )
            return JSONResponse({"ok": True, "mcp": updated})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def delete_mcp_server_ep(req: Request) -> JSONResponse:
        server_name = req.path_params["server_name"]
        rt = load_runtime_settings(ledger)
        try:
            updated = await asyncio.to_thread(
                delete_solver_mcp_server,
                root,
                config_path=rt.default_solver_mcp_config,
                server_name=server_name,
            )
            return JSONResponse({"ok": True, "mcp": updated})
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def sandbox_status_ep(_req: Request) -> JSONResponse:
        env_cfg = load_solver_env_config(ledger)
        return JSONResponse(
            await asyncio.to_thread(inspect_sandbox_status, root, env_cfg.sandbox_image)
        )

    async def sandbox_build_ep(req: Request) -> JSONResponse:
        body = await _json_body(req)
        try:
            job = await job_mgr.start_sandbox_build(
                image=str(body.get("image") or ""),
                skip_build=bool(body.get("skip_build", False)),
                min_free_gib=int(body.get("min_free_gib") or 30),
            )
            return JSONResponse(job)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    # --- Custom Agents & Coordinators Studio (CTCO) ---
    async def list_agents_ep(_req: Request) -> JSONResponse:
        agents = [mask_agent_view(a) for a in ensure_builtin_agents(ledger)]
        return JSONResponse(
            {
                "agents": agents,
                "tool_groups": ALL_TOOL_GROUPS,
                "templates": AGENT_TEMPLATES,
            }
        )

    async def save_agent_ep(req: Request) -> JSONResponse:
        body = await _json_body(req)
        try:
            saved = validate_and_save_agent(ledger, body)
            return JSONResponse({"ok": True, "agent": mask_agent_view(saved)})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def update_agent_ep(req: Request) -> JSONResponse:
        aid = req.path_params["agent_id"]
        body = await _json_body(req)
        body["id"] = aid
        try:
            saved = validate_and_save_agent(ledger, body)
            return JSONResponse({"ok": True, "agent": mask_agent_view(saved)})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def delete_agent_ep(req: Request) -> JSONResponse:
        aid = req.path_params["agent_id"]
        if not ledger.delete_agent(aid):
            return JSONResponse({"error": "Agent not found or is built-in"}, status_code=400)
        return JSONResponse({"ok": True, "deleted": aid})

    # --- Frontend Static Bundle (SPA fallback) ---
    dist_dir = (root / "frontend" / "dist").resolve()

    async def spa_fallback(req: Request) -> Response:
        req_path = req.path_params.get("full_path", "")
        if req_path.startswith("api/"):
            return JSONResponse({"error": "Not found"}, status_code=404)
        if dist_dir.is_dir():
            candidate = (dist_dir / req_path).resolve()
            if req_path and candidate.is_relative_to(dist_dir) and candidate.is_file():
                return FileResponse(candidate)
            index_html = dist_dir / "index.html"
            if index_html.is_file():
                return FileResponse(index_html)
        return JSONResponse(
            {
                "service": "ctf-agent-ui",
                "message": "Frontend bundle not built yet. Run `cd frontend && npm run build` or `npm run dev`.",
            }
        )

    # --- Zero-Token System Doctor (replaces wasteful 3-way LLM readonly inspection) ---
    async def doctor_ep(_req: Request) -> JSONResponse:
        def _collect() -> dict[str, Any]:
            rt = load_runtime_settings(ledger)
            env_cfg = load_solver_env_config(ledger)
            brain_v = load_brain_config(ledger).masked_view()
            challenges = scan_challenges(_challenges_root())
            mcp_info = inspect_solver_mcp_config(root, rt.default_solver_mcp_config)
            sandbox_info = inspect_sandbox_status(root, env_cfg.sandbox_image)
            loc_kb = dict(LocalKnowledge().status())
            ext_kb = dict(ExternalKnowledge(Settings().external_knowledge_dir).status())
            inbox = list_inbox_drafts()
            traces = inspect_recent_traces(root, 10)
            jobs = job_mgr.list_jobs(limit=20)
            running_jobs = [j for j in jobs if j.get("running")]
            checks: list[dict[str, Any]] = [
                {
                    "id": "brain",
                    "name": "大脑模型配置",
                    "ok": bool(brain_v.get("configured")),
                    "detail": (
                        f"{brain_v.get('provider')} · {brain_v.get('model')} ({brain_v.get('protocol')})"
                        if brain_v.get("configured")
                        else "未配置 API Key 或 Base URL，请点击右上角「配置大脑模型」"
                    ),
                },
                {
                    "id": "sandbox",
                    "name": "Docker 沙箱镜像",
                    "ok": bool(
                        sandbox_info.get("image_ready")
                        or (sandbox_info.get("engine_running") and sandbox_info.get("image_present"))
                    ),
                    "detail": (
                        (
                            f"镜像 {sandbox_info.get('image_name') or sandbox_info.get('image') or env_cfg.sandbox_image} 就绪"
                            + (
                                f" ({sandbox_info['image_size_gib']} GiB)"
                                if sandbox_info.get("image_size_gib")
                                else ""
                            )
                        )
                        if (
                            sandbox_info.get("image_ready")
                            or (sandbox_info.get("engine_running") and sandbox_info.get("image_present"))
                        )
                        else str(
                            sandbox_info.get("error")
                            or sandbox_info.get("message")
                            or (
                                f"Docker 已运行 (v{sandbox_info.get('engine_version')})，但沙箱镜像 "
                                f"{sandbox_info.get('image_name') or env_cfg.sandbox_image} 尚未构建"
                                if sandbox_info.get("engine_running")
                                else "Docker 或沙箱镜像未就绪"
                            )
                        )
                    ),
                },
                {
                    "id": "challenges",
                    "name": "本地题库与题解",
                    "ok": True,
                    "detail": f"共 {len(challenges)} 道题（已解 {sum(1 for c in challenges if c.get('state') == 'solved')} 道，题解 {sum(1 for c in challenges if c.get('has_writeup'))} 篇）",
                },
                {
                    "id": "knowledge",
                    "name": "离线知识库",
                    "ok": bool(loc_kb.get("available") or ext_kb.get("available")),
                    "detail": f"本地精选 {int(loc_kb.get('documents') or 0)} 篇 · 外部快照 {int(ext_kb.get('documents') or 0)} 篇 · 待审草稿 {len(inbox)} 篇",
                },
                {
                    "id": "mcp",
                    "name": "Solver MCP 逆向工具链",
                    "ok": bool(mcp_info.get("configured")),
                    "detail": (
                        f"已配置 {len(mcp_info.get('servers') or {})} 个服务: {', '.join((mcp_info.get('servers') or {}).keys())}"
                        if mcp_info.get("configured")
                        else "未配置外部 MCP（不影响常规 Web/Pwn/Crypto 求解）"
                    ),
                },
                {
                    "id": "jobs",
                    "name": "求解任务与近期 Trace",
                    "ok": True,
                    "detail": f"运行中求解器 {len(running_jobs)} 个 · 历史记录 {len(jobs)} 条 · 最近 Trace {len(traces)} 份",
                },
            ]
            return {
                "ok": all(c["ok"] for c in checks[:2]),
                "token_cost": 0,
                "checks": checks,
                "active_jobs": len(running_jobs),
            }

        return JSONResponse(await asyncio.to_thread(_collect))

    routes = [
        Route("/api/health", health, methods=["GET"]),
        Route("/api/doctor", doctor_ep, methods=["GET"]),
        Route("/api/brain", get_brain, methods=["GET"]),
        Route("/api/brain", update_brain, methods=["PUT"]),
        Route("/api/brain/test", test_brain, methods=["POST"]),
        Route("/api/brain/ollama-models", list_ollama_models, methods=["GET"]),
        Route("/api/settings", get_settings, methods=["GET"]),
        Route("/api/settings", update_settings, methods=["PUT"]),
        Route("/api/settings/reset", reset_settings_ep, methods=["POST"]),
        Route("/api/env-config", get_env_config_ep, methods=["GET"]),
        Route("/api/env-config", update_env_config_ep, methods=["PUT"]),
        Route("/api/memories", list_memories, methods=["GET"]),
        Route("/api/memories", add_memory, methods=["POST"]),
        Route("/api/memories", clear_memories, methods=["DELETE"]),
        Route("/api/memories/{memory_id}", delete_memory, methods=["DELETE"]),
        Route("/api/chat/threads", list_chat_threads, methods=["GET"]),
        Route("/api/chat/threads", create_chat_thread, methods=["POST"]),
        Route("/api/chat/threads/{thread_id}", get_chat_thread, methods=["GET"]),
        Route("/api/chat/threads/{thread_id}", patch_chat_thread, methods=["PATCH"]),
        Route("/api/chat/threads/{thread_id}", delete_chat_thread, methods=["DELETE"]),
        Route("/api/chat/threads/{thread_id}/chat", chat_stream, methods=["POST"]),
        Route("/api/chat/threads/{thread_id}/stream", attach_chat_stream, methods=["GET"]),
        Route("/api/chat/threads/{thread_id}/stop", stop_chat_turn, methods=["POST"]),
        Route("/api/chat/threads/{thread_id}/steer", steer_chat_turn, methods=["POST"]),
        Route("/api/chat/threads/{thread_id}/review", review_chat_tool, methods=["POST"]),
        Route("/api/chat/threads/{thread_id}/approve", approve_chat_tool, methods=["POST"]),
        Route("/api/chat/threads/{thread_id}/compact", compact_chat_thread, methods=["POST"]),
        Route("/api/chat/threads/{thread_id}/fork", fork_chat_thread, methods=["POST"]),
        Route("/api/chat/threads/{thread_id}/rewind", rewind_chat_thread, methods=["POST"]),
        Route("/api/chat/threads/{thread_id}/export-md", export_chat_markdown, methods=["GET"]),
        Route("/api/chat/threads/{thread_id}/board", get_thread_board_ep, methods=["GET"]),
        Route("/api/chat/threads/{thread_id}/board", upsert_thread_board_ep, methods=["POST"]),
        Route("/api/chat/threads/{thread_id}/board/{challenge_name}", delete_thread_board_ep, methods=["DELETE"]),
        Route("/api/challenges", list_challenges_ep, methods=["GET"]),
        Route("/api/challenges", create_challenge_ep, methods=["POST"]),
        Route("/api/challenges/{name}/file", read_challenge_file_ep, methods=["GET"]),
        Route("/api/challenges/{name}/upload", upload_challenge_file_ep, methods=["POST"]),
        Route("/api/challenges/{name}", get_challenge_ep, methods=["GET"]),
        Route("/api/challenges/{name}", delete_challenge_ep, methods=["DELETE"]),
        Route("/api/jobs", list_jobs_ep, methods=["GET"]),
        Route("/api/jobs", start_job_ep, methods=["POST"]),
        Route("/api/jobs", prune_jobs_ep, methods=["DELETE"]),
        Route("/api/jobs/{run_id}", get_job_ep, methods=["GET"]),
        Route("/api/jobs/{run_id}", delete_job_ep, methods=["DELETE"]),
        Route("/api/jobs/{run_id}/stop", stop_job_ep, methods=["POST"]),
        Route("/api/jobs/{run_id}/message", message_job_ep, methods=["POST"]),
        Route("/api/jobs/{run_id}/guide", guide_job_ep, methods=["POST"]),
        Route("/api/jobs/{run_id}/confirm-login", confirm_login_job_ep, methods=["POST"]),
        Route("/api/jobs/{run_id}/events", stream_job_events_ep, methods=["GET"]),
        Route("/api/jobs/{run_id}/structured", get_job_structured_ep, methods=["GET"]),
        Route("/api/knowledge/status", knowledge_status_ep, methods=["GET"]),
        Route("/api/knowledge/search", knowledge_search_ep, methods=["GET"]),
        Route("/api/knowledge/read", knowledge_read_ep, methods=["GET"]),
        Route("/api/knowledge/inbox/{filename}", knowledge_inbox_read_ep, methods=["GET"]),
        Route("/api/knowledge/inbox/{filename}", knowledge_inbox_delete_ep, methods=["DELETE"]),
        Route("/api/knowledge/approve", knowledge_approve_ep, methods=["POST"]),
        Route("/api/knowledge/index-local", knowledge_index_local_ep, methods=["POST"]),
        Route("/api/knowledge/sync", knowledge_sync_ep, methods=["POST"]),
        Route("/api/writeups/audit", writeups_audit_ep, methods=["GET"]),
        Route("/api/writeups/backfill", writeups_backfill_ep, methods=["POST"]),
        Route("/api/mcp/status", mcp_status_ep, methods=["GET"]),
        Route("/api/mcp/servers/{server_name}", upsert_mcp_server_ep, methods=["PUT"]),
        Route("/api/mcp/servers/{server_name}", delete_mcp_server_ep, methods=["DELETE"]),
        Route("/api/sandbox/status", sandbox_status_ep, methods=["GET"]),
        Route("/api/sandbox/build", sandbox_build_ep, methods=["POST"]),
        Route("/api/agents", list_agents_ep, methods=["GET"]),
        Route("/api/agents", save_agent_ep, methods=["POST"]),
        Route("/api/agents/{agent_id}", update_agent_ep, methods=["PUT"]),
        Route("/api/agents/{agent_id}", delete_agent_ep, methods=["DELETE"]),
        Route("/", spa_fallback, methods=["GET"]),
        Route("/{full_path:path}", spa_fallback, methods=["GET"]),
    ]

    middleware = [
        Middleware(
            CORSMiddleware,
            allow_origins=sorted(_LOCAL_DEV_ORIGINS),
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        ),
        Middleware(_CtcoSecurityMiddleware, expected_token=resolved_ui_token),
    ]

    @asynccontextmanager
    async def _lifespan(_app: Starlette):
        # Best-effort startup sweep of orphaned ctf-agent Docker containers left by hard-killed runs
        asyncio.create_task(job_mgr.cleanup_orphan_sandboxes(), name="ctf_startup_orphan_sweep")
        yield
        for tid in list(chat_run_mgr.running_thread_ids()):
            chat_run_mgr.stop_run(tid)
        await job_mgr.shutdown_all()

    return Starlette(routes=routes, middleware=middleware, lifespan=_lifespan)


_cached_default_app: Starlette | None = None


def __getattr__(name: str) -> Any:
    global _cached_default_app
    if name == "app":
        if _cached_default_app is None:
            _cached_default_app = create_app()
        return _cached_default_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
