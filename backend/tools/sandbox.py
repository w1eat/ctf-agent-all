"""Pydantic AI tool wrappers — thin delegation to backend.tools.core."""

from pydantic_ai import RunContext

from backend.deps import SolverDeps
from backend.tools.core import (
    do_bash,
    do_check_findings,
    do_list_files,
    do_patch_file,
    do_pty_close,
    do_pty_read,
    do_pty_start,
    do_pty_write,
    do_read_file,
    do_web_fetch,
    do_webhook_create,
    do_webhook_get_requests,
    do_write_file,
)


async def bash(ctx: RunContext[SolverDeps], command: str, timeout_seconds: int = 60) -> str:
    """Execute a bash command inside the sandboxed Docker container.

    Distfiles are at /challenge/distfiles/ (read-only).
    Write generated/repaired files to /challenge/workspace/ (writable).
    Challenge services are reachable via host.docker.internal.
    Run `cat /tools.txt` to see all installed tools.
    """
    return await do_bash(ctx.deps.sandbox, command, timeout_seconds)


async def bash_checked(
    ctx: RunContext[SolverDeps],
    preflight_command: str,
    command: str,
    timeout_seconds: int = 60,
    preflight_timeout_seconds: int = 15,
) -> str:
    """Run a self-test, then the command only if the self-test exits successfully.

    Both stages run in the same sandbox but separate shells. Use this when a
    computation depends on a testable implementation, and make the self-test
    check an independent reference, boundary, or invariant when available.
    Passing a self-test only establishes the tested properties.
    """
    from backend.tools.checked import do_checked_bash

    return await do_checked_bash(ctx.deps.sandbox, preflight_command, command,
                                 timeout_seconds, preflight_timeout_seconds)


async def report_experiment(
    ctx: RunContext[SolverDeps], hypothesis_id: str, claim: str, test_id: str,
    outcome: str, observation: str, scope: str,
) -> str:
    """Record one scoped test of an important hypothesis and surface counterexamples.

    Outcomes are progress, no_new_evidence, candidate_rejected, or
    hypothesis_contradicted. Give a stable hypothesis ID and a distinct test ID;
    scope describes exactly what the result covers. Reports are unverified.
    """
    from backend.tools.hypothesis import do_report_experiment

    return await do_report_experiment(
        ctx.deps.hypothesis_tracker, ctx.deps.message_bus,
        getattr(ctx.deps, "agent_id", "") or ctx.deps.model_spec or "solver",
        ctx.deps.role, hypothesis_id=hypothesis_id, claim=claim, test_id=test_id,
        outcome=outcome, observation=observation, scope=scope,
        notify_coordinator=ctx.deps.notify_coordinator,
    )


async def report_candidate(ctx: RunContext[SolverDeps], flag: str, evidence: str = "") -> str:
    """Immediately report an unverified candidate and its observed source without submitting it."""
    from backend.tools.candidate import do_report_candidate

    return await do_report_candidate(ctx.deps.report_candidate, ctx.deps.notify_coordinator, flag, evidence)


async def verify_candidate(
    ctx: RunContext[SolverDeps],
    flag: str,
    data_flow_path: str,
    command: str,
    role: str = "delivery",
    verifier_name: str = "end-to-end",
    kind: str = "local",
    timeout_seconds: int = 120,
) -> str:
    """Run the runtime-owned end-to-end verifier and record its observed proof.

    Requires role='delivery', kind='local' or 'independent', a real command exiting 0
    that outputs the exact candidate flag, and data_flow_path pointing to a JSON array file
    where every object has keys: {"name": "...", "source": "...", "location": "...", "status": "observed"}.
    """
    from backend.tools.candidate import do_verify_candidate

    return await do_verify_candidate(
        ctx.deps.verify_candidate,
        flag,
        role=role,
        data_flow_path=data_flow_path,
        command=command,
        verifier_name=verifier_name,
        kind=kind,
        timeout_seconds=timeout_seconds,
    )


async def assign_experiment(ctx: RunContext[SolverDeps], target_agent_id: str, experiment: str) -> str:
    """Send a scoped distinguishing experiment to a specific active solver."""
    assign = getattr(ctx.deps, "assign_experiment", None)
    if assign is None:
        return "Experiment assignment is unavailable."
    return await assign(target_agent_id, experiment)


