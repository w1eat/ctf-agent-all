"""CTCO native coordinator — LLM-agnostic coordinator using the shared competition event loop."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from backend.agents.codex_coordinator import COORDINATOR_SHELL_TOOL, COORDINATOR_TOOLS
from backend.agents.coordinator_core import (
    do_broadcast,
    do_bump_agent,
    do_check_artifact_receipt,
    do_check_artifact_submission,
    do_check_swarm_status,
    do_claim_solver_request,
    do_confirm_submission,
    do_coordinator_shell,
    do_discover_challenges,
    do_download_attachment,
    do_fetch_challenges,
    do_get_challenge_state,
    do_get_solve_status,
    do_import_download,
    do_kill_swarm,
    do_list_attachments,
    do_list_solver_requests,
    do_mark_needs_input,
    do_prepare_challenge,
    do_read_solver_trace,
    do_register_challenge,
    do_reply_to_solver_request,
    do_resolve_artifact_submission,
    do_retry_challenge_preparation,
    do_save_recipe,
    do_set_environment,
    do_spawn_swarm,
    do_start_environment,
    do_submit_flag,
)
from backend.agents.coordinator_loop import _cleanup_step, build_deps, run_event_loop
from backend.config import Settings
from backend.deps import CoordinatorDeps
from backend.platforms.base import BrowserToolProvider
from backend.runtime import UnifiedAgentRuntime
from backend.web.llm_brain import BrainConfig, LLMBrainClient, load_brain_config
from backend.web.store import WebUIStore

logger = logging.getLogger(__name__)

CTCO_COORDINATOR_PROMPT = """\
You are CTCO (CTF Coordinator Orchestrator) running a live CTF competition loop.
Maximize solved challenges cleanly and reliably using the coordinator tools:
- When browser tools are available (platform=auto), inspect the platform with browser_* tools,
  call discover_challenges with all observed challenges and credential-free sources, register
  unlocked challenges via register_challenge, start/attach environments via set_environment,
  and save credential-free submission/interaction recipes via save_recipe before spawning swarms.
- Fetch/inspect challenges, wait until get_challenge_state reports ready (or prepare_challenge),
  and spawn multi-model Solver Swarms within budget and concurrency limits.
