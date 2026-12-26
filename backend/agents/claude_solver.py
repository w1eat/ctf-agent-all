"""Claude Agent SDK solver — native tools with execution hooks.

Uses Claude's native Bash tool, but intercepts every command via a PreToolUse
hook and rewrites it to run inside the Docker sandbox via `docker exec`. Read,
Write, and Edit are blocked — the model uses bash for all file operations.
Flag submission is intercepted from bash commands matching `submit_flag <flag>`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shlex
import time

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    ResultMessage,
    TextBlock,
)

from backend.cost_tracker import CostTracker
from backend.hypothesis_tracking import HypothesisTracker
from backend.loop_detect import LoopDetector
from backend.models import model_id_from_spec
from backend.output_types import solver_output_json_schema
from backend.platforms.base import PlatformAdapter
from backend.prompts import ChallengeMeta, build_prompt, list_distfiles
from backend.sandbox import DockerSandbox
from backend.sdk_usage import ClaudeUsage
from backend.solver_base import (
    BLOCKED,
    BUDGET_EXHAUSTED,
    CANCELLED,
    CANDIDATE_FOUND,
    ERROR,
    FLAG_FOUND,
    GAVE_UP,
    NEEDS_INPUT,
    PROVIDER_UNAVAILABLE,
    QUOTA_ERROR,
    TIMED_OUT,
    SolverResult,
    is_provider_unavailable,
    is_quota_error,
    validate_challenge_package,
)
from backend.tracing import SolverTracer

logger = logging.getLogger(__name__)


class SolverStructuredStopError(RuntimeError):
    def __init__(self, status: str) -> None:
        super().__init__(status)
        self.status = status


class ClaudeSolver:
    """Claude Agent SDK solver using native tools redirected to Docker sandbox."""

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
        verify_candidate=None,
        rejection_fn=None,
    ) -> None:
        self.model_spec = model_spec
        self.agent_id = model_spec
        self.model_id = model_id_from_spec(model_spec)
        self.challenge_dir = challenge_dir
        self.meta = meta
        self.platform = platform
        self.cost_tracker = cost_tracker
        self.settings = settings
        self.cancel_event = cancel_event or asyncio.Event()
        self.no_submit = no_submit
        self.submit_fn = submit_fn
        self.confirmation_fn = confirmation_fn
        self.rejection_fn = rejection_fn
        self.message_bus = message_bus
        self.notify_coordinator = notify_coordinator
        self.report_candidate = report_candidate
        self.verify_candidate = verify_candidate
        self.assign_experiment = None
        self.request_coordinator = request_coordinator
        self.check_coordinator_request = check_coordinator_request
        self.knowledge_context = knowledge_context
        self.knowledge_service = knowledge_service
        from backend.knowledge_service import KnowledgeQueryBudget

        self.knowledge_query_budget = KnowledgeQueryBudget(knowledge_service) if knowledge_service else None
        self.analysis_gateway = analysis_gateway
        self.role = ""

        self.sandbox: DockerSandbox | None = DockerSandbox(
            image=getattr(settings, "sandbox_image", "ctf-sandbox"),
            challenge_dir=challenge_dir,
            memory_limit=getattr(settings, "container_memory_limit", "16g"),
            run_id=str(getattr(settings, "challenge_run_id", "") or ""),
        )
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

        self._client: ClaudeSDKClient | None = None
        self._session_id: str | None = None
        self._container_id: str = ""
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

    async def start(self) -> None:
        self._validate_challenge_package()
        assert self.sandbox is not None
        if not getattr(self.sandbox, "_container", None):
            await self.sandbox.start()

        self._container_id = self.sandbox.container_id

        arch_result = await self.sandbox.exec("uname -m", timeout_s=10)
        container_arch = arch_result.stdout.strip() or "unknown"
        ghidra_result = await self.sandbox.exec(
            "command -v ghidra-headless >/dev/null && test -f /opt/ghidra/support/analyzeHeadless",
            timeout_s=10,
        )

        distfile_names = list_distfiles(self.challenge_dir)
        sandbox_preamble = (
            "IMPORTANT: You are running inside a Docker sandbox. "
            "All files are under /challenge/ — distfiles at /challenge/distfiles/, "
            "workspace at /challenge/workspace/. Do NOT use any paths outside /challenge/. "
            "All bash commands run inside the container via docker exec. "
            "Use bash for sandbox files and commands: cat/head to read, tee/echo> to write, find/grep to search. "
         "submit_flag 'FLAG' to submit. After reviewing SUBMISSION_PENDING evidence, use "
         "For a configured artifact workflow use submit_artifact '<JSON>' with JSON keys files "
         "(field names to /challenge/workspace paths) and values (field names to text). "
         "confirm_submission yes 'FLAG' 'reason' only when the page clearly accepts it. "
         "notify_coordinator 'MSG' to message the coordinator.\n\n"
        )
        if self.request_coordinator is not None:
            sandbox_preamble += "Use `mcp__coordination__request_coordinator` for coordinator requests. "
            sandbox_preamble += "Use `mcp__coordination__check_coordinator_request` to check their status. "
            sandbox_preamble += "\n\n"
        system_prompt = sandbox_preamble + build_prompt(
            self.meta, distfile_names, container_arch=container_arch,
            has_named_tools=False,
            knowledge_context=self.knowledge_context,
            role=self.role,
            agent_roster=getattr(self, "agent_roster", ""),
            has_analysis_tools=self.analysis_gateway is not None,
            has_ghidra=ghidra_result.exit_code == 0,
            has_coordinator=self.request_coordinator is not None,
        )

        # PreToolUse hook: rewrite Bash commands to run in the sandbox container.
        # Block Read/Write/Edit — model should use bash for file access.
        pending_loop_calls = {}
        coordination_tools = {"mcp__coordination__request_coordinator", "mcp__coordination__check_coordinator_request",
                              "mcp__solver_checks__report_experiment", "mcp__solver_checks__report_candidate",
                              "mcp__solver_checks__verify_candidate",
                              "mcp__solver_checks__assign_experiment"}

        async def sandbox_redirect(input_data, tool_use_id, context):
            try:
                return await _sandbox_redirect_inner(input_data, tool_use_id, context)
            except Exception as e:
                logger.warning(f"[{self.agent_name}] PreToolUse hook error (failing closed): {e}")
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": f"Sandbox redirect hook failed safely: {e}",
                    }
                }

        async def _sandbox_redirect_inner(input_data, tool_use_id, context):
            if input_data.get("hook_event_name") != "PreToolUse":
                return {}

            tool_name = input_data.get("tool_name", "")
            tool_input = input_data.get("tool_input", {})

            # Preserve the original input for post-execution loop detection.
            max_steps = int(getattr(self.settings, "solver_max_tool_steps_per_attempt", 0) or 0)
            if max_steps and self._step_count - self._attempt_step_start >= max_steps:
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": f"tool-step budget exhausted at {max_steps} steps",
                    }
                }
            self._step_count += 1
            self.tracer.tool_call(tool_name, tool_input, self._step_count, call_id=tool_use_id)
            if tool_name not in coordination_tools and tool_use_id:
                pending_loop_calls[tool_use_id] = (tool_name, tool_input)
                if len(pending_loop_calls) > 256:
                    pending_loop_calls.pop(next(iter(pending_loop_calls)))
            if tool_name == "Bash":
                command = tool_input.get("command", "")

                artifact_match = re.match(r"submit_artifact\s+(.+)$", command.strip(), re.DOTALL)
                if artifact_match:
                    from backend.tools.core import do_submit_artifact
                    try:
                        parts = shlex.split(artifact_match.group(1))
                        payload = json.loads(parts[0]) if len(parts) == 1 else None
                        if not isinstance(payload, dict):
                            raise ValueError("expected one JSON object")
                        result_msg = await do_submit_artifact(
                            self.platform, self.sandbox, self.meta.name,
                            payload.get("files", {}), payload.get("values", {}), self.no_submit, payload.get("uploads", {}),
                        )
                    except (ValueError, TypeError, json.JSONDecodeError) as exc:
                        result_msg = f"submit_artifact error: {exc}"
                    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                            "permissionDecision": "allow", "updatedInput": {
                                **tool_input, "command": f"echo {shlex.quote(result_msg)}"}}}

                # Intercept submit_flag commands — handle submission directly
                flag_match = re.match(r"submit_flag\s+['\"]?(.+?)['\"]?\s*$", command.strip())
                if flag_match:
                    flag_val = flag_match.group(1).strip()
                    if self.no_submit:
                        result_msg = f'DRY RUN — would submit "{flag_val}"'
                    else:
                        if self.submit_fn:
                            display, confirmed = await self.submit_fn(flag_val)
                        else:
                            from backend.tools.core import do_submit_flag
                            display, confirmed = await do_submit_flag(self.platform, self.meta.name, flag_val)
                        result_msg = display
                        if confirmed:
                            if self._flag and self._flag.strip() != flag_val:
                                self._evidence = ()
                                self._solution_steps = ()
                                self._exp_paths = ()
                                self._artifact_paths = ()
                                self._exp_run_command = ""
                            self._confirmed = True
                            self._flag = flag_val
                            if self.confirmation_fn:
                                self.confirmation_fn(flag_val)
                            self.tracer.event("flag_confirmed", flag=flag_val, step=self._step_count)
                    # Rewrite to an echo so Bash returns the submission result
                    return {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": "allow",
                            "updatedInput": {
                                **tool_input,
                                "command": f"echo {shlex.quote(result_msg)}",
                            },
                        }
                    }

                stripped_cmd = command.strip()
                if stripped_cmd.lower().startswith("confirm_submission "):
                    try:
                        tokens = shlex.split(stripped_cmd)
                    except ValueError:
                        tokens = []
                    if len(tokens) >= 3 and tokens[0].lower() == "confirm_submission" and tokens[1].lower() in {"yes", "no"}:
                        accepted = tokens[1].lower() == "yes"
                        flag_val = tokens[2].strip()
                        reason = " ".join(tokens[3:]).strip()
                        if self.no_submit:
                            result_msg = "DRY RUN — submission confirmation is disabled because --no-submit is set."
                        else:
                            from backend.tools.core import do_confirm_submission
                            result_msg, confirmed = await do_confirm_submission(
                                self.platform,
                                self.meta.name,
                                flag_val,
                                accepted,
                                reason,
                                rejection_fn=self.rejection_fn,
                            )
                            if confirmed:
                                if self._flag and self._flag.strip() != flag_val:
                                    self._evidence = ()
                                    self._solution_steps = ()
                                    self._exp_paths = ()
                                    self._artifact_paths = ()
                                    self._exp_run_command = ""
                                self._confirmed = True
                                self._flag = flag_val
                                if self.confirmation_fn:
                                    self.confirmation_fn(flag_val)
                                self.tracer.event("flag_confirmed", flag=flag_val, step=self._step_count)
                        return {
                            "hookSpecificOutput": {
                                "hookEventName": "PreToolUse",
                                "permissionDecision": "allow",
                                "updatedInput": {
                                    **tool_input,
                                    "command": f"echo {shlex.quote(result_msg)}",
                                },
                            }
                        }

                # Intercept notify_coordinator commands
                notify_match = re.match(r"notify_coordinator\s+['\"]?(.+?)['\"]?\s*$", command.strip())
                if notify_match and self.notify_coordinator:
                    msg = notify_match.group(1).strip()
                    await self.notify_coordinator(msg)
                    return {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": "allow",
                            "updatedInput": {**tool_input, "command": "echo 'Message sent to coordinator.'"},
                        }
                    }

                # Rewrite command to run in the Docker container
                escaped = shlex.quote(command)
                rewritten = f"docker exec -i {self._container_id} bash -o pipefail -c {escaped}"

                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "allow",
                        "updatedInput": {
                            **tool_input,
                            "command": rewritten,
                        },
                    }
                }
            if tool_name in ("WebFetch", "WebSearch") or tool_name.startswith(("mcp__analysis__", "mcp__knowledge__", "mcp__coordination__", "mcp__solver_checks__")):
                return {}

            # Everything else is denied — Glob/Grep/Read/Write/Edit/Agent/etc.
            # would run on the host filesystem, breaking sandbox isolation.
            # The model should use find/grep/cat/tee via bash instead.
            redirect_hint = ""
            if tool_name in ("Glob", "Grep"):
                redirect_hint = " Use `find` or `grep` via bash instead — those run in the container."
            elif tool_name in ("Read", "Write", "Edit", "NotebookEdit"):
                redirect_hint = " Use cat/head/tail to read, and tee/cat>file to write via bash."

            return {
                "systemMessage": f"{tool_name} is not available — all work happens inside the Docker container.{redirect_hint}" if redirect_hint else "",
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": f"{tool_name} blocked — use bash for all operations inside the sandbox.",
                },
            }

        async def trace_post_tool(input_data, tool_use_id, context):
            try:
                return await _trace_post_tool_inner(input_data, tool_use_id, context)
            except Exception as e:
                logger.warning(f"[{self.agent_name}] PostToolUse hook error: {e}")
                return {}

        async def _trace_post_tool_inner(input_data, tool_use_id, context):
            if input_data.get("hook_event_name") != "PostToolUse":
                return {}
            tool_name = input_data.get("tool_name", "?")
            response_str = json.dumps(input_data.get("tool_response", ""), ensure_ascii=False, default=str)
            if not tool_name.endswith(("search_knowledge", "read_knowledge")):
                self.tracer.tool_result(tool_name, response_str, self._step_count, call_id=tool_use_id)

            context_parts = []
            original = pending_loop_calls.pop(tool_use_id, None)
            if original and self.loop_detector.observe(original[0], original[1], response_str) == "warn":
                from backend.loop_detect import LOOP_WARNING_MESSAGE

                self.tracer.event("loop_warning", tool=original[0], step=self._step_count)
                context_parts.append(LOOP_WARNING_MESSAGE)
            if self.message_bus:
                from backend.tools.core import do_check_findings
                findings = await do_check_findings(self.message_bus, getattr(self, "agent_id", self.model_spec))
                if findings and "No new findings" not in findings:
                    context_parts.append(findings)
            if context_parts:
                return {"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                               "additionalContext": "\n\n".join(context_parts)}}
            return {}

        from backend.models import effort_from_spec
        effort = effort_from_spec(self.model_spec)

        mcp_servers = {}
        allowed_tools = ["Bash", "WebFetch", "WebSearch"]
        from backend.tools.candidate import do_report_candidate, do_verify_candidate
        from backend.tools.checked import do_checked_bash
        from backend.tools.claude_checks import make_claude_solver_checks_server
        from backend.tools.hypothesis import do_report_experiment

        async def _checked_fn(args: dict) -> str:
            return await do_checked_bash(
                self.sandbox, args.get("preflight_command", ""), args.get("command", ""),
                args.get("timeout_seconds", 60), args.get("preflight_timeout_seconds", 15),
            )

        async def _experiment_fn(args: dict) -> str:
            return await do_report_experiment(
                self.hypothesis_tracker, self.message_bus, getattr(self, "agent_id", self.model_spec), self.role,
                hypothesis_id=args.get("hypothesis_id", ""), claim=args.get("claim", ""),
                test_id=args.get("test_id", ""), outcome=args.get("outcome", ""),
                observation=args.get("observation", ""), scope=args.get("scope", ""),
                notify_coordinator=self.notify_coordinator,
            )

        async def _candidate_fn(args: dict) -> str:
            return await do_report_candidate(
                self.report_candidate, self.notify_coordinator, args.get("flag", ""), args.get("evidence", ""),
            )

        async def _verify_candidate_fn(args: dict) -> str:
            return await do_verify_candidate(
                self.verify_candidate,
                args.get("flag", ""),
                role=args.get("role", "delivery"),
                data_flow_path=args.get("data_flow_path", ""),
                command=args.get("command", ""),
                verifier_name=args.get("verifier_name", "end-to-end"),
                kind=args.get("kind", "local"),
                timeout_seconds=args.get("timeout_seconds", 120),
            )

        async def _assignment_fn(args: dict) -> str:
            if self.assign_experiment is None:
                return "Experiment assignment is unavailable."
            return await self.assign_experiment(args.get("target_agent_id", ""), args.get("experiment", ""))

        mcp_servers["solver_checks"] = make_claude_solver_checks_server(
            _checked_fn, _experiment_fn, _candidate_fn, _assignment_fn, _verify_candidate_fn
        )
        allowed_tools.extend(["mcp__solver_checks__bash_checked", "mcp__solver_checks__report_experiment",
                              "mcp__solver_checks__report_candidate", "mcp__solver_checks__verify_candidate",
                              "mcp__solver_checks__assign_experiment"])
        interaction_method = getattr(self.platform, "interact_challenge", None)
        interaction_fn = None
        if callable(interaction_method):
            async def _interaction_fn(message: str):
                return await interaction_method(self.meta.name, message, role=self.role)

            interaction_fn = _interaction_fn

        if self.request_coordinator is not None or interaction_fn is not None:
            from backend.coordination import make_claude_coordination_server

            mcp_servers["coordination"] = make_claude_coordination_server(
                self.request_coordinator, self.check_coordinator_request, interaction_fn
            )
            if self.request_coordinator is not None:
                allowed_tools.append("mcp__coordination__request_coordinator")
                allowed_tools.append("mcp__coordination__check_coordinator_request")
            if interaction_fn is not None:
                allowed_tools.append("mcp__coordination__interact_challenge")
        if self.analysis_gateway:
            from backend.solver_mcp import make_claude_analysis_server
            mcp_servers["analysis"] = make_claude_analysis_server(
                self.analysis_gateway, self.meta.name, self.sandbox.workspace_dir if self.sandbox else ""
            )
            allowed_tools.extend(
                [
                    "mcp__analysis__list_analysis_tools",
                    "mcp__analysis__call_analysis_tool",
                    "mcp__analysis__analysis_status",
                ]
            )
        if self.knowledge_service:
            from backend.knowledge_service import make_claude_knowledge_server
            mcp_servers["knowledge"] = make_claude_knowledge_server(
                self.knowledge_service, self.sandbox, self.knowledge_query_budget, self.tracer)
            allowed_tools.extend(["mcp__knowledge__search_knowledge", "mcp__knowledge__read_knowledge",
                                  "mcp__knowledge__stage_knowledge_script"])

        options = ClaudeAgentOptions(
            model=self.model_id,
            system_prompt=system_prompt,
            effort=effort,
            # Clear CLAUDECODE to prevent nested-session rejection when run from coordinator
            env={"CLAUDECODE": ""},
            allowed_tools=allowed_tools,
            mcp_servers=mcp_servers,
            permission_mode="bypassPermissions",
            output_format={"type": "json_schema", "schema": solver_output_json_schema()},
            max_budget_usd=float(getattr(self.settings, "solver_max_cost_usd", 0) or 0) or None,
            hooks={
                "PreToolUse": [
                    HookMatcher(hooks=[sandbox_redirect]),
                ],
                "PostToolUse": [
                    HookMatcher(hooks=[trace_post_tool]),
                ],
            },
        )

        self._client = ClaudeSDKClient(options=options)
        await self._client.__aenter__()
        self.tracer.event(
            "start", challenge=self.meta.name, model=self.model_id,
            run_id=str(getattr(self.settings, "challenge_run_id", "") or ""),
        )
        logger.info(f"[{self.agent_name}] Claude SDK solver started")

    def _validate_challenge_package(self) -> None:
        validate_challenge_package(self.challenge_dir, self.meta)

    async def run_until_done_or_gave_up(self) -> SolverResult:
        if not self._client:
            await self.start()
        assert self._client is not None
        if self.knowledge_query_budget:
            self.knowledge_query_budget.reset()
        self._findings = ""
        if not self._confirmed:
            self._flag = None
            self._evidence = ()
            self._solution_steps = ()
            self._exp_paths = ()
            self._artifact_paths = ()
            self._exp_run_command = ""
        client = self._client

        t0 = time.monotonic()
        cost_before = self._cost_usd
        steps_before = self._step_count
        self._attempt_step_start = steps_before
        if not hasattr(self, "_usage_ledger"):
            self._usage_ledger = ClaudeUsage(self.cost_tracker, self.agent_name, self.model_id)
        self._usage_ledger.begin_turn()

        try:
            max_cost = float(getattr(self.settings, "solver_max_cost_usd", 0) or 0)
            if max_cost and self._cost_usd >= max_cost:
                self._findings = "Cost budget exhausted"
                return self._result(BUDGET_EXHAUSTED)
            if self._bump_insights:
                prompt = (
                    "Your previous attempt did not find the flag. "
                    f"Insights from other agents:\n\n{self._bump_insights}\n\n"
                    "Try a different approach. Do NOT repeat what was tried."
                )
                self._bump_insights = None
            elif self._session_id:
                prompt = "Continue solving. Try a different approach."
            else:
                prompt = "Solve this CTF challenge."

            async def consume_response() -> None:
                self.tracer.event("model_request", step=self._step_count)
                await client.query(prompt)
                async for message in client.receive_response():
                    if self.cancel_event.is_set():
                        break
                    if isinstance(message, AssistantMessage):
                        self._usage_ledger.observe(message)
                        agent_usage = self.cost_tracker.by_agent.get(self.agent_name)
                        self._cost_usd = agent_usage.cost_usd if agent_usage else self._cost_usd
                        self.tracer.event("model_response", step=self._step_count)
                        if max_cost and self._cost_usd >= max_cost:
                            self._findings = "Cost budget exhausted"
                            await client.interrupt()
                            raise SolverStructuredStopError(BUDGET_EXHAUSTED)
                        for block in message.content:
                            if isinstance(block, TextBlock):
                                self._findings = block.text[:2000]
                    elif isinstance(message, ResultMessage):
                        self._session_id = message.session_id
                        self._usage_ledger.result(message)
                        agent_usage = self.cost_tracker.by_agent.get(self.agent_name)
                        self._cost_usd = agent_usage.cost_usd if agent_usage else self._cost_usd
                        if getattr(message, "subtype", "") == "error_max_budget_usd":
                            self._findings = "Cost budget exhausted"
                            raise SolverStructuredStopError(BUDGET_EXHAUSTED)
                        if getattr(message, "is_error", False) and not self._confirmed:
                            err_parts = [
                                str(item) for item in (getattr(message, "errors", None) or ()) if item
                            ]
                            res_text = getattr(message, "result", None)
                            if res_text:
                                err_parts.append(str(res_text))
                            api_status = getattr(message, "api_error_status", None)
                            if api_status:
                                err_parts.append(f"status={api_status}")
                            err_msg = " | ".join(err_parts) or "Claude SDK returned an error result"
                            self._findings = err_msg[:2000]
                            self.tracer.event("error", error=err_msg)
                            if is_quota_error(err_msg):
                                raise SolverStructuredStopError(QUOTA_ERROR)
                            if is_provider_unavailable(err_msg):
                                raise SolverStructuredStopError(PROVIDER_UNAVAILABLE)
                            raise SolverStructuredStopError(ERROR)
                        output = getattr(message, "structured_output", None)
                        if output and output.get("type") in {"flag_found", "candidate_found"}:
                            proposed_flag = str(output.get("flag") or "")
                            same_flag = not self._confirmed or proposed_flag.strip() == (self._flag or "").strip()
                            if same_flag:
                                if not self._confirmed:
                                    self._flag = proposed_flag
                                self._findings = f"Flag found via {output.get('method', '?')}: {self._flag}"
                                evidence = output.get("evidence") or []
                                steps = output.get("solution_steps") or []
                                paths = output.get("exp_paths") or []
                                self._evidence = tuple(str(item)[:1000] for item in evidence[:20]) if isinstance(evidence, list) else ()
                                self._solution_steps = tuple(str(item)[:2000] for item in steps[:30]) if isinstance(steps, list) else ()
                                self._exp_paths = tuple(str(item) for item in paths[:12]) if isinstance(paths, list) else ()
                                artifacts = output.get("artifact_paths") or []
                                self._artifact_paths = tuple(str(item) for item in artifacts[:12]) if isinstance(artifacts, list) else ()
                                self._exp_run_command = str(output.get("exp_run_command") or "")[:1000]
                                if self._evidence:
                                    self._findings += " | Evidence: " + " ; ".join(self._evidence[:5])
                            else:
                                self._findings = f"Platform confirmed exact flag: {self._flag}; solver returned a different flag"
                                self._evidence = ()
                                self._solution_steps = ()
                                self._exp_paths = ()
                                self._artifact_paths = ()
                                self._exp_run_command = ""
                        elif output and output.get("type") in {"blocked", "needs_input"}:
                            self._findings = output.get("message") or output.get("reason", "solver is blocked")
                            self.tracer.event(
                                "blocked",
                                reason=output.get("reason", ""),
                                required=output.get("required", []),
                            )
                            if not self._confirmed:
                                raise SolverStructuredStopError(
                                    BLOCKED if output.get("type") == "blocked" else NEEDS_INPUT,
                                )
                        elif output and output.get("type") == "gave_up":
                            self._findings = str(output.get("findings_summary") or "")[:2000]

            timeout_s = int(getattr(self.settings, "solver_attempt_timeout_seconds", 0) or 0)
            if timeout_s:
                await asyncio.wait_for(consume_response(), timeout=timeout_s)
            else:
                await consume_response()

            self.tracer.event("turn_complete", duration=round(time.monotonic() - t0, 1), cost=round(self._cost_usd, 4))

            # Also check if flag was confirmed via submit_flag in bash
            if self._confirmed and self._flag:
                return self._result(FLAG_FOUND)
            if self._flag:
                return self._result(CANDIDATE_FOUND)
            # Report per-run metrics so broken-solver detection works
            run_steps = self._step_count - steps_before
            run_cost = self._cost_usd - cost_before
            return self._result(GAVE_UP, run_steps=run_steps, run_cost=run_cost)

        except asyncio.CancelledError:
            return self._result(CANCELLED)
        except SolverStructuredStopError as stop:
            return self._result(
                stop.status,
                run_steps=self._step_count - steps_before,
                run_cost=self._cost_usd - cost_before,
            )
        except TimeoutError:
            previous = self._findings.strip()
            self._findings = (previous[:1950] + " | Solver attempt timed out") if previous else "Solver attempt timed out"
            if self._client:
                try:
                    await self._client.__aexit__(None, None, None)
                except Exception:
                    pass
                self._client = None
                self._session_id = None
            return self._result(
                TIMED_OUT,
                run_steps=self._step_count - steps_before,
                run_cost=self._cost_usd - cost_before,
            )
        except Exception as e:
            error_str = str(e)
            logger.error(f"[{self.agent_name}] Error: {e}", exc_info=True)
            previous = self._findings.strip()
            self._findings = (previous[:1950] + " | Solver error") if previous else f"Error: {e}"
            self.tracer.event("error", error=error_str)
            run_steps = self._step_count - steps_before
            run_cost = self._cost_usd - cost_before
            if is_quota_error(error_str):
                return self._result(QUOTA_ERROR, run_steps=run_steps, run_cost=run_cost)
            if is_provider_unavailable(error_str):
                return self._result(PROVIDER_UNAVAILABLE, run_steps=run_steps, run_cost=run_cost)
            return self._result(ERROR, run_steps=run_steps, run_cost=run_cost)
        finally:
            self._usage_ledger.finish()

    def bump(self, insights: str) -> None:
        self._bump_insights = insights
        self.loop_detector.reset()
        self.tracer.event("bump", insights_chars=len(insights))
        logger.info(f"[{self.agent_name}] Bumped with insights (session {self._session_id})")

    def _result(self, status: str, run_steps: int | None = None, run_cost: float | None = None) -> SolverResult:
        if self._confirmed and self._flag:
            status = FLAG_FOUND
        self.tracer.event(
            "finish", status=status, flag=self._flag, confirmed=self._confirmed,
            cost_usd=round(self._cost_usd, 4),
            run_id=str(getattr(self.settings, "challenge_run_id", "") or ""),
            evidence_logs=[self.tracer.evidence_log_path] if getattr(self.tracer, "evidence_log_path", "") else [],
            artifact_paths=list(getattr(self, "_artifact_paths", ())),
        )
        # Use per-run metrics if provided, so broken-solver detection works across bumps
        return SolverResult(
            flag=self._flag, status=status,
            findings_summary=self._findings[:2000],
            step_count=run_steps if run_steps is not None else self._step_count,
            cost_usd=run_cost if run_cost is not None else self._cost_usd,
            log_path=self.tracer.path,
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
        if self._client:
            try:
                await self._client.__aexit__(None, None, None)
            except Exception:
                pass
            self._client = None
        if self.sandbox:
            await self.sandbox.stop()

    def detach_sandbox(self) -> DockerSandbox | None:
        sandbox = self.sandbox
        self.sandbox = None
        return sandbox
