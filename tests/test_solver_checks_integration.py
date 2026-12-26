from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from backend.agents.codex_solver import SANDBOX_TOOLS, CodexSolver
from backend.agents.solver import _build_toolset
from backend.hypothesis_tracking import HypothesisTracker
from backend.message_bus import ChallengeMessageBus
from backend.prompts import ChallengeMeta, build_prompt
from backend.tools.core import do_confirm_submission, do_submit_flag
from backend.tools.sandbox import bash_checked, report_candidate, report_experiment


class Sandbox:
    container_id = "checks-container"

    def __init__(self):
        self.commands = []

    async def start(self):
        pass

    async def stop(self):
        pass

    async def exec(self, command, timeout_s=60):
        self.commands.append((command, timeout_s))
        return SimpleNamespace(stdout="x86_64" if command == "uname -m" else "", stderr="",
                               exit_code=1 if command == "selftest-fails" else 0)


def experiment(test_id, outcome="no_new_evidence"):
    return {
        "hypothesis_id": "curve", "claim": "the first curve matters", "test_id": test_id,
        "outcome": outcome, "observation": "one candidate failed", "scope": "only that candidate",
    }


@pytest.mark.asyncio
async def test_pydantic_tools_surface_review_to_solver_and_siblings():
    notifications = []

    async def notify(message):
        notifications.append(message)

    deps = SimpleNamespace(
        sandbox=Sandbox(), hypothesis_tracker=HypothesisTracker(), message_bus=ChallengeMessageBus(),
        model_spec="solver-a", role="primary", notify_coordinator=notify,
    )
    ctx = SimpleNamespace(deps=deps)
    for test_id in ("one", "two", "three"):
        result = json.loads(await report_experiment(ctx, **experiment(test_id)))
    assert result["review_requested"] and not result["report_verified"]
    assert "competing" in result["review_message"] or "discriminating" in result["review_message"]
    sibling = await deps.message_bus.check("solver-b")
    assert len(sibling) == 1 and sibling[0].event_type == "hypothesis_review"
    assert "only that candidate" in sibling[0].content and len(notifications) == 1

    duplicate = json.loads(await report_experiment(ctx, **experiment("three")))
    assert duplicate["status"] == "duplicate" and len(notifications) == 1
    output = await bash_checked(ctx, "selftest-fails", "expensive")
    assert "command skipped" in output
    assert deps.sandbox.commands == [("selftest-fails", 15)]


@pytest.mark.asyncio
async def test_pydantic_candidate_tool_uses_live_channel_without_submission():
    reported = []

    async def send(flag, evidence):
        reported.append((flag, evidence))
        return "Candidate reported as unverified."

    ctx = SimpleNamespace(deps=SimpleNamespace(report_candidate=send, notify_coordinator=None))
    assert "unverified" in await report_candidate(ctx, " FLAG{candidate} ", "target response")
    assert reported == [("FLAG{candidate}", "target response")]


@pytest.mark.asyncio
async def test_codex_dispatch_exposes_scoped_report_and_checked_execution():
    solver = CodexSolver.__new__(CodexSolver)
    solver.sandbox = Sandbox()
    solver.hypothesis_tracker = HypothesisTracker()
    solver.message_bus = ChallengeMessageBus()
    solver.model_spec = "codex/model"
    solver.role = "primary"
    solver.notify_coordinator = None
    solver.report_candidate = None
    names = {item["name"] for item in SANDBOX_TOOLS}
    assert {"bash_checked", "report_experiment", "report_candidate", "verify_candidate", "assign_experiment"} <= names

    rejected = json.loads(await solver._exec_tool("report_experiment", experiment("one", "candidate_rejected")))
    assert rejected["review_requested"] and rejected["hypothesis_status"] == "open"
    assert "Only the reported candidate or test" in rejected["review_message"]
    output = await solver._exec_tool("bash_checked", {"preflight_command": "selftest-fails", "command": "expensive"})
    assert "command skipped" in output and len(solver.sandbox.commands) == 1
    assert "No live candidate channel" in await solver._exec_tool("report_candidate", {"flag": "FLAG{x}"})
    assigned = []

    async def assign(target, test):
        assigned.append((target, test))
        return "queued"

    solver.assign_experiment = assign
    assert await solver._exec_tool("assign_experiment", {"target_agent_id": "worker-1", "experiment": "test layout"}) == "queued"
    assert assigned == [("worker-1", "test layout")]