- Prioritize SOLVER REQUEST events (claim_solver_request -> act -> reply_to_solver_request).
- Read solver traces when stuck and send targeted technical bumps or broadcasts.
- Always verify candidates before submitting; respect dry-run mode when submission is disabled.
- Keep turns concise and yield promptly so the event loop can process events and solver completions.
"""


def _convert_tool_spec(spec: dict[str, Any]) -> dict[str, Any]:
    params = spec.get("parameters") or spec.get("inputSchema") or {"type": "object", "properties": {}}
    return {
        "name": str(spec["name"]),
        "description": str(spec.get("description") or ""),
        "parameters": params,
    }


def _tool_schemas(
    full_access: bool,
    browser_provider: BrowserToolProvider | None = None,
) -> list[dict[str, Any]]:
    raw_specs: list[dict[str, Any]] = list(COORDINATOR_TOOLS)
    if full_access:
        raw_specs.append(COORDINATOR_SHELL_TOOL)
    if browser_provider is not None:
        raw_specs.extend(browser_provider.browser_tool_specs())
    seen: set[str] = set()
    schemas: list[dict[str, Any]] = []
    for spec in raw_specs:
        name = str(spec.get("name") or "")
        if not name or name in seen:
            continue
        seen.add(name)
        schemas.append(_convert_tool_spec(spec))
    return schemas


async def _dispatch_tool(deps: CoordinatorDeps, name: str, args: dict[str, Any]) -> str:
    if name == "fetch_challenges":
        return await do_fetch_challenges(deps)
    if name == "discover_challenges":
        return await do_discover_challenges(
            deps,
            args.get("challenges") or [],
            args.get("sources"),
            args.get("scan_complete") is True,
        )
    if name == "get_solve_status":
        return await do_get_solve_status(deps)
    if name == "register_challenge":
        raw_data = args.get("data")
        data: dict[str, Any] = (
            raw_data
            if isinstance(raw_data, dict)
            else {
                "name": str(args.get("challenge_name") or args.get("name") or ""),
                "category": str(args.get("category") or "misc"),
                "description": str(args.get("description") or ""),
                "connection_info": str(args.get("connection_info") or ""),
            }
        )
        return await do_register_challenge(deps, data)
    if name == "prepare_challenge":
        cid = str(args.get("challenge_id") or args.get("challenge_name") or "")
        return await do_prepare_challenge(deps, cid)
    if name == "get_challenge_state":
        return await do_get_challenge_state(deps, str(args.get("challenge_name") or ""))
    if name == "start_environment":
        return await do_start_environment(deps, str(args.get("challenge_name") or ""))
    if name == "set_environment":
        raw_env = args.get("data")
        env_data: dict[str, Any] = raw_env if isinstance(raw_env, dict) else {}
        return await do_set_environment(
            deps,
            str(args.get("challenge_name") or ""),
            env_data,
        )
    if name == "list_attachments":
        return await do_list_attachments(deps, str(args.get("challenge_name") or ""))
    if name == "download_attachment":
        return await do_download_attachment(
            deps,
            str(args.get("challenge_name") or ""),
            str(args.get("attachment_id") or ""),
        )
    if name == "mark_challenge_needs_input":
        return await do_mark_needs_input(
            deps,
            str(args.get("challenge_name") or ""),
            str(args.get("reason") or ""),
        )
    if name == "retry_challenge_preparation":
        return await do_retry_challenge_preparation(deps, str(args.get("challenge_name") or ""))
    if name == "import_latest_download":
        return await do_import_download(
            deps,
            str(args.get("challenge_name") or ""),
            str(args.get("filename") or ""),
        )
    if name == "save_recipe":
        raw_recipe = args.get("data")
        recipe_data: dict[str, Any] = raw_recipe if isinstance(raw_recipe, dict) else args
        return await do_save_recipe(deps, recipe_data)
    if name == "spawn_swarm":
        return await do_spawn_swarm(deps, str(args.get("challenge_name") or ""))
    if name == "check_swarm_status":
        return await do_check_swarm_status(deps, str(args.get("challenge_name") or ""))
    if name == "read_solver_trace":
        return await do_read_solver_trace(
            deps,
            str(args.get("challenge_name") or ""),
            str(args.get("model_spec") or ""),
            int(args.get("last_n") or 20),
        )
    if name == "bump_agent":
        return await do_bump_agent(
            deps,
            str(args.get("challenge_name") or ""),
            str(args.get("model_spec") or ""),
            str(args.get("insights") or args.get("guidance") or ""),
        )
    if name == "broadcast":
        return await do_broadcast(
            deps,
            str(args.get("challenge_name") or ""),
            str(args.get("message") or ""),
        )
    if name == "submit_flag":
        return await do_submit_flag(
            deps,
            str(args.get("challenge_name") or ""),
            str(args.get("flag") or ""),
        )
    if name == "confirm_submission":
        return await do_confirm_submission(
            deps,
            str(args.get("challenge_name") or ""),
            str(args.get("flag") or ""),
            bool(args.get("accepted")),
            str(args.get("reason") or ""),
        )
    if name == "check_artifact_submission":
        return await do_check_artifact_submission(deps, str(args.get("challenge_name") or ""))
    if name == "check_artifact_receipt":
        return await do_check_artifact_receipt(
            deps,
            str(args.get("challenge_name") or ""),
            str(args.get("submission_id") or ""),
        )
    if name == "resolve_artifact_submission":
        return await do_resolve_artifact_submission(
            deps,
            str(args.get("challenge_name") or ""),
            str(args.get("outcome") or ""),
            str(args.get("evidence") or ""),
        )
    if name == "kill_swarm":
        return await do_kill_swarm(deps, str(args.get("challenge_name") or ""))
    if name == "list_solver_requests":
        return await do_list_solver_requests(deps)
    if name == "claim_solver_request":
        return await do_claim_solver_request(
            deps,
            str(args.get("request_id") or ""),
            str(args.get("challenge_name") or ""),
            str(args.get("model_spec") or ""),
        )
    if name == "reply_to_solver_request":
        return await do_reply_to_solver_request(
            deps,
            str(args.get("request_id") or ""),
            str(args.get("challenge_name") or ""),
            str(args.get("model_spec") or ""),
            str(args.get("status") or "answered"),
            str(args.get("response") or args.get("result") or ""),
        )
    if name == "coordinator_shell":
        return await do_coordinator_shell(
            deps,
            str(args.get("command") or ""),
            str(args.get("cwd") or ""),
            timeout_seconds=float(args.get("timeout_seconds") or 120),
        )
    if name == "browser_status":
        getter = getattr(deps.platform, "browser_status", None)
        return json.dumps(await getter() if getter else {"supported": False}, ensure_ascii=False)
    if name == "browser_start":
        starter = getattr(deps.platform, "browser_start", None)
        return json.dumps(await starter() if starter else {"supported": False}, ensure_ascii=False)
    if name == "browser_restart":
        restarter = getattr(deps.platform, "browser_restart", None)
        return json.dumps(await restarter() if restarter else {"supported": False}, ensure_ascii=False)
    if name == "browser_close":
        closer = getattr(deps.platform, "browser_close", None)
        return json.dumps(await closer() if closer else {"supported": False}, ensure_ascii=False)
    if name.startswith("browser_") and isinstance(deps.platform, BrowserToolProvider):
        return await deps.platform.call_browser_tool(name, args)
    return f"Unknown coordinator tool: {name}"


async def run_ctco_coordinator(
    settings: Settings,
    model_specs: list[str],
    challenges_root: str = "challenges",
    no_submit: bool = True,
    coordinator_model: str | None = None,
    msg_port: int = 0,
) -> dict[str, Any]:
    """Run the competition event loop driven by CTCO's LLM-agnostic coordinator brain."""
    platform, cost_tracker, deps = build_deps(
        settings=settings,
        model_specs=model_specs,
        challenges_root=challenges_root,
        no_submit=no_submit,
    )
    deps.msg_port = msg_port
    store = WebUIStore()
    brain_cfg = load_brain_config(store)
    if coordinator_model and coordinator_model.strip():
        cm = coordinator_model.strip()
        if "/" in cm:
            cm = cm.split("/", 1)[1]
        brain_cfg = BrainConfig.model_validate({**brain_cfg.model_dump(), "model": cm})
    deps.coordinator_model_spec = f"{brain_cfg.provider}/{brain_cfg.model}"
    brain = LLMBrainClient(brain_cfg)
    run_tag = str(getattr(settings, "challenge_run_id", "") or "live")
    archive_path = Path(".runtime") / "transcripts" / f"ctco_coord_{run_tag}.jsonl"
    runtime = UnifiedAgentRuntime(
        brain=brain,
        brain_cfg=brain_cfg,
        spill_dir=Path(".runtime") / "tool_outputs",
        spill_display_prefix=".runtime/tool_outputs",
        archive_path=archive_path,
        archive_display_path=str(archive_path).replace("\\", "/"),
        auto_compaction=True,
        auto_compact_threshold_pct=72,
        max_inline_chars=8000,
    )
    tools: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []

    async def _exec_coord_tool(name: str, arguments: dict[str, Any], _call_id: str) -> str:
        return await _dispatch_tool(deps, name, arguments)

    from backend.agents.coordinator_loop import CoordinatorTurnError

    async def send_turn(message: str) -> None:
        history.append({"role": "user", "content": message})
        turn_error = ""
        async for ev in runtime.run_stream(
            system_prompt=CTCO_COORDINATOR_PROMPT,
            messages=history,
            tools=tools,
            execute_tool=_exec_coord_tool,
            reasoning_effort="medium",
            max_steps=24,
        ):
            if ev["event"] == "usage_update":
                u = ev["data"]
                cost_tracker.record_tokens(
                    "coordinator",
                    brain_cfg.model,
                    input_tokens=int(u.get("step_prompt_tokens") or 0),
                    output_tokens=int(u.get("step_completion_tokens") or 0),
                    cache_read_tokens=int(u.get("step_cached_prompt_tokens") or 0),
                    provider_spec=brain_cfg.provider,
                    duration_seconds=float(u.get("latency_ms") or 0) / 1000.0,
                )
            elif ev["event"] == "error":
                turn_error = str(ev["data"].get("message") or "CTCO coordinator brain error")
                logger.error("CTCO coordinator brain error: %s", turn_error)
            elif ev["event"] == "compacted":
                logger.info(
                    "[CTCO Coordinator] Auto-compacted context (archive=%s)",
                    ev["data"].get("archive_path"),
                )
            elif ev["event"] == "_done":
                res = ev["data"]
                if res.raw_error and not turn_error:
                    turn_error = str(res.raw_error)
                if res.content:
                    logger.info("[CTCO Coordinator] %s", res.content[:500])
        if turn_error:
            raise CoordinatorTurnError(turn_error)

    event_loop_started = False
    try:
        await platform.start()
        browser_provider = platform if isinstance(platform, BrowserToolProvider) else None
        tools = _tool_schemas(bool(settings.coordinator_full_access), browser_provider)
        event_loop_started = True
        return await run_event_loop(deps, platform, cost_tracker, send_turn)
    finally:
        if not event_loop_started:
            await _cleanup_step(deps.tracer, "platform.close", platform.close())
        if deps.tracer:
            deps.tracer.close()
