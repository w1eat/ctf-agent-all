"""Challenge-scoped browser chat tool for interactive CTF tasks."""

from __future__ import annotations

import json

from pydantic_ai import RunContext

from backend.deps import SolverDeps


async def interact_challenge(ctx: RunContext[SolverDeps], message: str) -> str:
    """Send one message to this challenge's browser chat and return its completed reply."""
    interact = getattr(ctx.deps.platform, "interact_challenge", None)
    if not callable(interact):
        return json.dumps({
            "status": "unavailable",
            "message": "The configured platform does not support challenge browser interaction.",
        }, ensure_ascii=False)
    result = await interact(ctx.deps.challenge_name, message, role=ctx.deps.role)
    return json.dumps(result, ensure_ascii=False)