@pytest.mark.asyncio
async def test_claude_exposes_checks_without_coordinator(tmp_path, monkeypatch):
    import claude_agent_sdk

    from backend.agents.claude_solver import ClaudeSolver
    from backend.cost_tracker import CostTracker

    handlers = {}
    options = {}

    def tool(name, _description, _schema):
        def decorate(fn):
            handlers[name] = fn
            return fn
        return decorate

    monkeypatch.setattr(claude_agent_sdk, "tool", tool)
    monkeypatch.setattr(claude_agent_sdk, "create_sdk_mcp_server", lambda name, tools: {"name": name, "tools": tools})
    monkeypatch.setattr("backend.agents.claude_solver.ClaudeAgentOptions", lambda **kwargs: SimpleNamespace(**kwargs))

    class Client:
        def __init__(self, *, options):
            self.options = options

        async def __aenter__(self):
            options["value"] = self.options
            return self

        async def __aexit__(self, *_args):
            pass

    monkeypatch.setattr("backend.agents.claude_solver.ClaudeSDKClient", Client)
    solver = ClaudeSolver(
        "claude-sdk/claude-opus-4-6", str(tmp_path),
        ChallengeMeta(name="demo", connection_info="https://example.test", challenge_mode="remote"),
        None, CostTracker(), SimpleNamespace(),
    )
    solver.sandbox = Sandbox()
    try:
        await solver.start()
        sdk_options = options["value"]
        assert "mcp__solver_checks__bash_checked" in sdk_options.allowed_tools
        assert "mcp__solver_checks__report_experiment" in sdk_options.allowed_tools
        assert "mcp__solver_checks__report_candidate" in sdk_options.allowed_tools
        assert "mcp__solver_checks__verify_candidate" in sdk_options.allowed_tools
        assert "mcp__solver_checks__assign_experiment" in sdk_options.allowed_tools
        assert "solver_checks" in sdk_options.mcp_servers
        hook = sdk_options.hooks["PreToolUse"][0].hooks[0]
        assert await hook({"hook_event_name": "PreToolUse", "tool_name": "mcp__solver_checks__report_experiment",
                           "tool_input": experiment("one")}, "call", None) == {}
        response = await handlers["report_experiment"](experiment("bad", "hypothesis_contradicted"))
        assert json.loads(response["content"][0]["text"])["review_requested"]
        response = await handlers["report_candidate"]({"flag": "FLAG{x}", "evidence": "target response"})
        assert "No live candidate channel" in response["content"][0]["text"]
        response = await handlers["verify_candidate"](
            {"flag": "FLAG{x}", "role": "delivery", "data_flow_path": "/flow.json", "command": "verify"}
        )
        assert "unavailable" in response["content"][0]["text"].lower()
        response = await handlers["assign_experiment"]({"target_agent_id": "worker", "experiment": "test"})
        assert "unavailable" in response["content"][0]["text"]
        response = await handlers["bash_checked"]({"preflight_command": "selftest-fails", "command": "expensive",
                                                   "timeout_seconds": 60, "preflight_timeout_seconds": 15})
        assert "command skipped" in response["content"][0]["text"]
        assert all(command != "expensive" for command, _ in solver.sandbox.commands)

        post_hook = sdk_options.hooks["PostToolUse"][0].hooks[0]
        warnings = []
        for index in range(6):
            call_id = f"poll-{index}"
            before = await hook({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                 "tool_input": {"command": "check job"}}, call_id, None)
            assert before["hookSpecificOutput"]["permissionDecision"] == "allow"
            after = await post_hook({"hook_event_name": "PostToolUse", "tool_name": "Bash",
                                     "tool_response": "pending"}, call_id, None)
            warnings.append(after.get("hookSpecificOutput", {}).get("additionalContext", ""))
        assert "same result repeatedly" in warnings[2]
        assert all(not value for value in warnings[3:])
    finally:
        await solver.stop()


def test_prompt_names_checks_for_each_solver_backend():
    meta = ChallengeMeta(name="demo")
    named = build_prompt(meta, [], has_named_tools=True)
    claude = build_prompt(meta, [], has_named_tools=False)
    assert "`report_experiment`" in named and "`bash_checked`" in named
    assert "`mcp__solver_checks__report_experiment`" in claude
    assert "`mcp__solver_checks__bash_checked`" in claude
    assert "`report_candidate`" in named and "`mcp__solver_checks__report_candidate`" in claude
    assert "`verify_candidate`" in named and "`mcp__solver_checks__verify_candidate`" in claude
    assert "do not wait for a full writeup" in named.lower()
    strategy = build_prompt(meta, [], role="strategy_analysis", agent_roster="- worker-1: recon")
    assert "`assign_experiment`" in strategy and "worker-1" in strategy


@pytest.mark.asyncio
async def test_only_an_observed_rejection_gets_scoped_review_guidance():
    class Platform:
        browser_submission = True

        async def submit_flag(self, _name, _flag):
            return SimpleNamespace(status="incorrect", display="INCORRECT")

        async def confirm_submission(self, _name, _flag, accepted, _reason):
            return SimpleNamespace(status="correct" if accepted else "incorrect", display="VERDICT")

    platform = Platform()
    rejected, confirmed = await do_submit_flag(platform, "demo", "FLAG{wrong}")
    assert not confirmed and rejected.startswith("INCORRECT") and "exact submitted candidate" in rejected
    rejected, confirmed = await do_confirm_submission(platform, "demo", "FLAG{wrong}", False, "page rejected")
    assert not confirmed and "competing explanation" in rejected
    accepted, confirmed = await do_confirm_submission(platform, "demo", "FLAG{right}", True, "page accepted")
    assert confirmed and accepted == "VERDICT"


def test_pydantic_toolset_registers_both_checks():
    deps = SimpleNamespace(platform=None, use_vision=False, analysis_gateway=None, knowledge_service=None)
    toolset = _build_toolset(deps)
    assert {"bash_checked", "report_experiment", "report_candidate", "verify_candidate", "assign_experiment"} <= set(toolset.tools)


@pytest.mark.asyncio
async def test_already_solved_does_not_confirm_an_unrelated_candidate():
    class Platform:
        browser_submission = True

        async def submit_flag(self, _name, _flag):
            return SimpleNamespace(status="already_solved", display="ALREADY SOLVED")

        def get_confirmed_flag(self, _name):
            return "FLAG{other}"

    display, confirmed = await do_submit_flag(Platform(), "demo", "FLAG{guess}")
    assert not confirmed
    assert display.startswith("SUBMISSION_OUTCOME_UNKNOWN")


@pytest.mark.asyncio
async def test_already_solved_confirms_only_the_platform_recorded_value():
    class Platform:
        browser_submission = True

        async def submit_flag(self, _name, _flag):
            return SimpleNamespace(status="already_solved", display="ALREADY SOLVED")

        def get_confirmed_flag(self, _name):
            return "FLAG{exact}"

    display, confirmed = await do_submit_flag(Platform(), "demo", "FLAG{exact}")
    assert confirmed and display == "ALREADY SOLVED"
