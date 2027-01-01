"""Unified Docker Challenge Solver — powered by `UnifiedAgentRuntime` + `LLMBrainClient`.

Shares the exact same context compaction, spill-to-disk, loop detection, static KV prefix cache,
and unified `BrainConfig` transport as the CTCO UI & background coordinators.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

import httpx

from backend.config import Settings
from backend.cost_tracker import CostTracker
from backend.deps import SolverDeps
from backend.loop_detect import LoopDetector
from backend.models import model_id_from_spec, provider_from_spec, supports_vision
from backend.prompts import ChallengeMeta, build_prompt, list_distfiles
from backend.runtime import (
    AgentHooks,
    UnifiedAgentRuntime,
    UnifiedRunResult,
    brain_config_from_model_spec,
    sanitize_messages,
)
from backend.sandbox import DockerSandbox
from backend.skills_catalog import extract_stuck_keywords, load_skill_playbook
from backend.solver_base import (
    BLOCKED,
    BUDGET_EXHAUSTED,
    CANCELLED,
    CANDIDATE_FOUND,
    CORRECT_MARKERS,
    ERROR,
    FLAG_FOUND,
    GAVE_UP,
    NEEDS_INPUT,
    PROVIDER_UNAVAILABLE,
    QUOTA_ERROR,
    TIMED_OUT,
    SolverResult,
    extract_structured_output,
    is_provider_unavailable,
    is_quota_error,
    validate_challenge_package,
)
from backend.tools.core import (
    do_bash,
    do_check_findings,
    do_confirm_submission,
    do_list_files,
    do_patch_file,
    do_pty_close,
    do_pty_read,
    do_pty_start,
    do_pty_write,
    do_read_file,
    do_submit_artifact,
    do_submit_flag,
    do_view_image,
    do_web_fetch,
    do_webhook_create,
    do_webhook_get_requests,
    do_write_file,
)
from backend.tracing import SolverTracer
from backend.web.llm_brain import BrainConfig, LLMBrainClient
from backend.web.store import WebUIStore
from backend.writeup_evidence import evidence_context

logger = logging.getLogger(__name__)

_COORDINATION_TOOLS = frozenset({
    "request_coordinator",
    "check_coordinator_request",
    "report_experiment",
    "report_candidate",
    "verify_candidate",
    "assign_experiment",
    "check_findings",
})

_UNIFIED_SOLVER_COMPLETION_ADDENDUM = """

