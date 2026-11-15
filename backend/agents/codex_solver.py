"""Codex solver — drives `codex app-server` via JSON-RPC 2.0 over stdio.

Protocol shapes verified against codex-cli 0.116.0 schema:
- thread/start returns {thread: {id, ...}, ...}
- turn/start takes {threadId, input: UserInput[]}
- Dynamic tool calls arrive as item/tool/call server requests with DynamicToolCallParams
  {tool, arguments, callId, threadId, turnId}
- Client responds with DynamicToolCallResponse {contentItems: [{type, text}], success}
- Token usage via thread/tokenUsage/updated notification
- Turn completion via turn/completed notification with {threadId, turn: Turn}
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
import logging
import sqlite3
import time
from typing import Any

from backend.cost_tracker import CostTracker
from backend.hypothesis_tracking import HypothesisTracker
from backend.loop_detect import LoopDetector
from backend.models import model_id_from_spec, supports_vision
from backend.output_types import solver_output_json_schema
from backend.platforms.base import PlatformAdapter
from backend.prompts import ChallengeMeta, build_prompt, list_distfiles
from backend.sandbox import DockerSandbox
from backend.sdk_usage import CodexUsage
from backend.solver_base import (
    BLOCKED,
    BUDGET_EXHAUSTED,
    CANCELLED,
    CANDIDATE_FOUND,
    ERROR,
    FLAG_FOUND,
    GAVE_UP,
    NEEDS_INPUT,
    QUOTA_ERROR,
    TIMED_OUT,
    SolverResult,
)
from backend.tools.core import (
    do_bash,
    do_list_files,
    do_read_file,
    do_view_image,
    do_web_fetch,
    do_webhook_create,
    do_webhook_get_requests,
    do_write_file,
)
from backend.tools.knowledge import KNOWLEDGE_TOOL_SPECS
from backend.tracing import SolverTracer
from backend.writeup_evidence import evidence_context

logger = logging.getLogger(__name__)

_rpc_counter = itertools.count(1)

# Per-model reasoning effort (only for models that support it)
REASONING_EFFORT: dict[str, str] = {
    "gpt-5.3-codex": "xhigh",
}


def _next_id() -> int:
    return next(_rpc_counter)


# DynamicToolSpec[] for thread/start
SANDBOX_TOOLS = [
    {
        "name": "bash",
        "description": "Execute a bash command in the Docker sandbox.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout_seconds": {"type": "integer", "default": 60},
            },
            "required": ["command"],
        },
    },
    {
        "name": "bash_checked",
        "description": "Run a preflight self-test, then execute the command only if it exits 0. Both stages use the same sandbox but separate shells; passing only proves the tested properties.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "preflight_command": {"type": "string"},
                "command": {"type": "string"},
                "timeout_seconds": {"type": "integer", "default": 60},
                "preflight_timeout_seconds": {"type": "integer", "default": 15},
            },
            "required": ["preflight_command", "command"],
        },
    },
    {
        "name": "report_experiment",
        "description": "Record a scoped, unverified hypothesis test. Explicit contradictions, rejected candidates and repeated no-new-evidence reports request counterexample review.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "hypothesis_id": {"type": "string"}, "claim": {"type": "string"},
                "test_id": {"type": "string"},
                "outcome": {"type": "string", "enum": ["progress", "no_new_evidence", "candidate_rejected", "hypothesis_contradicted"]},
                "observation": {"type": "string"}, "scope": {"type": "string"},
            },
            "required": ["hypothesis_id", "claim", "test_id", "outcome", "observation", "scope"],
        },
    },
    {
        "name": "report_candidate",
        "description": "Immediately report an unverified candidate and its observed source without submitting it.",
        "inputSchema": {
            "type": "object",
            "properties": {"flag": {"type": "string"}, "evidence": {"type": "string", "default": ""}},
            "required": ["flag"],
        },
    },
    {
        "name": "read_file",
        "description": "Read a file from the sandbox container.",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
    },
    {
        "name": "write_file",
        "description": "Write a file into the sandbox container.",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]},
    },
    {
        "name": "list_files",
        "description": "List files in a directory in the sandbox.",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string", "default": "/challenge/distfiles"}}},
    },
    {
        "name": "submit_flag",
        "description": "Submit a flag through the configured platform. Returns CORRECT, ALREADY SOLVED, or INCORRECT.",
        "inputSchema": {"type": "object", "properties": {"flag": {"type": "string"}}, "required": ["flag"]},
    },
    {
        "name": "submit_artifact",
        "description": "Submit named text artifacts through the challenge-specific workflow. files maps field names to sandbox workspace paths; values maps other fields to text. Pending is not a confirmed solve.",
        "inputSchema": {"type": "object", "properties": {"files": {"type": "object", "additionalProperties": {"type": "string"}}, "values": {"type": "object", "additionalProperties": {"type": "string"}}, "uploads": {"type": "object", "additionalProperties": {"type": "string"}}}, "required": ["files", "values"]},
    },
    {
        "name": "confirm_submission",
        "description": "Judge the browser evidence from submit_flag. Set accepted=true only when the page clearly confirms this exact flag was accepted.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "flag": {"type": "string"},
                "accepted": {"type": "boolean"},
                "reason": {"type": "string"},
            },
            "required": ["flag", "accepted", "reason"],
        },
    },
    {
        "name": "web_fetch",
        "description": "Fetch a URL from the host network.",
        "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}, "method": {"type": "string", "default": "GET"}, "body": {"type": "string", "default": ""}}, "required": ["url"]},
    },
    {
        "name": "webhook_create",
        "description": "Create a webhook.site token for out-of-band HTTP callbacks (XSS, SSRF, bot challenges).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "webhook_get_requests",
        "description": "Retrieve HTTP requests received by a webhook.site token.",
        "inputSchema": {"type": "object", "properties": {"uuid": {"type": "string"}}, "required": ["uuid"]},
    },
    {
        "name": "view_image",
        "description": "View an image file from the sandbox for visual/steg analysis.",
        "inputSchema": {"type": "object", "properties": {"filename": {"type": "string"}}, "required": ["filename"]},
    },
    {
        "name": "notify_coordinator",
        "description": "Send a strategic message to the coordinator (e.g. flag format discovery, shared vulnerability, request for help).",
        "inputSchema": {"type": "object", "properties": {"message": {"type": "string"}}, "required": ["message"]},
    },
    {
        "name": "request_coordinator",
        "description": "Ask the coordinator to perform a concrete action or provide information, and wait for its correlated reply. Never send credentials.",
        "inputSchema": {"type": "object", "properties": {"message": {"type": "string"}}, "required": ["message"]},
    },
    {
        "name": "check_coordinator_request",
        "description": "Check one coordinator request by ID, or list this solver's requests with an empty ID.",
        "inputSchema": {"type": "object", "properties": {"request_id": {"type": "string"}}},
    },
]


class CodexSolver:
    """Codex solver speaking the actual app-server JSON-RPC 2.0 protocol."""

    def __init__(
        self,
        model_spec: str,
        challenge_dir: str,
        meta: ChallengeMeta,
        platform: PlatformAdapter,
        cost_tracker: CostTracker,
        settings: object,
        cancel_event: asyncio.Event | None = None,
        no_submit: bool = False,
        submit_fn=None,
        confirmation_fn=None,
        message_bus=None,
        notify_coordinator=None,
        request_coordinator=None,
        knowledge_context: str = "",
        knowledge_service=None,
        analysis_gateway=None,
        check_coordinator_request=None,
        report_candidate=None,
    ) -> None:
        self.model_spec = model_spec
        self.model_id = model_id_from_spec(model_spec)
        self.challenge_dir = challenge_dir
        self.meta = meta
        self.message_bus = message_bus
        self.notify_coordinator = notify_coordinator
        self.report_candidate = report_candidate
        self.request_coordinator = request_coordinator
        self.check_coordinator_request = check_coordinator_request
        self.knowledge_context = knowledge_context
        self.knowledge_service = knowledge_service
        from backend.knowledge_service import KnowledgeQueryBudget

        self.knowledge_query_budget = KnowledgeQueryBudget(knowledge_service) if knowledge_service else None
        self.analysis_gateway = analysis_gateway
        self.role = ""
        self.platform = platform
        self.cost_tracker = cost_tracker
        self.settings = settings
        self.cancel_event = cancel_event or asyncio.Event()
        self.no_submit = no_submit
        self.submit_fn = submit_fn
        self.confirmation_fn = confirmation_fn

        self.sandbox: DockerSandbox | None = DockerSandbox(
            image=getattr(settings, "sandbox_image", "ctf-sandbox"),
            challenge_dir=challenge_dir,
            memory_limit=getattr(settings, "container_memory_limit", "4g"),
        )
        self.use_vision = supports_vision(model_spec)
        self.loop_detector = LoopDetector()
        self.hypothesis_tracker = HypothesisTracker()
        self.tracer = SolverTracer(
            meta.name, self.model_id, challenge_dir=challenge_dir,
            run_id=str(getattr(settings, "challenge_run_id", "") or ""),
        )
        self.tracer.knowledge_snapshots = {
            "external": knowledge_service.external.snapshot_id if knowledge_service else "",
            "local": knowledge_service.local.snapshot_id if knowledge_service else "",
        }
        self.agent_name = f"{meta.name}/{self.model_id}"

        self._proc: asyncio.subprocess.Process | None = None
        self._thread_id: str | None = None
        self._step_count = 0
        self._attempt_step_start = 0
        self._flag: str | None = None
        self._confirmed = False
        self._findings = ""
        self._evidence: tuple[str, ...] = ()
        self._solution_steps: tuple[str, ...] = ()
        self._exp_paths: tuple[str, ...] = ()
        self._artifact_paths: tuple[str, ...] = ()
        self._exp_run_command = ""
        self._cost_usd = 0.0
        self._bump_insights: str | None = None
        self._structured_output: dict | None = None
        self._turn_error: str | None = None
        self._compact_requested = False
        self._pending_responses: dict[int, asyncio.Future] = {}
        self._reader_task: asyncio.Task | None = None
        self._turn_done: asyncio.Event = asyncio.Event()
        from backend.solver_mcp import BROKER_TOOL_SPECS
        self._dynamic_tools = [*SANDBOX_TOOLS]
        if callable(getattr(platform, "interact_challenge", None)):
            self._dynamic_tools.append({
                "name": "interact_challenge",
                "description": "Send one message to the configured challenge chat through the persistent platform browser and wait for its final visible reply. An unknown outcome may already be sent; inspect before retrying.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"message": {"type": "string"}},
                    "required": ["message"],
                },
            })
        if analysis_gateway:
            self._dynamic_tools.extend(BROKER_TOOL_SPECS)
        if knowledge_service:
            self._dynamic_tools.extend(KNOWLEDGE_TOOL_SPECS)

    async def start(self) -> None:
        self._validate_challenge_package()
        assert self.sandbox is not None
        await self.sandbox.start()

        arch_result = await self.sandbox.exec("uname -m", timeout_s=10)
        container_arch = arch_result.stdout.strip() or "unknown"
        ghidra_result = await self.sandbox.exec(
            "command -v ghidra-headless >/dev/null && test -f /opt/ghidra/support/analyzeHeadless",
            timeout_s=10,
        )

        distfile_names = list_distfiles(self.challenge_dir)
        system_prompt = build_prompt(
            self.meta, distfile_names, container_arch=container_arch,
            has_named_tools=True,
            knowledge_context=self.knowledge_context,
            role=self.role,
            has_analysis_tools=self.analysis_gateway is not None,
            has_ghidra=ghidra_result.exit_code == 0,
            has_coordinator=self.request_coordinator is not None,
        )

        self._proc = await asyncio.create_subprocess_exec(
            "codex", "app-server",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )

        self._reader_task = asyncio.create_task(self._read_loop())

        # Initialize handshake: send initialize request, then initialized notification
        await self._rpc("initialize", {
            "clientInfo": {"name": "ctf-agent", "version": "2.0.0"},
            "capabilities": {"experimentalApi": True},
        })
        await self._send_notification("initialized", {})

        # thread/start — personality is enum, system prompt in baseInstructions
        # Prepend sandbox path reminder to prevent models from using host paths
        tool_names = [str(t["name"]) for t in self._dynamic_tools]
        sandbox_preamble = (
            "IMPORTANT: You are running inside a Docker sandbox. "
            "All files are under /challenge/ — distfiles at /challenge/distfiles/, "
            "workspace at /challenge/workspace/. Do NOT use any paths outside /challenge/. "
            f"Your tools: {', '.join(tool_names)}. Use these for ALL operations.\n\n"
        )
        thread_params = {
            "model": self.model_id,
            "personality": "pragmatic",
            "baseInstructions": sandbox_preamble + system_prompt,
            "cwd": "/challenge",
            "approvalPolicy": "on-request",
            "sandbox": "read-only",
            "serviceTier": "flex",
            "dynamicTools": self._dynamic_tools,
        }
        # Reasoning effort for models that support it
        reasoning = REASONING_EFFORT.get(self.model_id)
        if reasoning:
            thread_params["reasoningEffort"] = reasoning
        resp = await self._rpc("thread/start", thread_params)
        # ThreadStartResponse: result.thread.id
        self._thread_id = resp.get("result", {}).get("thread", {}).get("id", "")

        self.tracer.event(
            "start", challenge=self.meta.name, model=self.model_id,
            run_id=str(getattr(self.settings, "challenge_run_id", "") or ""),
        )
        logger.info(f"[{self.agent_name}] Codex solver started (thread={self._thread_id})")

    def _validate_challenge_package(self) -> None:
        from pathlib import Path

        has_files = bool(list_distfiles(self.challenge_dir))
        has_remote = bool(self.meta.connection_info or self.meta.environment)
        mode = (self.meta.challenge_mode or "").lower()
        if mode in {"attachment", "hybrid"} and not has_files:
            raise RuntimeError("ChallengeNotReadyError: attachment package is empty")
        if mode == "remote" and not has_remote:
            raise RuntimeError("ChallengeNotReadyError: remote environment is missing")
        if mode in {"", "unknown"} and not has_files and not has_remote:
            raise RuntimeError(
                f"ChallengeNotReadyError: no attachment or environment for {self.meta.name}; "
                f"expected {Path(self.challenge_dir) / 'distfiles'}"
            )

    async def _rpc(self, method: str, params: dict | None = None) -> dict:
        assert self._proc and self._proc.stdin
        msg_id = _next_id()
        msg: dict[str, Any] = {"id": msg_id, "method": method}
        if params:
            msg["params"] = params

        future: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
        self._pending_responses[msg_id] = future

        self._proc.stdin.write((json.dumps(msg) + "\n").encode())
        await self._proc.stdin.drain()
        try:
            return await asyncio.wait_for(future, timeout=300)
        finally:
            self._pending_responses.pop(msg_id, None)

    async def _respond_to_request(self, request_id: int, result: Any) -> None:
        """Send a JSON-RPC response to a server request (e.g. item/tool/call)."""
        assert self._proc and self._proc.stdin
        resp = {"id": request_id, "result": result}
        self._proc.stdin.write((json.dumps(resp) + "\n").encode())
        await self._proc.stdin.drain()

    async def _send_notification(self, method: str, params: dict | None = None) -> None:
        """Send a JSON-RPC notification (no id, no response expected)."""
        assert self._proc and self._proc.stdin
        msg: dict[str, Any] = {"method": method}
        if params:
            msg["params"] = params
        self._proc.stdin.write((json.dumps(msg) + "\n").encode())
        await self._proc.stdin.drain()

    async def _read_loop(self) -> None:
        """Read JSON-RPC messages: responses, notifications, and server requests."""
        assert self._proc and self._proc.stdout
        while True:
            line = await self._proc.stdout.readline()
            if not line:
                self._turn_done.set()
                break
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue

            msg_id = msg.get("id")
            if msg_id is not None and ("result" in msg or "error" in msg):
                future = self._pending_responses.pop(msg_id, None)
                if future and not future.done():
                    if "error" in msg:
                        err = msg["error"]
                        logger.error(f"[{self.agent_name}] RPC error: {err}")
                        future.set_exception(RuntimeError(f"Codex RPC error: {err}"))
                    else:
                        future.set_result(msg)
                continue

            method = msg.get("method", "")
            params = msg.get("params", {})

            # Server request: dynamic tool call
            if method == "item/tool/call" and msg_id is not None:
                await self._handle_tool_call(msg_id, params)

            # Notification: item completed — assistant text arrives here
            elif method == "item/completed":
                item = params.get("item", params)
                if item.get("type") == "agentMessage":
                    text = item.get("text", "")
                    phase = item.get("phase")  # "commentary" | "final_answer" | null
                    if text:
                        self._findings = text[:2000]
                        if phase != "commentary" and text.lstrip()[:1] == "{":
                            try:
                                parsed = json.loads(text)
                                if isinstance(parsed, dict) and "type" in parsed:
                                    self._structured_output = parsed
                            except (json.JSONDecodeError, ValueError):
                                pass

            # Notification: turn completed — signals the turn is done
            elif method == "turn/completed":
                turn = params.get("turn", {})
                status = turn.get("status", "")
                if status == "failed":
                    error = turn.get("error", {})
                    if isinstance(error, dict):
                        # Include all error fields for robust quota classification
                        parts = [error.get("message", "unknown error")]
                        codex_info = error.get("codexErrorInfo", {})
                        if isinstance(codex_info, dict):
                            parts.append(str(codex_info))
                        additional = error.get("additionalDetails")
                        if additional:
                            parts.append(str(additional))
                        error_msg = " | ".join(parts)
                    else:
                        error_msg = str(error)
                    self._turn_error = error_msg
                    logger.error(f"[{self.agent_name}] Turn failed: {error_msg}")
                    self.tracer.event("turn_failed", error=error_msg, step=self._step_count)
                    previous = self._findings.strip()
                    self._findings = (previous[:1950] + " | Turn failed") if previous else f"Turn failed: {error_msg}"
                    self._structured_output = None
                else:
                    self._turn_error = None
                self._turn_done.set()

            # Notification: token usage updated
            # params: {threadId, turnId, tokenUsage: {last: TokenUsageBreakdown, total: TokenUsageBreakdown}}
            elif method == "thread/tokenUsage/updated":
                token_usage = params.get("tokenUsage", {})
                total = token_usage.get("total", {})

                # Proactive compaction at 70% context window (only for small-context models like spark)
                context_window = token_usage.get("modelContextWindow")
                total_tokens = total.get("totalTokens", 0)
                if context_window and context_window < 200_000 and total_tokens > context_window * 0.7 and not self._compact_requested:
                        self._compact_requested = True
                        logger.info(f"[{self.agent_name}] Requesting compaction ({total_tokens}/{context_window} tokens)")
                        try:
                            await self._rpc("thread/compact/start", {"threadId": self._thread_id})
                            self.tracer.event("compact_requested", tokens=total_tokens, window=context_window)
                        except Exception as e:
                            logger.warning(f"[{self.agent_name}] Compaction request failed: {e}")

                if not hasattr(self, "_usage_ledger"):
                    self._usage_ledger = CodexUsage(self.cost_tracker, self.agent_name, self.model_id)
                self._usage_ledger.observe(params)
                agent_usage = self.cost_tracker.by_agent.get(self.agent_name)
                self._cost_usd = agent_usage.cost_usd if agent_usage else 0.0
                self.tracer.usage(
                    total.get("inputTokens", 0),
                    total.get("outputTokens", 0),
                    total.get("cachedInputTokens", 0),
                    self._cost_usd,
                )
                max_cost = float(getattr(self.settings, "solver_max_cost_usd", 0) or 0)
                if max_cost and self._cost_usd >= max_cost:
                    self._budget_exhausted = True
                    self._turn_done.set()

    async def _handle_tool_call(self, request_id: int, params: dict) -> None:
        """Handle item/tool/call server request. Params are DynamicToolCallParams."""
        if getattr(self, "_budget_exhausted", False):
            await self._respond_to_request(request_id, {
                "contentItems": [{"type": "inputText", "text": "Cost budget exhausted; stopping this turn."}],
                "success": False,
            })
            return
        tool_name = params.get("tool", "")
        try:
            args = params.get("arguments", {})
            if isinstance(args, str):
                args = json.loads(args)
        except Exception:
            args = {}

        self._step_count += 1
        max_steps = int(getattr(self.settings, "solver_max_tool_steps_per_attempt", 0) or 0)
        if max_steps and self._step_count - self._attempt_step_start > max_steps:
            self._step_count -= 1
            await self._respond_to_request(request_id, {
                "contentItems": [{"type": "inputText", "text": f"Tool-step budget exhausted at {max_steps} steps."}],
                "success": False,
            })
            return
        self.tracer.tool_call(tool_name, args, self._step_count)

        coordination_tools = {"request_coordinator", "check_coordinator_request", "report_experiment", "report_candidate"}
        with evidence_context(getattr(self.tracer, "evidence_recorder", None), tool_name, self._step_count):
            result = await self._exec_tool(tool_name, args)
        loop_status = None if tool_name in coordination_tools else self.loop_detector.observe(tool_name, args, result)
        if loop_status == "warn" and isinstance(result, str):
            from backend.loop_detect import LOOP_WARNING_MESSAGE
            self.tracer.event("loop_warning", tool=tool_name, step=self._step_count)
            result = f"{result}\n\n{LOOP_WARNING_MESSAGE}"

        # Build content items — handle image tuples from view_image
        if isinstance(result, tuple):
            image_bytes, mime_type = result
            data_url = f"data:{mime_type};base64,{base64.b64encode(image_bytes).decode()}"
            content_items = [{"type": "inputImage", "imageUrl": data_url}]
            self.tracer.tool_result(tool_name, f"image:{mime_type}:{len(image_bytes)}b", self._step_count)
        else:
            result_text = str(result)
            self.tracer.tool_result(tool_name, result_text, self._step_count)

            if tool_name not in coordination_tools and self._step_count % 5 == 0 and self.message_bus:
                from backend.tools.core import do_check_findings
                findings = await do_check_findings(self.message_bus, self.model_spec)
                if findings and "No new findings" not in findings:
                    result_text = f"{result_text}\n\n---\n{findings}"

            content_items = [{"type": "inputText", "text": result_text}]

        await self._respond_to_request(request_id, {
            "contentItems": content_items,
            "success": True,
        })

    async def _exec_tool(self, name: str, args: dict) -> str | tuple[bytes, str]:
        if name in {"search_knowledge", "read_knowledge", "stage_knowledge_script"} and self.knowledge_service:
            try:
                if name == "search_knowledge":
                    result = await (getattr(self, "knowledge_query_budget", None) or self.knowledge_service).search_async(
                        str(args.get("query", "")), category=str(args.get("category", "")),
                        kind=str(args.get("kind", "")), limit=int(args.get("limit", 5)))
                    if getattr(result, "errors", ()) and getattr(self, "tracer", None):
                        self.tracer.event("knowledge_search_error", errors=list(result.errors))
                elif name == "read_knowledge":
                    result = await self.knowledge_service.read_async(
                        str(args.get("document_id", "")), start_line=int(args.get("start_line", 1)),
                        line_count=int(args.get("line_count", 120)), char_offset=int(args.get("char_offset", 0)))
                else:
                    result = await self.knowledge_service.stage_async(
                        self.sandbox, str(args.get("document_id", "")), args.get("extra_document_ids") or [])
                return json.dumps(result, ensure_ascii=False)
            except (ValueError, OSError, RuntimeError, sqlite3.DatabaseError) as exc:
                return f"Knowledge tool failed: {exc}"
        if name == "list_analysis_tools" and self.analysis_gateway:
            workspace = getattr(getattr(self, "sandbox", None), "workspace_dir", "")
            result = await self.analysis_gateway.list_analysis_tools(self.meta.name, workspace_dir=workspace) if workspace else await self.analysis_gateway.list_analysis_tools(self.meta.name)
            return json.dumps(result, ensure_ascii=False, default=str)
        elif name == "analysis_status" and self.analysis_gateway:
            return json.dumps(self.analysis_gateway.analysis_status(self.meta.name), ensure_ascii=False, default=str)
        elif name == "call_analysis_tool" and self.analysis_gateway:
            workspace = getattr(getattr(self, "sandbox", None), "workspace_dir", "")
            result = await self.analysis_gateway.call_analysis_tool(
                self.meta.name,
                args.get("server", ""),
                args.get("tool_name", ""),
                args.get("arguments") or {},
                args.get("file_id", ""),
                **({"workspace_dir": workspace} if workspace else {}),
            )
            return json.dumps(result, ensure_ascii=False, default=str)
        elif name == "bash":
            return await do_bash(self.sandbox, args.get("command", ""), args.get("timeout_seconds", 60))
        elif name == "bash_checked":
            from backend.tools.checked import do_checked_bash

            return await do_checked_bash(
                self.sandbox, args.get("preflight_command", ""), args.get("command", ""),
                args.get("timeout_seconds", 60), args.get("preflight_timeout_seconds", 15),
            )
        elif name == "report_experiment":
            from backend.tools.hypothesis import do_report_experiment

            return await do_report_experiment(
                self.hypothesis_tracker, self.message_bus, self.model_spec, self.role,
                hypothesis_id=args.get("hypothesis_id", ""), claim=args.get("claim", ""),
                test_id=args.get("test_id", ""), outcome=args.get("outcome", ""),
                observation=args.get("observation", ""), scope=args.get("scope", ""),
                notify_coordinator=self.notify_coordinator,
            )
        elif name == "report_candidate":
            from backend.tools.candidate import do_report_candidate

            return await do_report_candidate(
                self.report_candidate, self.notify_coordinator, args.get("flag", ""), args.get("evidence", ""),
            )
        elif name == "read_file":
            return str(await do_read_file(self.sandbox, args.get("path", "")))
        elif name == "write_file":
            return await do_write_file(self.sandbox, args.get("path", ""), args.get("content", ""))
        elif name == "list_files":
            return await do_list_files(self.sandbox, args.get("path", "/challenge/distfiles"))
        elif name == "submit_artifact":
            from backend.tools.core import do_submit_artifact
            return await do_submit_artifact(self.platform, self.sandbox, self.meta.name,
                                            args.get("files", {}), args.get("values", {}), self.no_submit, args.get("uploads", {}))
        elif name == "submit_flag":
            flag = args.get("flag", "")
            if self.no_submit:
                return f'DRY RUN — would submit "{flag}"'
            if self.submit_fn:
                display, is_confirmed = await self.submit_fn(flag)
            else:
                from backend.tools.core import do_submit_flag
                display, is_confirmed = await do_submit_flag(self.platform, self.meta.name, flag)
            if is_confirmed:
                if self._flag and self._flag.strip() != flag.strip():
                    self._evidence = ()
                    self._solution_steps = ()
                    self._exp_paths = ()
                    self._artifact_paths = ()
                    self._exp_run_command = ""
                self._confirmed = True
                self._flag = flag.strip()
                if self.confirmation_fn:
                    self.confirmation_fn(flag.strip())
            return display
        elif name == "interact_challenge":
            interact = getattr(self.platform, "interact_challenge", None)
            if not callable(interact):
                return json.dumps({"status": "unavailable", "message": "Browser interaction is unavailable."})
            result = await interact(self.meta.name, str(args.get("message", "")), role=self.role)
            return json.dumps(result, ensure_ascii=False)
        elif name == "confirm_submission":
            if self.no_submit:
                return "DRY RUN — submission confirmation is disabled because --no-submit is set."
            from backend.tools.core import do_confirm_submission
            flag = args.get("flag", "")
            display, is_confirmed = await do_confirm_submission(
                self.platform,
                self.meta.name,
                flag,
                bool(args.get("accepted", False)),
                args.get("reason", ""),
            )
            if is_confirmed:
                if self._flag and self._flag.strip() != flag.strip():
                    self._evidence = ()
                    self._solution_steps = ()
                    self._exp_paths = ()
                    self._artifact_paths = ()
                    self._exp_run_command = ""
                self._confirmed = True
                self._flag = flag.strip()
                if self.confirmation_fn:
                    self.confirmation_fn(flag.strip())
            return display
        elif name == "web_fetch":
            return await do_web_fetch(args.get("url", ""), args.get("method", "GET"), args.get("body", ""))
        elif name == "webhook_create":
            return await do_webhook_create()
        elif name == "webhook_get_requests":
            return await do_webhook_get_requests(args.get("uuid", ""))
        elif name == "view_image":
            return await do_view_image(self.sandbox, args.get("filename", ""), use_vision=self.use_vision)
        elif name == "notify_coordinator":
            if self.notify_coordinator:
                await self.notify_coordinator(args.get("message", ""))
                return "Message sent to coordinator."
            return "No coordinator connected."
        elif name == "request_coordinator":
            from backend.coordination import call_coordinator

            return await call_coordinator(getattr(self, "request_coordinator", None), args.get("message", ""))
        elif name == "check_coordinator_request":
            from backend.coordination import check_coordinator

            return await check_coordinator(getattr(self, "check_coordinator_request", None), args.get("request_id", ""))
        return f"Unknown tool: {name}"

    async def run_until_done_or_gave_up(self) -> SolverResult:
        if not self._proc:
            await self.start()
        assert self._thread_id
        if getattr(self, "knowledge_query_budget", None):
            self.knowledge_query_budget.reset()
        self._findings = ""
        if not self._confirmed:
            self._flag = None
            self._evidence = ()
            self._solution_steps = ()
            self._exp_paths = ()
            self._artifact_paths = ()
            self._exp_run_command = ""

        t0 = time.monotonic()
        self._attempt_step_start = self._step_count
        if self._bump_insights:
            prompt_text = (
                "Your previous attempt did not find the flag. "
                f"Insights from other agents:\n\n{self._bump_insights}\n\n"
                "Try a different approach."
            )
            self._bump_insights = None
        elif self._step_count == 0:
            prompt_text = "Solve this CTF challenge."
        else:
            prompt_text = "Continue solving. Try a different approach."

        try:
            self._turn_done.clear()
            max_cost = float(getattr(self.settings, "solver_max_cost_usd", 0) or 0)
            if max_cost and self._cost_usd >= max_cost:
                self._findings = "Cost budget exhausted"
                return self._result(BUDGET_EXHAUSTED)
            self._budget_exhausted = False
            self._structured_output = None
            self._turn_error = None
            self.tracer.event("model_request", step=self._step_count)
            await self._rpc("turn/start", {
                "threadId": self._thread_id,
                "input": [{"type": "text", "text": prompt_text}],
                "outputSchema": solver_output_json_schema(),
            })

            timeout_s = int(getattr(self.settings, "solver_attempt_timeout_seconds", 0) or 0)
            if timeout_s:
                await asyncio.wait_for(self._turn_done.wait(), timeout=timeout_s)
            else:
                await self._turn_done.wait()

            if self._budget_exhausted and not self._confirmed:
                self._findings = "Cost budget exhausted"
                return self._result(BUDGET_EXHAUSTED)

            duration = time.monotonic() - t0
            self.tracer.event("turn_complete", duration=round(duration, 1), steps=self._step_count)

            turn_error, structured_output = self._completed_turn_state()
            if turn_error:
                err = turn_error.lower()
                # Context overflow is terminal — don't fallback, just error
                if "context_length" in err or "context window" in err:
                    return self._result(ERROR)
                if any(k in err for k in ("quota", "rate", "capacity", "usage")):
                    return self._result(QUOTA_ERROR)
                return self._result(ERROR)

            if structured_output and structured_output.get("type") in {"flag_found", "candidate_found"}:
                proposed_flag = str(structured_output.get("flag") or "")
                same_flag = not self._confirmed or proposed_flag.strip() == (self._flag or "").strip()
                if same_flag:
                    if not self._confirmed:
                        self._flag = proposed_flag
                    self._findings = f"Flag found via {structured_output.get('method', '?')}: {self._flag}"
                    evidence = structured_output.get("evidence") or []
                    steps = structured_output.get("solution_steps") or []
                    paths = structured_output.get("exp_paths") or []
                    self._evidence = tuple(str(item)[:1000] for item in evidence[:20]) if isinstance(evidence, list) else ()
                    self._solution_steps = tuple(str(item)[:2000] for item in steps[:30]) if isinstance(steps, list) else ()
                    self._exp_paths = tuple(str(item) for item in paths[:12]) if isinstance(paths, list) else ()
                    artifacts = structured_output.get("artifact_paths") or []
                    self._artifact_paths = tuple(str(item) for item in artifacts[:12]) if isinstance(artifacts, list) else ()
                    self._exp_run_command = str(structured_output.get("exp_run_command") or "")[:1000]
                    if self._evidence:
                        self._findings += " | Evidence: " + " ; ".join(self._evidence[:5])
                else:
                    self._findings = f"Platform confirmed exact flag: {self._flag}; solver returned a different flag"
                    self._evidence = ()
                    self._solution_steps = ()
                    self._exp_paths = ()
                    self._artifact_paths = ()
                    self._exp_run_command = ""
            elif structured_output and structured_output.get("type") in {"blocked", "needs_input"}:
                self._findings = structured_output.get("message") or structured_output.get("reason", "solver is blocked")
                self.tracer.event(
                    "blocked",
                    reason=structured_output.get("reason", ""),
                    required=structured_output.get("required", []),
                )
                if not self._confirmed:
                    return self._result(
                        BLOCKED if structured_output.get("type") == "blocked" else NEEDS_INPUT
                    )
            elif structured_output and structured_output.get("type") == "gave_up":
                self._findings = str(structured_output.get("findings_summary") or "")[:2000]

            if self._confirmed and self._flag:
                return self._result(FLAG_FOUND)
            if self._flag:
                return self._result(CANDIDATE_FOUND)
            return self._result(GAVE_UP)

        except asyncio.CancelledError:
            return self._result(CANCELLED)
        except TimeoutError:
            previous = self._findings.strip()
            self._findings = (previous[:1950] + " | Solver attempt timed out") if previous else "Solver attempt timed out"
            if self._reader_task:
                self._reader_task.cancel()
                self._reader_task = None
            if self._proc:
                try:
                    self._proc.terminate()
                    await asyncio.wait_for(self._proc.wait(), timeout=5)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
                self._proc = None
            self._thread_id = None
            return self._result(TIMED_OUT)
        except Exception as e:
            error_str = str(e)
            logger.error(f"[{self.agent_name}] Error: {e}", exc_info=True)
            previous = self._findings.strip()
            self._findings = (previous[:1950] + " | Solver error") if previous else f"Error: {e}"
            self.tracer.event("error", error=error_str)
            if "quota" in error_str.lower() or "rate" in error_str.lower():
                return self._result(QUOTA_ERROR)
            return self._result(ERROR)

    def _completed_turn_state(self) -> tuple[str | None, dict[str, Any] | None]:
        """Read state updated asynchronously by the app-server reader task."""
        return self._turn_error, self._structured_output

    def bump(self, insights: str) -> None:
        self._bump_insights = insights
        self.loop_detector.reset()
        self.tracer.event("bump", insights_chars=len(insights))

    def _result(self, status: str) -> SolverResult:
        if self._confirmed and self._flag:
            status = FLAG_FOUND
        self.tracer.event(
            "finish", status=status, flag=self._flag, confirmed=self._confirmed,
            run_id=str(getattr(self.settings, "challenge_run_id", "") or ""),
            evidence_logs=[self.tracer.evidence_log_path] if getattr(self.tracer, "evidence_log_path", "") else [],
            artifact_paths=list(getattr(self, "_artifact_paths", ())),
        )
        return SolverResult(
            flag=self._flag, status=status,
            findings_summary=self._findings[:2000],
            step_count=self._step_count,
            cost_usd=self._cost_usd, log_path=self.tracer.path,
            evidence=self._evidence,
            role=self.role,
            total_cost_usd=self._cost_usd,
            solution_steps=self._solution_steps,
            exp_paths=self._exp_paths,
            exp_run_command=self._exp_run_command,
            model_spec=self.model_spec,
            artifact_paths=getattr(self, "_artifact_paths", ()),
            evidence_logs=(self.tracer.evidence_log_path,) if getattr(self.tracer, "evidence_log_path", "") else (),
        )

    async def stop(self) -> None:
        self.tracer.event("stop", step_count=self._step_count)
        self.tracer.close()
        if self._reader_task:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
        if self._proc:
            try:
                self._proc.terminate()
                await asyncio.wait_for(self._proc.wait(), timeout=5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        if self.sandbox:
            await self.sandbox.stop()

    def detach_sandbox(self) -> DockerSandbox | None:
        sandbox = self.sandbox
        self.sandbox = None
        return sandbox