async def read_file(
    ctx: RunContext[SolverDeps],
    path: str,
    start_line: int | None = None,
    end_line: int | None = None,
) -> str:
    """Read a file from the container, optionally sliced by 1-indexed start_line/end_line."""
    return await do_read_file(ctx.deps.sandbox, path, start_line=start_line, end_line=end_line)


async def write_file(ctx: RunContext[SolverDeps], path: str, content: str) -> str:
    """Write a file into the container."""
    return await do_write_file(ctx.deps.sandbox, path, content)


async def patch_file(
    ctx: RunContext[SolverDeps],
    path: str,
    old_text: str,
    new_text: str,
    replace_all: bool = False,
) -> str:
    """Apply a local text replacement to a file inside the container without rewriting the whole file."""
    return await do_patch_file(ctx.deps.sandbox, path, old_text, new_text, replace_all=replace_all)


async def pty_start(ctx: RunContext[SolverDeps], session_id: str, command: str = "bash") -> str:
    """Start a persistent interactive tmux session in /challenge/workspace (for gdb, nc, REPL)."""
    return await do_pty_start(ctx.deps.sandbox, session_id, command=command)


async def pty_write(
    ctx: RunContext[SolverDeps],
    session_id: str,
    input_text: str,
    press_enter: bool = True,
    wait_seconds: float = 0.5,
) -> str:
    """Send input to an active PTY session and return captured terminal output."""
    return await do_pty_write(
        ctx.deps.sandbox, session_id, input_text, press_enter=press_enter, wait_seconds=wait_seconds
    )


async def pty_read(ctx: RunContext[SolverDeps], session_id: str, tail_lines: int = 150) -> str:
    """Read recent pane output from an active PTY session."""
    return await do_pty_read(ctx.deps.sandbox, session_id, tail_lines=tail_lines)


async def pty_close(ctx: RunContext[SolverDeps], session_id: str) -> str:
    """Terminate a persistent PTY session inside the container."""
    return await do_pty_close(ctx.deps.sandbox, session_id)


async def list_files(ctx: RunContext[SolverDeps], path: str = "/challenge/distfiles") -> str:
    """List files in a directory inside the container."""
    return await do_list_files(ctx.deps.sandbox, path)


async def check_findings(ctx: RunContext[SolverDeps]) -> str:
    """Check for new findings from other agents working on the same challenge.

    Call this periodically to see if siblings have discovered useful information.
    """
    return await do_check_findings(ctx.deps.message_bus, getattr(ctx.deps, "agent_id", "") or ctx.deps.model_spec)


async def notify_coordinator(ctx: RunContext[SolverDeps], message: str) -> str:
    """Send a message to the coordinator about a strategic discovery or request.

    Use this when you find something that affects the overall competition strategy,
    like discovering a flag format pattern, a shared vulnerability across challenges,
    or when you need help from other solvers.
    """
    if ctx.deps.notify_coordinator:
        try:
            await ctx.deps.notify_coordinator(message)
            return "Message sent to coordinator."
        except Exception as e:
            return f"Notification failed: {e}"
    return "No coordinator connected."


async def request_coordinator(ctx: RunContext[SolverDeps], message: str) -> str:
    """Request a concrete action or information from the coordinator and wait for its reply.

    Include the exact task and relevant observations. The result contains a request ID,
    a status, and the coordinator's response. A timeout does not prove an action failed.
    Never include credentials in the request.
    """
    from backend.coordination import call_coordinator

    return await call_coordinator(ctx.deps.request_coordinator, message)


async def check_coordinator_request(ctx: RunContext[SolverDeps], request_id: str = "") -> str:
    """Check a coordinator request by ID, or list this solver's requests if ID is empty.

    A claimed or unknown request may still have produced side effects. Inspect its
    result and platform records before requesting the same action again.
    """
    from backend.coordination import check_coordinator

    return await check_coordinator(ctx.deps.check_coordinator_request, request_id)


async def web_fetch(ctx: RunContext[SolverDeps], url: str, method: str = "GET", body: str = "") -> str:
    """Fetch a URL from the host. Useful for web challenges.

    Prefer bash+curl inside the sandbox for cookies/sessions.
    """
    return await do_web_fetch(url, method, body)


async def webhook_create(ctx: RunContext[SolverDeps]) -> str:
    """Create a webhook.site token for out-of-band HTTP callbacks (XSS, SSRF, bot challenges)."""
    return await do_webhook_create()


async def webhook_get_requests(ctx: RunContext[SolverDeps], uuid: str) -> str:
    """Retrieve HTTP requests received by a webhook.site token."""
    return await do_webhook_get_requests(uuid)