## Structured Attempt Completion & Workspace Tools
- **Local edits**: Use `patch_file(path, old_text, new_text)` for surgical edits to scripts in `/challenge/workspace/` instead of rewriting files via `bash(python3 -c "...replace...")`.
- **Large outputs & files**: Oversized `bash` outputs automatically spill to `/challenge/workspace/.tool_outputs/`; inspect them with `read_file(path, start_line=..., end_line=...)`.
- **Interactive debugging**: Use `pty_start` / `pty_write` / `pty_read` / `pty_close` (tmux) for `gdb`, interactive `nc`, or stateful REPLs.
- **On-demand guidance**: Call `load_ctf_skill(domain)` for domain checklists and `search_analysis_tools(query)` when MCP servers (IDA/JADX/Kali/REA) are attached.
- **Candidate verification (`verify_candidate`)**: Pass `data_flow=[{"name": "...", "source": "...", "location": "...", "status": "observed"}]` directly inline (or `data_flow_path` to a JSON file in `/challenge/workspace/`), together with `role="delivery"`, `kind="local"` (or `"independent"`), and a real `command` that exits 0 and prints the exact candidate flag.
- **Completion (`finish_attempt`)**: When done (confirmed flag, verified candidate, blocked, or wrapping up with concrete findings), call `finish_attempt(...)` with structured fields (`outcome`, `flag`, `method`, `evidence`, `solution_steps`, `exp_paths`, `exp_run_command`, `artifact_paths`, `findings_summary`).
"""


def _build_unified_solver_tool_schemas(deps: SolverDeps) -> list[dict[str, Any]]:
    """Build OpenAI/Anthropic/Gemini-agnostic tool schemas for the unified solver."""
    schemas: list[dict[str, Any]] = [
        {
            "name": "bash",
            "description": "Execute a bash command inside the sandboxed Docker container (/challenge/distfiles read-only, /challenge/workspace writable). Large outputs automatically spill to disk.",
            "parameters": {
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
            "description": "Run a self-test preflight command first, then run the main command only if preflight exits 0.",
            "parameters": {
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
            "name": "read_file",
            "description": "Read a file inside the container; optionally specify 1-indexed start_line and end_line for large files or spilled outputs.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                },
                "required": ["path"],
            },
        },
        {
            "name": "write_file",
            "description": "Write a full text file inside /challenge/workspace/.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
        {
            "name": "patch_file",
            "description": "Apply a precise local text replacement inside a container file without rewriting the whole file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_text": {"type": "string"},
                    "new_text": {"type": "string"},
                    "replace_all": {"type": "boolean", "default": False},
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
        {
            "name": "list_files",
            "description": "List files in a directory inside the container (default /challenge/distfiles).",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "default": "/challenge/distfiles"}},
            },
        },
        {
            "name": "pty_start",
            "description": "Start a persistent interactive tmux session in /challenge/workspace (ideal for gdb, interactive nc, REPL).",
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "command": {"type": "string", "default": "bash"},
                },
                "required": ["session_id"],
            },
        },
        {
            "name": "pty_write",
            "description": "Send input text to an active PTY session and return the updated terminal pane.",
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "input_text": {"type": "string"},
                    "press_enter": {"type": "boolean", "default": True},
                    "wait_seconds": {"type": "number", "default": 0.5},
                },
                "required": ["session_id", "input_text"],
            },
        },
        {
            "name": "pty_read",
            "description": "Read recent output lines from a running PTY session.",
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "tail_lines": {"type": "integer", "default": 150},
                },
                "required": ["session_id"],
            },
        },
        {
            "name": "pty_close",
            "description": "Close an active persistent PTY session.",
            "parameters": {
                "type": "object",
                "properties": {"session_id": {"type": "string"}},
                "required": ["session_id"],
            },
        },
        {
            "name": "load_ctf_skill",
            "description": "Load a concise domain analysis playbook on demand (web, pwn, reverse, crypto, forensics, misc, mobile).",
            "parameters": {
                "type": "object",
                "properties": {"domain": {"type": "string"}},
                "required": ["domain"],
            },
        },
        {
            "name": "submit_flag",
            "description": "Submit a verified flag candidate through the platform adapter.",
            "parameters": {
                "type": "object",
                "properties": {"flag": {"type": "string"}},
                "required": ["flag"],
            },
        },
        {
            "name": "submit_artifact",
            "description": "Submit named text fields/files from /challenge/workspace using the platform workflow.",
            "parameters": {
                "type": "object",
                "properties": {
                    "files": {"type": "object", "additionalProperties": {"type": "string"}},
                    "values": {"type": "object", "additionalProperties": {"type": "string"}},
                    "uploads": {"type": "object", "additionalProperties": {"type": "string"}},
                },
                "required": ["files", "values"],
            },
        },
        {
            "name": "confirm_submission",
            "description": "Record a submission confirmation verdict from visible platform evidence.",
            "parameters": {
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
            "name": "report_experiment",
            "description": "Record a scoped hypothesis test result on the swarm message bus.",
            "parameters": {
                "type": "object",
                "properties": {
                    "hypothesis_id": {"type": "string"},
                    "claim": {"type": "string"},
                    "test_id": {"type": "string"},
                    "outcome": {
                        "type": "string",
                        "enum": [
                            "progress",
                            "no_new_evidence",
                            "candidate_rejected",
                            "hypothesis_contradicted",
                        ],
                    },
                    "observation": {"type": "string"},
                    "scope": {"type": "string"},
                },
                "required": ["hypothesis_id", "claim", "test_id", "outcome", "observation", "scope"],
            },
        },
        {
            "name": "report_candidate",
            "description": "Report an unverified flag candidate and its observed evidence.",
            "parameters": {
                "type": "object",
                "properties": {
                    "flag": {"type": "string"},
                    "evidence": {"type": "string", "default": ""},
                },
                "required": ["flag"],
            },
        },
        {
            "name": "verify_candidate",
            "description": (
                "Run the runtime-owned end-to-end verifier on a candidate flag. "
                "Requires role='delivery', kind='local' or 'independent', a non-trivial command that exits 0 and outputs the exact flag, "
                "and either inline data_flow (preferred, saves a write_file step) or data_flow_path pointing to a JSON array where every item has exact keys: "
                "[{\"name\": \"<step>\", \"source\": \"<observed source>\", \"location\": \"<url or file>\", \"status\": \"observed\"}]."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "flag": {"type": "string", "description": "Exact candidate flag string to verify."},
                    "data_flow": {
                        "type": "array",
                        "description": (
                            "Preferred: inline JSON array of observed derivation steps (eliminates writing a separate file). "
                            "Every item MUST have non-empty strings name, source, location, and status='observed'."
                        ),
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "source": {"type": "string"},
                                "location": {"type": "string"},
                                "status": {"type": "string", "enum": ["observed"]},
                            },
                            "required": ["name", "source", "location", "status"],
                        },
                    },
                    "data_flow_path": {
                        "type": "string",
                        "description": (
                            "Optional if data_flow is provided inline: absolute container path (e.g. /challenge/workspace/data_flow.json) "
                            "to a JSON array of observed step objects."
                        ),
                    },
                    "command": {"type": "string", "description": "Real exploit/repro command that exits 0 and prints the exact flag (never plain echo)."},
                    "role": {"type": "string", "enum": ["delivery", "intermediate", "structural"], "default": "delivery"},
                    "verifier_name": {"type": "string", "default": "end-to-end"},
                    "kind": {"type": "string", "enum": ["local", "independent"], "default": "local"},
                    "timeout_seconds": {"type": "integer", "default": 120},
                },
                "required": ["flag", "command"],
            },
        },
        {
            "name": "assign_experiment",
            "description": "Send a distinguishing experiment to a specific active sibling solver (strategy role).",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_agent_id": {"type": "string"},
                    "experiment": {"type": "string"},
                },
                "required": ["target_agent_id", "experiment"],
            },
        },
        {
            "name": "check_findings",
            "description": "Check unread findings posted by sibling solvers working on this challenge.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "notify_coordinator",
            "description": "Send a strategic note to the competition coordinator.",
            "parameters": {
                "type": "object",
                "properties": {"message": {"type": "string"}},
                "required": ["message"],
            },
        },
        {
            "name": "request_coordinator",
            "description": "Request a concrete action from the coordinator and wait for a reply.",
            "parameters": {
                "type": "object",
                "properties": {"message": {"type": "string"}},
                "required": ["message"],
            },
        },
        {
            "name": "check_coordinator_request",
            "description": "Check status of a prior coordinator request.",
            "parameters": {
                "type": "object",
                "properties": {"request_id": {"type": "string", "default": ""}},
            },
        },
        {
            "name": "web_fetch",
            "description": "Fetch an external HTTP/HTTPS URL from the host.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "method": {"type": "string", "default": "GET"},
                    "body": {"type": "string", "default": ""},
                },
                "required": ["url"],
            },
        },
        {
            "name": "webhook_create",
            "description": "Create a webhook.site callback URL for out-of-band verification.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "webhook_get_requests",
            "description": "Retrieve requests received by a webhook.site token.",
            "parameters": {
                "type": "object",
                "properties": {"uuid": {"type": "string"}},
                "required": ["uuid"],
            },
        },
        {
            "name": "finish_attempt",
            "description": "Conclude this solver attempt with structured outcome, flag/candidate, evidence, exp script paths, or findings.",
            "parameters": {
                "type": "object",
                "properties": {
                    "outcome": {
                        "type": "string",
                        "enum": ["flag_found", "candidate_found", "blocked", "needs_input", "gave_up"],
                    },
                    "flag": {"type": "string", "default": ""},
                    "method": {"type": "string", "default": ""},
                    "evidence": {"type": "array", "items": {"type": "string"}},
                    "solution_steps": {"type": "array", "items": {"type": "string"}},
                    "exp_paths": {"type": "array", "items": {"type": "string"}},
                    "exp_run_command": {"type": "string", "default": ""},
                    "artifact_paths": {"type": "array", "items": {"type": "string"}},
                    "findings_summary": {"type": "string", "default": ""},
                    "reason": {"type": "string", "default": ""},
                    "message": {"type": "string", "default": ""},
                    "required": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["outcome"],
            },
        },
    ]

    if callable(getattr(getattr(deps, "platform", None), "interact_challenge", None)):
        schemas.append(
            {
                "name": "interact_challenge",
                "description": "Interact with the challenge's recorded platform page workflow.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "message": {"type": "string", "default": ""},
                        "values": {"type": "object", "additionalProperties": {"type": "string"}},
                        "files": {"type": "object", "additionalProperties": {"type": "string"}},
                    },
                },
            }
        )
    if deps.use_vision:
        schemas.append(
            {
                "name": "view_image",
                "description": "Visually inspect an image file in /challenge/distfiles/ or /challenge/workspace/.",
                "parameters": {
                    "type": "object",
                    "properties": {"filename": {"type": "string"}},
                    "required": ["filename"],
                },
            }
        )
    if deps.analysis_gateway is not None:
        schemas.extend(
            [
                {
                    "name": "list_analysis_tools",
                    "description": "List available IDA/JADX/Kali/REA MCP analysis servers and file IDs.",
                    "parameters": {"type": "object", "properties": {}},
                },
                {
                    "name": "search_analysis_tools",
                    "description": "Search available MCP analysis tools by keyword (deferred schema discovery to save context).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                            "server": {"type": "string", "default": ""},
                            "limit": {"type": "integer", "default": 12},
                        },
                        "required": ["query"],
                    },
                },
                {
                    "name": "call_analysis_tool",
                    "description": "Invoke a discovered IDA/JADX/Kali/REA MCP analysis tool.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "server": {"type": "string"},
                            "tool_name": {"type": "string"},
                            "arguments": {"type": "object"},
                            "file_id": {"type": "string", "default": ""},
                        },
                        "required": ["server", "tool_name"],
                    },
                },
                {
                    "name": "analysis_status",
                    "description": "Check MCP connection and per-file analysis readiness.",
                    "parameters": {"type": "object", "properties": {}},
                },
            ]
        )
    if getattr(deps, "knowledge_service", None) is not None:
        schemas.extend(
            [
                {
                    "name": "search_knowledge",
                    "description": "Search offline CTF articles, writeups, scripts, and solving memory.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                            "category": {"type": "string", "default": ""},
                            "kind": {"type": "string", "default": ""},
                            "limit": {"type": "integer", "default": 5},
                        },
                        "required": ["query"],
                    },
                },
                {
                    "name": "read_knowledge",
                    "description": "Read source lines of a knowledge document by ID.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "document_id": {"type": "string"},
                            "start_line": {"type": "integer", "default": 1},
                            "line_count": {"type": "integer", "default": 120},
                            "char_offset": {"type": "integer", "default": 0},
                        },
                        "required": ["document_id"],
                    },
                },
                {
                    "name": "stage_knowledge_script",
                    "description": "Copy a knowledge script into /challenge/workspace without executing it.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "document_id": {"type": "string"},
                            "extra_document_ids": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["document_id"],
                    },
                },
            ]
        )
    return schemas


class UnifiedSolver:
    """Single Docker challenge solver running on the unified CTCO Agent Runtime."""

    def __init__(
        self,
        model_spec: str,
        challenge_dir: str,
        meta: ChallengeMeta,
        platform: Any,
        cost_tracker: CostTracker,
        settings: Settings,
        cancel_event: asyncio.Event | None = None,
        sandbox: DockerSandbox | None = None,
        owns_sandbox: bool | None = None,
        knowledge_context: str = "",
        knowledge_service: Any | None = None,
        analysis_gateway: Any | None = None,
        *,
        brain_override: BrainConfig | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        store: WebUIStore | None = None,
    ) -> None:
        self.model_spec = model_spec
        self.agent_id = model_spec
        self.model_id = model_id_from_spec(model_spec)
        self.challenge_dir = challenge_dir
        self.meta = meta
        self.platform = platform
        self.cost_tracker = cost_tracker
        self.settings = settings
        self.knowledge_context = knowledge_context
        self.knowledge_service = knowledge_service
        from backend.knowledge_service import KnowledgeQueryBudget

        self.knowledge_query_budget = KnowledgeQueryBudget(knowledge_service) if knowledge_service else None
        self.analysis_gateway = analysis_gateway
        self.role = ""
        self.agent_roster = ""
        self.assigned_hypothesis = ""
        self.cancel_event = cancel_event or asyncio.Event()
        self._owns_sandbox = owns_sandbox if owns_sandbox is not None else (sandbox is None)
        self._brain_override = brain_override
        self._transport = transport
        self._store = store

        self.sandbox: DockerSandbox | None = sandbox or DockerSandbox(
            image=getattr(settings, "sandbox_image", "ctf-sandbox"),
            challenge_dir=challenge_dir,
            memory_limit=getattr(settings, "container_memory_limit", "16g"),
            run_id=str(getattr(settings, "challenge_run_id", "") or ""),
        )
        self.use_vision = supports_vision(model_spec)
        self.deps = SolverDeps(
            sandbox=self.sandbox,
            platform=platform,
            challenge_dir=challenge_dir,
            challenge_name=meta.name,
            workspace_dir="",
            use_vision=self.use_vision,
            cost_tracker=cost_tracker,
            analysis_gateway=analysis_gateway,
            knowledge_service=knowledge_service,
            knowledge_query_budget=self.knowledge_query_budget,
        )
        self.loop_detector = LoopDetector(window=12, warn_threshold=3)
        self.run_id = str(getattr(settings, "challenge_run_id", "") or "")
        self.tracer = SolverTracer(
            meta.name,
            self.model_id,
            challenge_dir=challenge_dir,
            run_id=self.run_id,
        )
        self.tracer.knowledge_snapshots = {
            "external": knowledge_service.external.snapshot_id if knowledge_service else "",
            "local": knowledge_service.local.snapshot_id if knowledge_service else "",
        }
        self.deps.knowledge_tracer = self.tracer
        self.agent_name = f"{meta.name}/{self.model_id}"

        self._system_prompt = ""
        self._messages: list[dict[str, Any]] = []
        self._pending_bump_insights: str | None = None
        self._step_count = 0
        self._started = False
        self._brain_cfg: BrainConfig | None = None
        self._runtime: UnifiedAgentRuntime | None = None
        self._tool_schemas: list[dict[str, Any]] = []
        self._finish_payload: dict[str, Any] | None = None
        self._pending_images: list[dict[str, Any]] = []
        self._event_log_path: Path | None = (
            Path(".runtime") / "solver_events" / f"{self.run_id}.jsonl" if self.run_id else None
        )
        self._guidance_inbox_path: Path | None = (
            Path(".runtime") / "solver_guidance" / f"{self.run_id}.jsonl" if self.run_id else None
        )
        self._live_transcript_path: Path | None = None
        self._guidance_offset: int = 0
        self._consecutive_loop_warns: int = 0
        self._consecutive_infra_errors: int = 0
        self._consecutive_verify_fails: int = 0
        self._last_alert_step: int = -100
        self._last_stalled_alert_step: int = 0
        self._attempt_started_monotonic: float = time.monotonic()
        self._escalation_alert_sent: bool = False

        self._flag: str | None = None
        self._confirmed = False
        self._findings = ""
        self._evidence: tuple[str, ...] = ()
        self._solution_steps: tuple[str, ...] = ()
        self._exp_paths: tuple[str, ...] = ()
        self._artifact_paths: tuple[str, ...] = ()
        self._exp_run_command = ""

    def _emit_ui_event(self, kind: str, data: dict[str, Any]) -> None:
        """Append structured solver telemetry for UI live card rendering."""
        if self._event_log_path is None:
            return
        try:
            self._event_log_path.parent.mkdir(parents=True, exist_ok=True)
            rec = {
                "ts": time.time(),
                "run_id": self.run_id,
                "challenge": self.meta.name,
                "agent": self.agent_id,
                "model": self.model_id,
                "event": kind,
                "data": data,
            }
            with self._event_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _append_live_transcript(
        self,
        *,
        step: int,
        tool: str,
        args: dict[str, Any],
        result: str,
    ) -> None:
        """Persist per-step structured tool calls & outputs immediately for mid-run Coordinator inspection."""
        if self._live_transcript_path is None:
            return
        try:
            self._live_transcript_path.parent.mkdir(parents=True, exist_ok=True)
            rec = {
                "ts": time.time(),
                "run_id": self.run_id,
                "challenge": self.meta.name,
                "agent": self.agent_id,
                "model": self.model_id,
                "step": step,
                "role": "tool",
                "tool": tool,
                "args": args,
                "content": result[:6000],
            }
            with self._live_transcript_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass

    def _guidance_matches_solver(self, rec: dict[str, Any]) -> bool:
        """Check whether a guidance inbox record applies to this specific challenge and solver instance."""
        target_ch = str(rec.get("challenge") or "").strip().replace("\\", "/").strip("/")
        if target_ch and target_ch.lower() not in {"*", "all"}:
            target_ch_low = target_ch.lower()
            target_ch_leaf = Path(target_ch).name.lower()
            ch_dir_norm = str(self.challenge_dir or "").replace("\\", "/").strip("/")
            ch_candidates = {
                str(self.meta.name or "").strip().lower(),
                Path(ch_dir_norm).name.lower() if ch_dir_norm else "",
                ch_dir_norm.lower(),
            }
            ch_candidates.discard("")
            if target_ch_low not in ch_candidates and target_ch_leaf not in ch_candidates:
                return False

        target_ag = str(rec.get("target_agent") or rec.get("agent") or "").strip()
        if target_ag and target_ag.lower() not in {"*", "all"}:
            target_ag_low = target_ag.lower()
            ag_candidates = {
                str(self.agent_id or "").strip().lower(),
                str(self.model_spec or "").strip().lower(),
                str(self.model_id or "").strip().lower(),
                str(self.agent_name or "").strip().lower(),
                str(self.role or "").strip().lower(),
            }
            ag_candidates.discard("")
            matched_agent = target_ag_low in ag_candidates
            if not matched_agent and target_ag_low.startswith("#"):
                matched_agent = str(self.agent_id or "").strip().lower().endswith(target_ag_low)
            if not matched_agent:
                return False

        return True

    def _drain_coordinator_guidance(self) -> list[dict[str, Any]]:
        """Read any new mid-run guidance messages appended by the Coordinator or operator UI."""
        if self._guidance_inbox_path is None or not self._guidance_inbox_path.is_file():
            return []
        items: list[dict[str, Any]] = []
        try:
            with self._guidance_inbox_path.open("rb") as fh:
                fh.seek(self._guidance_offset)
                raw = fh.read()
                if not raw:
                    return []
                self._guidance_offset += len(raw)
            for ln in raw.decode("utf-8", errors="replace").splitlines():
                ln_s = ln.strip()
                if not ln_s:
                    continue
                try:
                    parsed = json.loads(ln_s)
                    if (
                        isinstance(parsed, dict)
                        and str(parsed.get("message") or "").strip()
                        and self._guidance_matches_solver(parsed)
                    ):
                        items.append(parsed)
                except json.JSONDecodeError:
                    continue
        except OSError:
            pass
        return items

    def _maybe_emit_solver_alert(self, tool_name: str, out_text: str, is_loop: bool) -> None:
        """Detect off-track loops, target 502/timeout failures, or prolonged stalls and alert Coordinator."""
        if self._flag or self._confirmed:
            return
        step = self._step_count
        low = out_text.lower()

        if is_loop:
            self._consecutive_loop_warns += 1
        else:
            self._consecutive_loop_warns = 0

        is_infra_err = any(
            tok in low
            for tok in (
                "502 bad gateway",
                "503 service unavailable",
                "connection refused",
                "failed to connect",
                "could not resolve host",
                "curl: (7)",
                "curl: (28)",
                "curl: (52)",
                "curl: (56)",
            )
        )
        if is_infra_err:
            self._consecutive_infra_errors += 1
        else:
            self._consecutive_infra_errors = 0

        if tool_name == "verify_candidate" and ("failed" in low or "error" in low or "rejected" in low):
            self._consecutive_verify_fails += 1
        elif tool_name == "verify_candidate":
            self._consecutive_verify_fails = 0

        elapsed_s = time.monotonic() - self._attempt_started_monotonic
        reason = ""
        severity = "warn"
        suggest_escalate = False

        if self._consecutive_infra_errors >= 4 and step - self._last_alert_step >= 6:
            reason = f"连续 {self._consecutive_infra_errors} 步遇到靶机不可达/502/超时，可能需要检查或重启靶机实例"
            severity = "high"
        elif self._consecutive_verify_fails >= 2 and step - self._last_alert_step >= 4:
            reason = f"连续 {self._consecutive_verify_fails} 次 verify_candidate 失败，请核对复现脚本或 data_flow.json 格式"
            severity = "high"
        elif self._consecutive_loop_warns >= 2 and step - self._last_alert_step >= 6:
            reason = f"连续 {self._consecutive_loop_warns} 次触发重复探测循环（可能方向跑偏），建议读取日志并注入纠偏指导"
            severity = "high"
            suggest_escalate = step >= 20 or elapsed_s >= 180
        elif (
            not self._escalation_alert_sent
            and (step >= 30 or elapsed_s >= 240)
            and step - self._last_stalled_alert_step >= 20
        ):
            self._escalation_alert_sent = True
            self._last_stalled_alert_step = step
            reason = (
                f"已连续攻关 {step} 步（约 {int(elapsed_s)} 秒）仍未取得 Flag，已达长时未解阈值："
                "建议先进入【规划审阅】复盘已有线索与排除项，再决定通过 `guide_solve_job` 纠偏或升级为【难题多路攻坚（多模型 Swarm Race）】！"
            )
            severity = "escalate"
            suggest_escalate = True

        if reason:
            self._last_alert_step = step
            self._emit_ui_event(
                "solver_alert",
                {
                    "step": step,
                    "elapsed_sec": round(elapsed_s, 1),
                    "severity": severity,
                    "tool": tool_name,
                    "suggest_escalate": suggest_escalate,
                    "reason": reason,
                    "last_output_snippet": out_text[:280],
                },
            )

    def _validate_challenge_package(self) -> None:
        validate_challenge_package(self.challenge_dir, self.meta)

    async def start(self) -> None:
        """Start the Docker sandbox and initialize the UnifiedAgentRuntime."""
        self._validate_challenge_package()
        assert self.sandbox is not None
        if not getattr(self.sandbox, "_container", None):
            await self.sandbox.start()
        self.deps.workspace_dir = self.sandbox.workspace_dir

        arch_result = await self.sandbox.exec("uname -m", timeout_s=10)
        container_arch = arch_result.stdout.strip() or "unknown"
        ghidra_result = await self.sandbox.exec(
            "command -v ghidra-headless >/dev/null && test -f /opt/ghidra/support/analyzeHeadless",
            timeout_s=10,
        )

        distfile_names = list_distfiles(self.challenge_dir)
        base_prompt = build_prompt(
            self.meta,
            distfile_names,
            container_arch=container_arch,
            knowledge_context=self.knowledge_context,
            role=self.role,
            agent_roster=self.agent_roster,
            has_analysis_tools=self.analysis_gateway is not None,
            has_ghidra=ghidra_result.exit_code == 0,
            has_coordinator=self.deps.request_coordinator is not None,
        )
        self._system_prompt = base_prompt + _UNIFIED_SOLVER_COMPLETION_ADDENDUM
        self._tool_schemas = _build_unified_solver_tool_schemas(self.deps)

        store = self._store
        if store is None and self._brain_override is None:
            try:
                store = WebUIStore()
            except Exception:
                store = None
        self._brain_cfg = self._brain_override or brain_config_from_model_spec(
            self.model_spec, self.settings, store=store
        )
        brain = LLMBrainClient(self._brain_cfg, transport=self._transport)
        ws_spill = (
            Path(self.deps.workspace_dir) / ".tool_outputs"
            if self.deps.workspace_dir
            else Path(".runtime") / "tool_outputs"
        )
        spill_prefix = "/challenge/workspace/.tool_outputs" if self.deps.workspace_dir else ".runtime/tool_outputs"
        safe_run_tag = re.sub(r"[^A-Za-z0-9._-]+", "_", self.run_id or self.meta.name).strip("_") or "run"
        safe_agent_tag = (
            re.sub(r"[^A-Za-z0-9._-]+", "_", self.agent_id or self.model_id).strip("_") or "model"
        )
        archive_file = Path(".runtime") / "transcripts" / f"solver_{safe_run_tag}_{safe_agent_tag}.jsonl"
        self._live_transcript_path = (
            Path(".runtime") / "transcripts" / f"live_{safe_run_tag}_{safe_agent_tag}.jsonl"
            if self.run_id
            else None
        )

        async def _post_tool_hook(
            name: str,
            _args: dict[str, Any],
            _raw: Any,
            formatted: str,
            is_loop: bool,
        ) -> str:
            out = formatted
            # Inject sibling swarm findings automatically
            if name not in _COORDINATION_TOOLS and self.deps.message_bus:
                findings_text = await do_check_findings(
                    self.deps.message_bus,
                    getattr(self.deps, "agent_id", "") or self.deps.model_spec,
                )
                if findings_text and "No new findings" not in findings_text:
                    out = f"{out}\n\n---\n{findings_text}"
                    self.tracer.event("findings_injected", step=self._step_count)
            # Auto-RAG on Stuck: query offline knowledge when loop detector fires
            if is_loop and self.knowledge_service is not None:
                kw = extract_stuck_keywords(out)
                if kw:
                    try:
                        hits = await self.knowledge_service.search_async(kw, limit=2)
                        if hits:
                            snippets = [
                                f"- {h.get('title') or h.get('document_id')}: {str(h.get('snippet') or '')[:180]}"
                                for h in hits[:2]
                                if isinstance(h, dict)
                            ]
                            if snippets:
                                out += (
                                    f"\n\n[Auto-RAG Offline Knowledge Hint for `{kw}`]\n"
                                    + "\n".join(snippets)
                                    + "\nUse `read_knowledge(document_id)` if relevant."
                                )
                    except Exception:
                        pass
            # Check live Coordinator/Operator mid-run guidance inbox and inject into Solver context
            guidance_items = self._drain_coordinator_guidance()
            if guidance_items:
                blocks = [
                    f"[{g.get('sender', 'coordinator')}] {str(g.get('message') or '').strip()}"
                    for g in guidance_items
                ]
                out += (
                    "\n\n<coordinator_guidance>\n"
                    "【协调器/指挥官实时纠偏指导 — 请优先阅读并立即据此调整攻关方向，不要忽略！】\n"
                    + "\n".join(blocks)
                    + "\n</coordinator_guidance>"
                )
                self._consecutive_loop_warns = 0
                self._consecutive_infra_errors = 0
                self.tracer.event("coordinator_guidance_received", step=self._step_count, count=len(guidance_items))
                logger.info("[%s Step %d] Received %d coordinator guidance message(s)", self.agent_name, self._step_count, len(guidance_items))

            # Emit real-time alert to Coordinator if stuck, hitting target 502s, or stalled long-term
            self._maybe_emit_solver_alert(name, out, is_loop)
            return out

        self._runtime = UnifiedAgentRuntime(
            brain=brain,
            brain_cfg=self._brain_cfg,
            spill_dir=ws_spill,
            spill_display_prefix=spill_prefix,
            archive_path=archive_file,
            archive_display_path=str(archive_file).replace("\\", "/"),
            auto_compaction=True,
            auto_compact_threshold_pct=72,
            max_inline_chars=12000,
            hooks=AgentHooks(post_tool_use=_post_tool_hook),
            loop_detector=self.loop_detector,
            skip_loop_tools=set(_COORDINATION_TOOLS),
        )
        self._started = True
        self.tracer.event(
            "start",
            challenge=self.meta.name,
            model=self.model_id,
            runtime="unified",
            run_id=self.run_id,
        )
        self._emit_ui_event("solver_start", {"runtime": "unified", "role": self.role})
        logger.info("[%s] UnifiedSolver started (%s)", self.agent_name, self._brain_cfg.model)

    async def _execute_tool(self, name: str, args: dict[str, Any], _call_id: str) -> str:
        self._step_count += 1
        step = self._step_count
        self.tracer.tool_call(name, args, step)
        with evidence_context(getattr(self.tracer, "evidence_recorder", None), name, step):
            out = await self._dispatch_tool(name, args)
        out_str = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, default=str)
        self.tracer.tool_result(name, out_str, step)
        self._append_live_transcript(step=step, tool=name, args=args, result=out_str)

        arg_val = (
            args.get("command")
            or args.get("path")
            or args.get("url")
            or args.get("query")
            or args.get("flag")
            or args
        )
        arg_preview = str(arg_val).replace("\r", " ").replace("\n", " ")[:120]
        out_preview = out_str.replace("\r", " ").replace("\n", " ")[:160]
        logger.info("[%s Step %d] %s(%s) -> %s", self.deps.challenge_name, step, name, arg_preview, out_preview)

        if (
            name in {"submit_flag", "confirm_submission"}
            and out_str.lstrip().startswith(CORRECT_MARKERS)
            and self.deps.confirmed_flag == str(args.get("flag", "")).strip()
        ):
            self.tracer.event("flag_confirmed", tool=name, step=step)
            self._emit_ui_event("flag_confirmed", {"step": step, "flag": self.deps.confirmed_flag})
        return out_str

    async def _dispatch_tool(self, name: str, args: dict[str, Any]) -> str:
        if name == "bash":
            return await do_bash(
                self.deps.sandbox,
                str(args.get("command") or ""),
                int(args.get("timeout_seconds") or 60),
            )
        if name == "bash_checked":
            from backend.tools.checked import do_checked_bash

            return await do_checked_bash(
                self.deps.sandbox,
                str(args.get("preflight_command") or ""),
                str(args.get("command") or ""),
                int(args.get("timeout_seconds") or 60),
                int(args.get("preflight_timeout_seconds") or 15),
            )
        if name == "read_file":
            return await do_read_file(
                self.deps.sandbox,
                str(args.get("path") or ""),
                start_line=int(args["start_line"]) if args.get("start_line") is not None else None,
                end_line=int(args["end_line"]) if args.get("end_line") is not None else None,
            )
        if name == "write_file":
            return await do_write_file(
                self.deps.sandbox, str(args.get("path") or ""), str(args.get("content") or "")
            )
        if name == "patch_file":
            return await do_patch_file(
                self.deps.sandbox,
                str(args.get("path") or ""),
                str(args.get("old_text") or ""),
                str(args.get("new_text") or ""),
                replace_all=bool(args.get("replace_all")),
            )
        if name == "list_files":
            return await do_list_files(self.deps.sandbox, str(args.get("path") or "/challenge/distfiles"))
        if name == "pty_start":
            return await do_pty_start(
                self.deps.sandbox,
                str(args.get("session_id") or "main"),
                command=str(args.get("command") or "bash"),
            )
        if name == "pty_write":
            return await do_pty_write(
                self.deps.sandbox,
                str(args.get("session_id") or "main"),
                str(args.get("input_text") or ""),
                press_enter=bool(args.get("press_enter", True)),
                wait_seconds=float(args.get("wait_seconds") or 0.5),
            )
        if name == "pty_read":
            return await do_pty_read(
                self.deps.sandbox,
                str(args.get("session_id") or "main"),
                tail_lines=int(args.get("tail_lines") or 150),
            )
        if name == "pty_close":
            return await do_pty_close(self.deps.sandbox, str(args.get("session_id") or "main"))
        if name == "load_ctf_skill":
            return json.dumps(load_skill_playbook(str(args.get("domain") or "")), ensure_ascii=False)
        if name == "submit_flag":
            flag = str(args.get("flag") or "")
            if self.deps.no_submit:
                return f'DRY RUN — would submit "{flag.strip()}" but --no-submit is set.'
            if self.deps.submit_fn:
                display, is_confirmed = await self.deps.submit_fn(flag)
            else:
                display, is_confirmed = await do_submit_flag(
                    self.deps.platform, self.deps.challenge_name, flag, self.deps.rejected_fn
                )
            if is_confirmed:
                self.deps.confirmed_flag = flag.strip()
                if self.deps.confirmed_fn:
                    self.deps.confirmed_fn(flag.strip())
            return display
        if name == "submit_artifact":
            return await do_submit_artifact(
                self.deps.platform,
                self.deps.sandbox,
                self.deps.challenge_name,
                dict(args.get("files") or {}),
                dict(args.get("values") or {}),
                self.deps.no_submit,
                dict(args.get("uploads") or {}) if args.get("uploads") else None,
            )
        if name == "confirm_submission":
            if self.deps.no_submit:
                return "DRY RUN — submission confirmation is disabled because --no-submit is set."
            flag = str(args.get("flag") or "")
            display, is_confirmed = await do_confirm_submission(
                self.deps.platform,
                self.deps.challenge_name,
                flag,
                bool(args.get("accepted")),
                str(args.get("reason") or ""),
                self.deps.rejected_fn,
            )
            if is_confirmed:
                self.deps.confirmed_flag = flag.strip()
                if self.deps.confirmed_fn:
                    self.deps.confirmed_fn(flag.strip())
            return display
        if name == "report_experiment":
            from backend.tools.hypothesis import do_report_experiment

            return await do_report_experiment(
                self.deps.hypothesis_tracker,
                self.deps.message_bus,
                getattr(self.deps, "agent_id", "") or self.deps.model_spec or "solver",
                self.deps.role,
                hypothesis_id=str(args.get("hypothesis_id") or ""),
                claim=str(args.get("claim") or ""),
                test_id=str(args.get("test_id") or ""),
                outcome=str(args.get("outcome") or ""),
                observation=str(args.get("observation") or ""),
                scope=str(args.get("scope") or ""),
                notify_coordinator=self.deps.notify_coordinator,
            )
        if name == "report_candidate":
            from backend.tools.candidate import do_report_candidate

            return await do_report_candidate(
                self.deps.report_candidate,
                self.deps.notify_coordinator,
                str(args.get("flag") or ""),
                str(args.get("evidence") or ""),
            )
        if name == "verify_candidate":
            from backend.tools.candidate import do_verify_candidate

            return await do_verify_candidate(
                self.deps.verify_candidate,
                str(args.get("flag") or ""),
                role=str(args.get("role") or "delivery"),
                data_flow_path=str(args.get("data_flow_path") or ""),
                command=str(args.get("command") or ""),
                verifier_name=str(args.get("verifier_name") or "end-to-end"),
                kind=str(args.get("kind") or "local"),
                timeout_seconds=int(args.get("timeout_seconds") or 120),
                data_flow=args.get("data_flow"),
                sandbox=self.deps.sandbox,
            )
        if name == "assign_experiment":
            assign = getattr(self.deps, "assign_experiment", None)
            if assign is None:
                return "Experiment assignment is unavailable."
            return await assign(str(args.get("target_agent_id") or ""), str(args.get("experiment") or ""))
        if name == "check_findings":
            return await do_check_findings(
                self.deps.message_bus, getattr(self.deps, "agent_id", "") or self.deps.model_spec
            )
        if name == "notify_coordinator":
            if self.deps.notify_coordinator:
                try:
                    await self.deps.notify_coordinator(str(args.get("message") or ""))
                    return "Message sent to coordinator."
                except Exception as exc:
                    return f"Notification failed: {exc}"
            return "No coordinator connected."
        if name == "request_coordinator":
            from backend.coordination import call_coordinator

            return await call_coordinator(self.deps.request_coordinator, str(args.get("message") or ""))
        if name == "check_coordinator_request":
            from backend.coordination import check_coordinator

            return await check_coordinator(
                self.deps.check_coordinator_request, str(args.get("request_id") or "")
            )
        if name == "web_fetch":
            return await do_web_fetch(
                str(args.get("url") or ""),
                str(args.get("method") or "GET"),
                str(args.get("body") or ""),
            )
        if name == "webhook_create":
            return await do_webhook_create()
        if name == "webhook_get_requests":
            return await do_webhook_get_requests(str(args.get("uuid") or ""))
        if name == "interact_challenge":
            interact = getattr(self.deps.platform, "interact_challenge", None)
            if not callable(interact):
                return "Interactive challenge workflow is unavailable."
            res = await interact(
                self.deps.challenge_name,
                str(args.get("message") or ""),
                role=self.deps.role,
            )
            return json.dumps(res, ensure_ascii=False, default=str) if not isinstance(res, str) else res
        if name == "view_image":
            res = await do_view_image(self.deps.sandbox, str(args.get("filename") or ""), self.deps.use_vision)
            if isinstance(res, tuple):
                raw_bytes, mime = res
                b64 = base64.b64encode(raw_bytes).decode("ascii")
                self._pending_images.append(
                    {
                        "name": str(args.get("filename") or "image"),
                        "mime_type": mime,
                        "data_url": f"data:{mime};base64,{b64}",
                    }
                )
                return f"Loaded image `{args.get('filename')}` ({mime}, {len(raw_bytes)} bytes) for visual inspection."
            return str(res)
        if name == "list_analysis_tools":
            gw = self.deps.analysis_gateway
            if not gw:
                return "Solver MCP is not enabled for this run."
            res = await gw.list_analysis_tools(self.deps.challenge_name, workspace_dir=self.deps.workspace_dir)
            return json.dumps(res, ensure_ascii=False, default=str)
        if name == "search_analysis_tools":
            gw = self.deps.analysis_gateway
            if not gw:
                return "Solver MCP is not enabled for this run."
            full = await gw.list_analysis_tools(self.deps.challenge_name, workspace_dir=self.deps.workspace_dir)
            q = str(args.get("query") or "").strip().lower()
            svr_filter = str(args.get("server") or "").strip().lower()
            limit = max(1, min(int(args.get("limit") or 12), 40))
            matches: list[dict[str, Any]] = []
            # SolverMcpGateway.list_analysis_tools returns flat "tools" list (also support legacy "servers" dict)
            flat_tools = full.get("tools") if isinstance(full, dict) else None
            if isinstance(flat_tools, list):
                for t in flat_tools:
                    if not isinstance(t, dict):
                        continue
                    sname = str(t.get("server") or "")
                    if svr_filter and svr_filter not in sname.lower():
                        continue
                    hay = f"{sname} {t.get('name', '')} {t.get('description', '')}".lower()
                    if not q or all(tok in hay for tok in q.split()):
                        matches.append(t)
            else:
                servers = full.get("servers") if isinstance(full, dict) else {}
                if isinstance(servers, dict):
                    for sname, sinfo in servers.items():
                        if svr_filter and svr_filter not in str(sname).lower():
                            continue
                        tools_list = sinfo.get("tools") if isinstance(sinfo, dict) else []
                        for t in tools_list or []:
                            if not isinstance(t, dict):
                                continue
                            hay = f"{sname} {t.get('name', '')} {t.get('description', '')}".lower()
                            if not q or all(tok in hay for tok in q.split()):
                                matches.append({"server": sname, **t})
            status_map = full.get("status") if isinstance(full, dict) else {}
            files_list = full.get("files") if isinstance(full, dict) and full.get("files") is not None else (
                status_map.get("files", []) if isinstance(status_map, dict) else []
            )
            return json.dumps(
                {
                    "query": q,
                    "matched": len(matches),
                    "tools": matches[:limit],
                    "files": files_list,
                },
                ensure_ascii=False,
                default=str,
            )
        if name == "call_analysis_tool":
            gw = self.deps.analysis_gateway
            if not gw:
                return "Solver MCP is not enabled for this run."
            res = await gw.call_analysis_tool(
                self.deps.challenge_name,
                str(args.get("server") or ""),
                str(args.get("tool_name") or ""),
                dict(args.get("arguments") or {}),
                str(args.get("file_id") or ""),
                workspace_dir=self.deps.workspace_dir,
            )
            return json.dumps(res, ensure_ascii=False, default=str)
        if name == "analysis_status":
            gw = self.deps.analysis_gateway
            if not gw:
                return "Solver MCP is not enabled for this run."
            return json.dumps(gw.analysis_status(self.deps.challenge_name), ensure_ascii=False, default=str)
        if name == "search_knowledge":
            svc = getattr(self.deps, "knowledge_query_budget", None) or self.deps.knowledge_service
            if svc is None:
                return "Knowledge search is unavailable."
            hits = await svc.search_async(
                str(args.get("query") or ""),
                category=str(args.get("category") or ""),
                kind=str(args.get("kind") or ""),
                limit=int(args.get("limit") or 5),
            )
            return json.dumps(hits, ensure_ascii=False)
        if name == "read_knowledge":
            svc = self.deps.knowledge_service
            if svc is None:
                return "Knowledge reading is unavailable."
            res = await svc.read_async(
                str(args.get("document_id") or ""),
                start_line=int(args.get("start_line") or 1),
                line_count=int(args.get("line_count") or 120),
                char_offset=int(args.get("char_offset") or 0),
            )
            return json.dumps(res, ensure_ascii=False)
        if name == "stage_knowledge_script":
            svc = self.deps.knowledge_service
            if svc is None:
                return "Knowledge script staging is unavailable."
            res = await svc.stage_async(
                self.deps.sandbox,
                str(args.get("document_id") or ""),
                list(args.get("extra_document_ids") or []) or None,
            )
            return json.dumps(res, ensure_ascii=False)
        if name == "finish_attempt":
            self._finish_payload = dict(args)
            return json.dumps({"recorded": True, "outcome": args.get("outcome")}, ensure_ascii=False)
        return f"Unknown solver tool: {name}"

    def _apply_structured_outcome(self, data: dict[str, Any]) -> str:
        outcome = str(data.get("outcome") or data.get("type") or "gave_up").strip().lower()
        if outcome in {"flag_found", "candidate_found"}:
            raw_flag = str(data.get("flag") or "").strip()
            confirmed_flag = self.deps.confirmed_flag
            same_flag = not confirmed_flag or raw_flag == confirmed_flag.strip()
            self._flag = confirmed_flag or raw_flag or None
            method = str(data.get("method") or "unified_solver")
            self._findings = (
                f"Flag found via {method}: {self._flag}"
                if same_flag
                else f"Platform confirmed exact flag: {confirmed_flag}; solver returned a different flag"
            )
            if same_flag:
                ev = [str(x)[:1000] for x in (data.get("evidence") or [])][:20]
                self._evidence = tuple(ev)
                if ev:
                    self._findings += " | Evidence: " + " ; ".join(ev[:5])
                self._solution_steps = tuple(str(x)[:2000] for x in (data.get("solution_steps") or [])[:30])
                self._exp_paths = tuple(str(x) for x in (data.get("exp_paths") or [])[:12])
                self._artifact_paths = tuple(str(x) for x in (data.get("artifact_paths") or [])[:12])
                self._exp_run_command = str(data.get("exp_run_command") or "")[:1000]
            if self.deps.confirmed_flag:
                self._confirmed = True
            return FLAG_FOUND if (self._confirmed and self._flag) else (CANDIDATE_FOUND if self._flag else GAVE_UP)
        if outcome in {"blocked", "needs_input"}:
            self._findings = str(data.get("message") or data.get("reason") or outcome)
            self.tracer.event("blocked", reason=str(data.get("reason") or ""), required=list(data.get("required") or []))
            return BLOCKED if outcome == "blocked" else NEEDS_INPUT
        self._findings = str(data.get("findings_summary") or data.get("message") or "")[:2000]
        return GAVE_UP

    async def run_until_done_or_gave_up(self) -> SolverResult:
        """Run one solver attempt through UnifiedAgentRuntime."""
        if not self._started:
            await self.start()
        assert self._runtime is not None and self._brain_cfg is not None
        if self.knowledge_query_budget:
            self.knowledge_query_budget.reset()
        self._findings = ""
        self._finish_payload = None
        if not self._confirmed:
            self._flag = None
            self._evidence = ()
            self._solution_steps = ()
            self._exp_paths = ()
            self._artifact_paths = ()
            self._exp_run_command = ""

        agent_usage_before = self.cost_tracker.by_agent.get(self.agent_name)
        cost_before = agent_usage_before.cost_usd if agent_usage_before else 0.0
        steps_before = self._step_count

        def _delta() -> tuple[int, float]:
            usage_now = self.cost_tracker.by_agent.get(self.agent_name)
            cost_now = usage_now.cost_usd if usage_now else 0.0
            return self._step_count - steps_before, max(0.0, cost_now - cost_before)

        self._messages = sanitize_messages(self._messages)
        hyp_block = ""
        if not self._messages and self.assigned_hypothesis.strip():
            hyp_text = self.assigned_hypothesis.strip()
            hyp_block = (
                "\n\n<assigned_hypothesis>\n"
                "[Orthogonal Swarm Assignment — Step 0 Primary Direction]\n"
                f"{hyp_text}\n"
                "Prioritize testing and confirming/falsifying this specific attack hypothesis first so sibling solvers "
                "do not duplicate identical initial recon. Share concrete observations via `report_experiment`, and pivot "
                "cleanly if direct evidence contradicts this hypothesis.\n"
                "</assigned_hypothesis>"
            )
            self.tracer.event("assigned_hypothesis", hypothesis=hyp_text[:300], agent=self.agent_id)
        if not self._messages and self._pending_bump_insights:
            user_prompt = (
                "Solve this CTF challenge.\n\n"
                "Additional context and instructions for this attempt:\n\n"
                f"{self._pending_bump_insights}{hyp_block}"
            )
            self._pending_bump_insights = None
        elif not self._messages:
            user_prompt = f"Solve this CTF challenge.{hyp_block}"
        elif self._pending_bump_insights:
            user_prompt = (
                "Your previous attempt did not find the flag. Here are insights from sibling agents:\n\n"
                f"{self._pending_bump_insights}\n\n"
                "Use these insights to try a different approach. Do NOT repeat what has already been tried."
            )
            self._pending_bump_insights = None
        else:
            user_prompt = "Continue solving."

        self._messages.append({"role": "user", "content": user_prompt})
        max_steps = int(getattr(self.settings, "solver_max_tool_steps_per_attempt", 0) or 0) or 60
        total_budget = float(getattr(self.settings, "solver_max_cost_usd", 0) or 0)
        agent_u = self.cost_tracker.by_agent.get(self.agent_name)
        spent_so_far = float(agent_u.cost_usd) if agent_u else 0.0
        max_cost = max(0.01, total_budget - spent_so_far) if total_budget > 0 else 0.0
        timeout_s = int(getattr(self.settings, "solver_attempt_timeout_seconds", 0) or 0)
        provider_spec = provider_from_spec(self.model_spec)

        run_result: UnifiedRunResult | None = None

        async def _drive() -> UnifiedRunResult:
            final_res = UnifiedRunResult()
            assert self._runtime is not None
            async for ev in self._runtime.run_stream(
                system_prompt=self._system_prompt,
                messages=self._messages,
                tools=self._tool_schemas,
                execute_tool=self._execute_tool,
                reasoning_effort="high",
                max_steps=max_steps,
                max_cost_usd=max_cost,
                cancel_event=self.cancel_event,
                stop_tool_names={"finish_attempt"},
                wrap_up_prompt=(
                    "Tool step budget reached. Stop calling tools and output a concise JSON object "
                    'summarizing your findings: {"type": "gave_up", "findings_summary": "..."}.'
                ),
            ):
                etype = ev["event"]
                edata = ev["data"]
                if etype == "usage_update":
                    self.cost_tracker.record_tokens(
                        self.agent_name,
                        self.model_id,
                        input_tokens=int(edata.get("step_prompt_tokens") or 0),
                        output_tokens=int(edata.get("step_completion_tokens") or 0),
                        cache_read_tokens=int(edata.get("step_cached_prompt_tokens") or 0),
                        provider_spec=provider_spec,
                        duration_seconds=float(edata.get("latency_ms") or 0) / 1000.0,
                    )
                    self._emit_ui_event(
                        "usage_update",
                        {
                            "prompt_tokens": edata.get("prompt_tokens"),
                            "cached_prompt_tokens": edata.get("cached_prompt_tokens"),
                            "cache_hit_pct": edata.get("cache_hit_pct"),
                            "completion_tokens": edata.get("completion_tokens"),
                            "estimated_cost_usd": edata.get("estimated_cost_usd"),
                        },
                    )
                elif etype == "tool_end":
                    if self._pending_images:
                        imgs = list(self._pending_images)
                        self._pending_images.clear()
                        self._messages.append(
                            {
                                "role": "user",
                                "content": "Attached image loaded via view_image for visual inspection.",
                                "images": imgs,
                            }
                        )
                    self._emit_ui_event(
                        "tool_end",
                        {
                            "step": edata.get("step"),
                            "name": edata.get("name"),
                            "preview": str(edata.get("output_preview") or "")[:240],
                            "loop_warn": bool(edata.get("loop_warn")),
                        },
                    )
                elif etype == "compacted":
                    self.tracer.event("compacted", step=edata.get("step"), archive=edata.get("archive_path"))
                    self._emit_ui_event("compacted", {"step": edata.get("step")})
                elif etype == "loop_warning":
                    self.tracer.event("loop_warning", tool=edata.get("name"), step=edata.get("step"))
                elif etype == "_done":
                    final_res = edata
            return final_res

        try:
            run_result = await asyncio.wait_for(_drive(), timeout=timeout_s) if timeout_s else await _drive()
        except asyncio.CancelledError:
            run_steps, run_cost = _delta()
            return self._result(CANCELLED, run_steps=run_steps, run_cost=run_cost)
        except TimeoutError:
            self._findings = "Solver attempt timed out"
            run_steps, run_cost = _delta()
            return self._result(TIMED_OUT, run_steps=run_steps, run_cost=run_cost)
        except Exception as exc:
            logger.error("[%s] UnifiedSolver error: %s", self.agent_name, exc, exc_info=True)
            err_s = str(exc)
            self._findings = f"Error: {exc}"
            self.tracer.event("error", error=err_s)
            run_steps, run_cost = _delta()
            if is_quota_error(err_s):
                return self._result(QUOTA_ERROR, run_steps=run_steps, run_cost=run_cost)
            if is_provider_unavailable(err_s):
                return self._result(PROVIDER_UNAVAILABLE, run_steps=run_steps, run_cost=run_cost)
            return self._result(ERROR, run_steps=run_steps, run_cost=run_cost)

        run_steps, run_cost = _delta()
        if run_result.stop_reason == "cancelled":
            return self._result(CANCELLED, run_steps=run_steps, run_cost=run_cost)
        if run_result.stop_reason == "budget_exhausted":
            self._findings = run_result.raw_error or "budget exhausted"
            return self._result(BUDGET_EXHAUSTED, run_steps=run_steps, run_cost=run_cost)
        if run_result.raw_error:
            self._findings = run_result.raw_error
            self.tracer.event("error", error=run_result.raw_error)
            if is_quota_error(run_result.raw_error):
                return self._result(QUOTA_ERROR, run_steps=run_steps, run_cost=run_cost)
            if is_provider_unavailable(run_result.raw_error):
                return self._result(PROVIDER_UNAVAILABLE, run_steps=run_steps, run_cost=run_cost)
            return self._result(ERROR, run_steps=run_steps, run_cost=run_cost)

        status = GAVE_UP
        if self._finish_payload is not None:
            status = self._apply_structured_outcome(self._finish_payload)
        else:
            parsed = extract_structured_output(run_result.content or "")
            if parsed is not None:
                status = self._apply_structured_outcome(parsed)
            else:
                self._findings = (run_result.content or "")[:2000]

        if self.deps.confirmed_flag:
            self._confirmed = True
            self._flag = self.deps.confirmed_flag
            status = FLAG_FOUND
        return self._result(status, run_steps=run_steps, run_cost=run_cost)

    def bump(self, insights: str) -> None:
        self._messages = sanitize_messages(self._messages)
        self._pending_bump_insights = (
            f"{self._pending_bump_insights}\n\n{insights}" if self._pending_bump_insights else insights
        )
        self.loop_detector.reset()
        self.tracer.event("bump", insights_chars=len(insights))
        logger.info("[%s] UnifiedSolver bumped with sibling insights", self.agent_name)

    def _result(self, status: str, run_steps: int | None = None, run_cost: float | None = None) -> SolverResult:
        if self.deps.confirmed_flag:
            if self._flag and self._flag.strip() != self.deps.confirmed_flag.strip():
                self._evidence = ()
                self._solution_steps = ()
                self._exp_paths = ()
                self._artifact_paths = ()
                self._exp_run_command = ""
            self._confirmed = True
            self._flag = self.deps.confirmed_flag
            status = FLAG_FOUND
        agent_usage = self.cost_tracker.by_agent.get(self.agent_name)
        cost = agent_usage.cost_usd if agent_usage else 0.0
        self.tracer.event(
            "finish",
            status=status,
            flag=self._flag,
            confirmed=self._confirmed,
            cost_usd=round(cost, 4),
            runtime="unified",
            run_id=self.run_id,
            evidence_logs=[self.tracer.evidence_log_path] if getattr(self.tracer, "evidence_log_path", "") else [],
            artifact_paths=list(self._artifact_paths),
        )
        self._emit_ui_event(
            "solver_finish",
            {"status": status, "flag": self._flag, "confirmed": self._confirmed, "steps": self._step_count, "cost_usd": round(cost, 4)},
        )
        return SolverResult(
            flag=self._flag,
            status=status,
            findings_summary=self._findings[:2000],
            step_count=run_steps if run_steps is not None else self._step_count,
            cost_usd=run_cost if run_cost is not None else cost,
            log_path=self.tracer.path,
            evidence=self._evidence,
            role=self.role,
            total_cost_usd=cost,
            solution_steps=self._solution_steps,
            exp_paths=self._exp_paths,
            exp_run_command=self._exp_run_command,
            model_spec=self.model_spec,
            artifact_paths=self._artifact_paths,
            evidence_logs=(self.tracer.evidence_log_path,) if getattr(self.tracer, "evidence_log_path", "") else (),
        )

    async def stop(self) -> None:
        self.tracer.event("stop", step_count=self._step_count)
        self.tracer.close()
        if self._owns_sandbox and self.sandbox:
            await self.sandbox.stop()

    def detach_sandbox(self) -> DockerSandbox | None:
        sandbox = self.sandbox
        self.sandbox = None
        self._owns_sandbox = False
        return sandbox
