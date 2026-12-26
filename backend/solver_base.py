"""Solver result type, status constants, and solver protocol — shared across all backends."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from backend.sandbox import DockerSandbox

# Status constants
FLAG_FOUND = "flag_found"
# A model-proposed flag is not a solved challenge until it is independently
# verified.  FLAG_FOUND is retained as a compatibility alias for platform
# confirmations and older solver implementations.
CANDIDATE_FOUND = "candidate_found"
VERIFIED = "verified"
REJECTED_CANDIDATE = "rejected_candidate"
TIMED_OUT = "timed_out"
BUDGET_EXHAUSTED = "budget_exhausted"
PROGRESS = "progress"
BLOCKED = "blocked"
NEEDS_INPUT = "needs_input"
GAVE_UP = "gave_up"
CANCELLED = "cancelled"
ERROR = "error"
QUOTA_ERROR = "quota_error"
PROVIDER_UNAVAILABLE = "provider_unavailable"

_TRANSIENT_PROVIDER_MARKERS = (
    "500 internal server error",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
    "connection failed",
    "httpconnectionfailed",
    "service temporarily unavailable",
    "no available channel",
)


_QUOTA_ERROR_MARKERS = (
    "quota",
    "rate limit",
    "rate_limit",
    "ratelimit",
    "too many requests",
    "overloaded",
    "usage limit",
    "usage_limit",
    "insufficient_quota",
    "capacity",
)
_HTTP_429_RE = re.compile(r"(?:^|\b)(?:http\s*|status\s*)?429(?:\b|$)", re.IGNORECASE)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


def is_provider_unavailable(error: str) -> bool:
    """Classify transport or model-channel failures suitable for fallback."""
    lowered = str(error).lower()
    return any(marker in lowered for marker in _TRANSIENT_PROVIDER_MARKERS)


def is_quota_error(error: str) -> bool:
    """Classify genuine quota/rate-limit errors without false-matching ordinary words."""
    lowered = str(error).lower()
    if any(marker in lowered for marker in _QUOTA_ERROR_MARKERS):
        return True
    return bool(_HTTP_429_RE.search(lowered))


def validate_challenge_package(challenge_dir: str, meta: Any) -> None:
    """Fail before Docker/model startup when the challenge package is incomplete."""
    from pathlib import Path

    from backend.prompts import list_distfiles

    has_files = bool(list_distfiles(challenge_dir))
    has_remote = bool(getattr(meta, "connection_info", "") or getattr(meta, "environment", None))
    mode = (getattr(meta, "challenge_mode", "") or "").lower()
    if mode in {"attachment", "hybrid"} and not has_files:
        raise RuntimeError("ChallengeNotReadyError: attachment package is empty")
    if mode == "remote" and not has_remote:
        raise RuntimeError("ChallengeNotReadyError: remote environment is missing")
    if mode in {"", "unknown"} and not has_files and not has_remote:
        raise RuntimeError(
            f"ChallengeNotReadyError: no attachment or environment for {getattr(meta, 'name', 'unknown')}; "
            f"expected {Path(challenge_dir) / 'distfiles'}"
        )


def extract_structured_output(text: str) -> dict[str, Any] | None:
    """Extract a SolverOutput-like JSON object from raw or markdown-fenced model output."""
    stripped = text.strip()
    if not stripped:
        return None
    candidates: list[str] = []
    if stripped.startswith("{"):
        candidates.append(stripped)
    for match in _FENCED_JSON_RE.finditer(stripped):
        candidates.append(match.group(1).strip())
    for raw in candidates:
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("type"), str):
            return parsed
    return None


# Flag confirmation markers from CTFd
CORRECT_MARKERS = ("CORRECT", "ALREADY SOLVED")


@dataclass
class SolverResult:
    flag: str | None
    status: str
    findings_summary: str
    step_count: int
    cost_usd: float
    log_path: str
    # Optional fields are appended to preserve compatibility with the original
    # six-field positional constructor used by integrations and tests.
    evidence: tuple[str, ...] = ()
    role: str = ""
    attempt_id: str = ""
    verified_by: tuple[str, ...] = ()
    total_cost_usd: float = 0.0
    solution_steps: tuple[str, ...] = ()
    exp_paths: tuple[str, ...] = ()
    exp_run_command: str = ""
    saved_exp_paths: tuple[str, ...] = ()
    model_spec: str = ""
    artifact_paths: tuple[str, ...] = ()
    saved_artifacts: tuple[dict, ...] = ()
    evidence_logs: tuple[str, ...] = ()
    artifact_issues: tuple[str, ...] = ()
    agent_id: str = ""

    @property
    def is_candidate(self) -> bool:
        """Whether this result proposes a flag without proving it."""
        return self.status in {CANDIDATE_FOUND, FLAG_FOUND} and bool(self.flag)

    @property
    def is_verified(self) -> bool:
        """Whether this result is safe to use as a final challenge result."""
        return self.status == VERIFIED or self.status == FLAG_FOUND and bool(self.verified_by)


class SolverProtocol(Protocol):
    """Common interface for all solver backends (Pydantic AI, Claude SDK, Codex)."""

    model_spec: str
    agent_id: str
    agent_name: str
    role: str
    sandbox: DockerSandbox | None

    async def start(self) -> None: ...
    async def run_until_done_or_gave_up(self) -> SolverResult: ...
    def bump(self, insights: str) -> None: ...
    def detach_sandbox(self) -> DockerSandbox | None: ...
    async def stop(self) -> None: ...
