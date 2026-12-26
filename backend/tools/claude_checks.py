"""Expose shared solver checks through Claude Agent SDK's MCP server."""

from __future__ import annotations


def make_claude_solver_checks_server(
    checked_fn, experiment_fn, candidate_fn, assignment_fn=None, verify_candidate_fn=None
):
    from claude_agent_sdk import create_sdk_mcp_server, tool

    @tool(
        "bash_checked",
        "Run a preflight, then run the command only on exit 0. The two shells share the sandbox but not shell state.",
        {"preflight_command": str, "command": str, "timeout_seconds": int, "preflight_timeout_seconds": int},
    )
    async def bash_checked(args: dict) -> dict:
        result = await checked_fn(args)
        return {"content": [{"type": "text", "text": result}]}

    @tool(
        "report_experiment",
        "Report a scoped, unverified hypothesis test and request review when contradicted or stalled.",
        {"hypothesis_id": str, "claim": str, "test_id": str, "outcome": str, "observation": str, "scope": str},
    )
    async def report_experiment(args: dict) -> dict:
        result = await experiment_fn(args)
        return {"content": [{"type": "text", "text": result}]}

    @tool(
        "report_candidate",
        "Immediately report an unverified candidate and its evidence without submitting it.",
        {"flag": str, "evidence": str},
    )
    async def report_candidate(args: dict) -> dict:
        result = await candidate_fn(args)
        return {"content": [{"type": "text", "text": result}]}

    @tool(
        "verify_candidate",
        "Run a runtime-owned end-to-end verifier with an observed data-flow and exact candidate output.",
        {
            "flag": str,
            "role": str,
            "data_flow_path": str,
            "command": str,
            "verifier_name": str,
            "kind": str,
            "timeout_seconds": int,
        },
    )
    async def verify_candidate(args: dict) -> dict:
        result = (
            await verify_candidate_fn(args)
            if verify_candidate_fn
            else "Candidate verification is unavailable."
        )
        return {"content": [{"type": "text", "text": result}]}

    @tool(
        "assign_experiment",
        "Assign a specific distinguishing test to an active solver agent.",
        {"target_agent_id": str, "experiment": str},
    )
    async def assign_experiment(args: dict) -> dict:
        result = await assignment_fn(args) if assignment_fn else "Experiment assignment is unavailable."
        return {"content": [{"type": "text", "text": result}]}

    return create_sdk_mcp_server(
        "solver_checks",
        tools=[bash_checked, report_experiment, report_candidate, verify_candidate, assign_experiment],
    )
