"""Expose shared solver checks through Claude Agent SDK's MCP server."""

from __future__ import annotations


def make_claude_solver_checks_server(checked_fn, experiment_fn, candidate_fn):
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

    return create_sdk_mcp_server("solver_checks", tools=[bash_checked, report_experiment, report_candidate])
