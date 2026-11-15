"""ChallengeSwarm — Parallel solvers racing on one challenge."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from backend.agents.solver import Solver
from backend.candidate_registry import CandidateRegistry, normalize_flag
from backend.cost_tracker import CostTracker
from backend.knowledge import KnowledgeQuery, KnowledgeStore, _clean_text, record_from_result
from backend.knowledge_service import KnowledgeService
from backend.local_knowledge import normalized_keywords
from backend.message_bus import ChallengeMessageBus, Finding
from backend.models import DEFAULT_MODELS, provider_from_spec
from backend.platforms.base import PlatformAdapter
from backend.prompts import ChallengeMeta, interactive_route_reasons, list_distfiles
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
    REJECTED_CANDIDATE,
    TIMED_OUT,
    VERIFIED,
    SolverProtocol,
    SolverResult,
)

if TYPE_CHECKING:
    from backend.config import Settings
    from backend.coordination import CoordinatorRequestBroker
    from backend.writeups import WriteupManager

logger = logging.getLogger(__name__)


# Quota fallback: map subscription-backed providers to API-backed equivalents
QUOTA_FALLBACK: dict[str, str] = {
    "claude-sdk/claude-opus-4-6": "bedrock/us.anthropic.claude-opus-4-6-v1",
    "claude-sdk/claude-opus-4-6/medium": "bedrock/us.anthropic.claude-opus-4-6-v1",
    "claude-sdk/claude-opus-4-6/max": "bedrock/us.anthropic.claude-opus-4-6-v1",
    "codex/gpt-5.4": "azure/gpt-5.4",
    "codex/gpt-5.4-mini": "azure/gpt-5.4-mini",
    "codex/gpt-5.3-codex-spark": "zen/gpt-5.3-codex-spark",
}


def _quota_fallback_spec(model_spec: str) -> str | None:
    return QUOTA_FALLBACK.get(model_spec)


def _technique_query(findings: str) -> str:
    """Extract stable technical terms without submitting raw findings to search."""
    rules = (
        (r"\b(?:postgresql|postgres|pgsql|pg_execute_server_program|pg_roles)\b", "PostgreSQL"),
        (r"\b(?:sqlstate|sqli|sql injection)\b|SQL注入|注入点", "SQL injection"),
        (r"\b(?:boolean|blind|true.false)\b|布尔|盲注", "boolean oracle"),
        (r"\bcopy\s+(?:(?:to|from)(?:\s*/\s*(?:to|from))?|(?:\.{3}|…)\s*(?:to|from))\s+program\b|server.side program|退出状态", "COPY TO PROGRAM exit status"),
        (r"\b(?:pg_has_role|role membership|superuser)\b|角色成员|权限检查", "role membership privileges"),
        (r"\bmysql\b", "MySQL"),
        (r"\bsqlite\b", "SQLite"),
        (r"\bssrf\b", "SSRF"),
        (r"\bssti\b", "SSTI"),
        (r"\bjwt\b", "JWT"),
        (r"\blfi\b|文件包含", "LFI"),
        (r"\brce\b|命令执行", "RCE"),
    )
    terms = [term for pattern, term in rules if re.search(pattern, findings, re.IGNORECASE)]
    return " ".join(terms[:4])


@dataclass
class ChallengeSwarm:
    """Parallel solvers racing on one challenge."""

    challenge_dir: str
    meta: ChallengeMeta
    platform: PlatformAdapter
    cost_tracker: CostTracker
    settings: Settings
    model_specs: list[str] = field(default_factory=lambda: list(DEFAULT_MODELS))
    no_submit: bool = False
    coordinator_inbox: asyncio.Queue | None = None
    coordination: CoordinatorRequestBroker | None = None
    analysis_gateway: object | None = None
    writeup_manager: WriteupManager | None = None
    event_tracer: object | None = None
    on_candidate: Callable[[str, str], None] | None = None
    on_candidate_is_user_delivery: bool = False
    on_candidate_rejected: Callable[[str, str], None] | None = None

    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    solvers: dict[str, SolverProtocol] = field(default_factory=dict)
    findings: dict[str, str] = field(default_factory=dict)
    auto_knowledge_queries: dict[str, set[str]] = field(default_factory=dict)
    winner: SolverResult | None = None
    confirmed_flag: str | None = None
    _confirmed_at: float | None = None
    _flag_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _submit_count: dict[str, int] = field(default_factory=dict)  # per-model wrong submission count
    _submitted_flags: set[str] = field(default_factory=set)  # dedup exact flags
    _last_submit_time: dict[str, float] = field(default_factory=dict)  # per-model last submit timestamp
    message_bus: ChallengeMessageBus = field(default_factory=ChallengeMessageBus)
    knowledge_store: KnowledgeStore = field(init=False, repr=False)
    knowledge_service: KnowledgeService = field(init=False, repr=False)
    knowledge_context: str = field(init=False, default="", repr=False)
    candidate_registry: CandidateRegistry = field(init=False, repr=False)
    _announced_candidates: set[str] = field(default_factory=set, repr=False)
    _rejected_candidates: dict[str, str] = field(default_factory=dict, repr=False)
    _rejected_times: dict[str, float] = field(default_factory=dict, repr=False)
    candidate_results: dict[str, SolverResult] = field(default_factory=dict, repr=False)
    _verification_tasks: dict[str, asyncio.Task] = field(default_factory=dict, repr=False)
    _review_queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=16), repr=False)
    _review_worker: asyncio.Task | None = field(default=None, repr=False)
    agent_states: dict[str, str] = field(default_factory=dict)
    agent_roles: dict[str, str] = field(default_factory=dict)
    agent_attempts: dict[str, int] = field(default_factory=dict)
    agent_last_activity: dict[str, float] = field(default_factory=dict)
    agent_operations: dict[str, str] = field(default_factory=dict)
    agent_operation_started: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        enabled = bool(getattr(self.settings, "knowledge_enabled", True))
        path = getattr(self.settings, "knowledge_db_path", ".runtime/knowledge.sqlite3")
        self.knowledge_store = KnowledgeStore(path, enabled=enabled)
        self.knowledge_service = KnowledgeService(self.settings, self.knowledge_store)
        query = KnowledgeQuery.from_meta(self.meta)
        query = replace(query, files=tuple(list_distfiles(self.challenge_dir)))
        self.knowledge_context = self.knowledge_service.initial_context(query)
        self.candidate_registry = CandidateRegistry(
            int(getattr(self.settings, "flag_verification_quorum", 2) or 2)
        )
        self.message_bus.on_event = self._on_message_bus_event
        self.agent_roles = self._assign_roles()

    def _on_message_bus_event(self, event: Finding) -> None:
        if event.event_type not in {"hypothesis_review", "candidate_rejected"}:
            return
        if event.event_type == "hypothesis_review" and event.role == "verifier":
            return
        if self.cancel_event.is_set() or not self.solvers:
            return
        model_spec = event.model if event.model in self.solvers else next(iter(self.solvers))
        try:
            self._review_queue.put_nowait((model_spec, event.content))
        except asyncio.QueueFull:
            logger.warning("[%s] Hypothesis review queue is full", self.meta.name)
            return
        if self._review_worker is None or self._review_worker.done():
            self._review_worker = asyncio.create_task(self._drain_reviews())

    async def _drain_reviews(self) -> None:
        while not self._review_queue.empty() and not self.cancel_event.is_set():
            model_spec, context = self._review_queue.get_nowait()
            try:
                await self._review_hypothesis(model_spec, context)
            finally:
                self._review_queue.task_done()

    async def _review_hypothesis(self, model_spec: str, context: str) -> None:
        reviewer = None
        reviewer_spec = f"{model_spec}#hypothesis-review"
        self.agent_states[reviewer_spec] = "reviewing"
        self.agent_roles[reviewer_spec] = "verifier"
        try:
            reviewer = self._create_solver(model_spec)
            self._track_solver(reviewer, reviewer_spec)
            reviewer.role = "verifier"
            if getattr(reviewer, "deps", None) is not None:
                reviewer.deps.role = "verifier"
                reviewer.deps.report_candidate = self._make_candidate_fn(reviewer_spec)
            if hasattr(reviewer, "report_candidate"):
                reviewer.report_candidate = self._make_candidate_fn(reviewer_spec)
            await reviewer.start()
            reviewer.bump(
                "Review this unverified finding. Identify the most consequential unsupported assumption, "
                "a plausible counterexample, and the cheapest distinguishing test. Inspect the actual "
                "script and local/remote differences where relevant. A rejected candidate does not "
                f"refute the whole clue. Report concrete evidence and limitations.\n\n{context}"
            )
            timeout = float(getattr(self.settings, "hypothesis_review_timeout_seconds", 60))
            async with asyncio.timeout(timeout):
                result = await self._run_attempt(reviewer)
            if result.flag and result.status in (CANDIDATE_FOUND, FLAG_FOUND, VERIFIED):
                await self._announce_candidate(result.flag, reviewer_spec, evidence=result.evidence,
                                               start_verification=False)
            if result.findings_summary:
                await self.message_bus.post_event(
                    reviewer_spec, "review_finding", result.findings_summary[:1000],
                    role="verifier", evidence=result.evidence,
                )
                await self._make_notify_fn(reviewer_spec)(f"Hypothesis review: {result.findings_summary[:1000]}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("[%s/%s] Hypothesis review failed: %s", self.meta.name, model_spec, exc)
        finally:
            self.agent_states[reviewer_spec] = "finished"
            if reviewer is not None:
                try:
                    await reviewer.stop()
                except Exception:
                    logger.warning("[%s] Could not stop hypothesis reviewer", self.meta.name, exc_info=True)

    async def _monitor_hypotheses(self, solver: SolverProtocol) -> None:
        interval = float(getattr(self.settings, "hypothesis_review_interval_seconds", 300))
        tracker = getattr(solver, "hypothesis_tracker", None)
        if tracker is None and getattr(solver, "deps", None) is not None:
            tracker = getattr(solver.deps, "hypothesis_tracker", None)
        if interval <= 0 or tracker is None or getattr(solver, "role", "") == "verifier":
            return
        while not self.cancel_event.is_set():
            await asyncio.sleep(max(0.05, min(30.0, interval / 4)))
            for review in tracker.overdue_reviews(interval):
                summary = (
                    f"Unverified hypothesis: {review['claim']} | Scope: {review['scope']} | "
                    f"Observation: {review['observation']} | {review['review_message']}"
                )
                await self.message_bus.post_event(review["source"], "hypothesis_review", summary)
                await self._make_notify_fn(review["source"])(summary)

    def _assign_roles(self) -> dict[str, str]:
        """Assign complementary initial roles deterministically."""
        if len(self.model_specs) == 1:
            return {self.model_specs[0]: "primary_analysis"}
        category = (self.meta.category or "").lower()
        if category in {"pwn", "reverse", "binary"} or category in {"web", "mobile", "blockchain"}:
            roles = ["recon", "primary_analysis", "static_analysis", "dynamic_exploit", "verifier"]
        else:
            roles = ["recon", "primary_analysis", "alternative_path", "verifier"]
        assigned = {}
        for index, spec in enumerate(self.model_specs):
            role = roles[index % len(roles)]
            if index >= len(roles) and role == "primary_analysis":
                role = "alternative_path"
            assigned[spec] = role
        return assigned

    def _is_interactive_challenge(self) -> bool:
        return bool(interactive_route_reasons(self.meta))

    def _create_solver(self, model_spec: str):
        """Create the right solver type based on provider.

        - claude-sdk/* → ClaudeSolver (Claude Agent SDK, subscription-first)
        - codex/* → CodexSolver (Codex App Server, subscription-first)
        - bedrock/*, azure/*, zen/*, google/* → Pydantic AI Solver (API)
        """
        provider = provider_from_spec(model_spec)

        def _submit_fn(flag): return self.try_submit_flag(flag, model_spec)
        _notify = self._make_notify_fn(model_spec)
        _request = self._make_request_fn(model_spec)
        _check_request = self._make_check_request_fn(model_spec)

        if provider == "claude-sdk":
            from backend.agents.claude_solver import ClaudeSolver
            return self._track_solver(ClaudeSolver(
                model_spec=model_spec,
                challenge_dir=self.challenge_dir,
                meta=self.meta,
                platform=self.platform,
                cost_tracker=self.cost_tracker,
                settings=self.settings,
                cancel_event=self.cancel_event,
                no_submit=self.no_submit,
                submit_fn=_submit_fn,
                confirmation_fn=self.record_confirmed_flag,
                rejection_fn=self.record_rejected_candidate,
                message_bus=self.message_bus,
                notify_coordinator=_notify,
                report_candidate=self._make_candidate_fn(model_spec),
                request_coordinator=_request,
                check_coordinator_request=_check_request,
                knowledge_context=self.knowledge_context,
                knowledge_service=self.knowledge_service,
                analysis_gateway=self.analysis_gateway,
            ), model_spec)

        if provider == "codex":
            from backend.agents.codex_solver import CodexSolver
            return self._track_solver(CodexSolver(
                model_spec=model_spec,
                challenge_dir=self.challenge_dir,
                meta=self.meta,
                platform=self.platform,
                cost_tracker=self.cost_tracker,
                settings=self.settings,
                cancel_event=self.cancel_event,
                no_submit=self.no_submit,
                submit_fn=_submit_fn,
                confirmation_fn=self.record_confirmed_flag,
                rejection_fn=self.record_rejected_candidate,
                message_bus=self.message_bus,
                notify_coordinator=_notify,
                report_candidate=self._make_candidate_fn(model_spec),
                request_coordinator=_request,
                check_coordinator_request=_check_request,
                knowledge_context=self.knowledge_context,
                knowledge_service=self.knowledge_service,
                analysis_gateway=self.analysis_gateway,
            ), model_spec)

        return self._create_pydantic_solver(model_spec)

    def _mark_activity(self, model_spec: str, operation: str) -> None:
        now = time.time()
        if self.agent_operations.get(model_spec) != operation:
            self.agent_operation_started[model_spec] = now
        self.agent_operations[model_spec] = operation
        self.agent_last_activity[model_spec] = now

    def _track_solver(self, solver, model_spec: str):
        solver.agent_name = f"{self.meta.name}/{model_spec}"
        if tracer := getattr(solver, "tracer", None):
            tracer.activity_callback = lambda operation: self._mark_activity(model_spec, operation)
        self.agent_operations.setdefault(model_spec, "pending")
        self.agent_operation_started.setdefault(model_spec, time.time())
        return solver

    def _make_notify_fn(self, model_spec: str):
        """Create a callback that pushes solver messages to the coordinator inbox."""
        async def _notify(message: str) -> bool:
            if self.coordinator_inbox is not None:
                try:
                    self.coordinator_inbox.put_nowait(
                        f"[{self.meta.name}/{model_spec}] {message}"
                    )
                except asyncio.QueueFull:
                    logger.warning("[%s/%s] Coordinator inbox is full", self.meta.name, model_spec)
                    return False
                if self.coordination is not None:
                    try:
                        self.coordination.wake()
                    except Exception:
                        logger.exception("Could not wake coordinator")
                return True
            return False
        return _notify

    def _make_candidate_fn(self, model_spec: str):
        async def _report(flag: str, evidence: str = "") -> str:
            if not normalize_flag(flag):
                return "Empty candidate — nothing reported."
            if normalize_flag(flag) in self._rejected_candidates:
                return "This exact candidate was rejected by the platform; review its derivation."
            announced = await self._announce_candidate(flag, model_spec, evidence=(evidence,) if evidence else ())
            if announced:
                return "Candidate reported as unverified."
            if normalize_flag(flag) in self._announced_candidates:
                return "Candidate already reported; evidence updated."
            return "No live candidate delivery; return the candidate and evidence in your result."
        return _report

    async def _announce_candidate(
        self, flag: str, model_spec: str, *, method: str = "", evidence: tuple[str, ...] = (),
        start_verification: bool = True,
    ) -> bool:
        candidate = normalize_flag(flag)
        if not candidate:
            return False
        record = self.candidate_registry.propose(candidate, model_spec, method=method, evidence=evidence)
        assert record is not None
        if record.platform_rejected_at is None:
            record.platform_rejected_at = self._rejected_times.get(candidate)
        if self.confirmed_flag == candidate and record.platform_confirmed_at is None:
            record.platform_confirmed_at = self._confirmed_at
        if candidate in self._rejected_candidates:
            self.candidate_registry.verify(
                candidate, "platform", accepted=False, evidence=(self._rejected_candidates[candidate],),
            )
            return False
        if candidate in self._announced_candidates:
            return False
        self._announced_candidates.add(candidate)
        callback_delivered = False
        if self.on_candidate is not None:
            try:
                self.on_candidate(candidate, model_spec)
                callback_delivered = True
                record.candidate_callback_at = time.time()
                if self.on_candidate_is_user_delivery:
                    record.user_notified_at = record.candidate_callback_at
            except Exception:
                logger.exception("[%s/%s] Candidate notification failed", self.meta.name, model_spec)
        label = "Flag (platform confirmed)" if self.confirmed_flag == candidate else "Flag candidate (unverified)"
        message = f"{label}: {candidate}"
        if evidence:
            message += f" | Reported evidence: {evidence[0][:500]}"
        coordinator_delivered = await self._make_notify_fn(model_spec)(message)
        if coordinator_delivered:
            record.coordinator_forwarded_at = time.time()
        self._trace_candidate_timing(record, "candidate_reported")
        if (start_verification and model_spec in self.solvers
                and not self._is_interactive_challenge() and "#verifier" not in model_spec):
            self._start_candidate_verification(candidate, model_spec, evidence)
        await self.message_bus.post_event(
            model_spec, "candidate", message,
            role=self.agent_roles.get(model_spec, ""), evidence=evidence,
        )
        if not callback_delivered and not coordinator_delivered:
            self._announced_candidates.discard(candidate)
            return False
        return True

    def _trace_candidate_timing(self, record, stage: str) -> None:
        solver = self.solvers.get(record.first_source)
        tracer = self.event_tracer or getattr(solver, "tracer", None)
        if tracer is not None:
            try:
                tracer.event(
                    "candidate_timing", stage=stage, challenge=self.meta.name,
                    candidate_id=hashlib.sha256(record.flag.encode("utf-8")).hexdigest()[:16],
                    first_candidate_at=record.created_at,
                    coordinator_forwarded_at=record.coordinator_forwarded_at,
                    candidate_callback_at=record.candidate_callback_at,
                    user_notified_at=record.user_notified_at,
                    platform_confirmed_at=record.platform_confirmed_at,
                    platform_rejected_at=record.platform_rejected_at,
                )
            except Exception:
                logger.exception("Could not trace candidate timing for %s", self.meta.name)

    def _start_candidate_verification(
        self, flag: str, model_spec: str, evidence: tuple[str, ...]
    ) -> asyncio.Task:
        task = self._verification_tasks.get(flag)
        if task is None:
            task = asyncio.create_task(self._run_independent_verifier(model_spec, flag, evidence))
            self._verification_tasks[flag] = task
        return task

    async def record_rejected_candidate(self, flag: str, evidence: str) -> None:
        """Record an observed platform rejection of this exact candidate only."""
        candidate = normalize_flag(flag)
        if not candidate:
            return
        reason = str(evidence)[:1000]
        already_reported = candidate in self._rejected_candidates
        self._rejected_candidates[candidate] = reason
        self._rejected_times.setdefault(candidate, time.time())
        if candidate in self.candidate_registry.records:
            record = self.candidate_registry.verify(candidate, "platform", accepted=False, evidence=(reason,))
            if record is not None and record.platform_rejected_at is None:
                record.platform_rejected_at = self._rejected_times[candidate]
                self._trace_candidate_timing(record, "platform_rejected")
        if already_reported:
            return
        summary = (
            f"Exact candidate rejected: {candidate}. Review its derivation and competing explanations; "
            "do not discard the whole clue based only on this rejection."
        )
        await self.message_bus.post_event("platform", "candidate_rejected", summary, evidence=(reason,))
        await self._make_notify_fn("platform")(summary)
        if self.on_candidate_rejected is not None:
            try:
                self.on_candidate_rejected(candidate, "platform")
            except Exception:
                logger.exception("[%s] Rejection notification failed", self.meta.name)

    def _make_request_fn(self, model_spec: str):
        if self.coordination is None:
            return None

        async def _request(message: str) -> dict[str, str]:
            assert self.coordination is not None
            return await self.coordination.request(
                self.meta.name,
                model_spec,
                message,
                timeout_seconds=float(getattr(self.settings, "solver_coordinator_request_timeout_seconds", 300)),
                cancel_event=self.cancel_event,
            )

        return _request

    def _make_check_request_fn(self, model_spec: str):
        if self.coordination is None:
            return None

        async def _check(request_id: str):
            assert self.coordination is not None
            return self.coordination.check(self.meta.name, model_spec, request_id)

        return _check

    def _create_pydantic_solver(self, model_spec: str, sandbox=None, owns_sandbox: bool | None = None) -> Solver:
        """Create a Pydantic AI solver. Pass sandbox to reuse an existing container (quota fallback)."""
        solver = Solver(
            model_spec=model_spec,
            challenge_dir=self.challenge_dir,
            meta=self.meta,
            platform=self.platform,
            cost_tracker=self.cost_tracker,
            settings=self.settings,
            cancel_event=self.cancel_event,
            sandbox=sandbox,
            owns_sandbox=owns_sandbox,
            knowledge_context=self.knowledge_context,
            knowledge_service=self.knowledge_service,
            analysis_gateway=self.analysis_gateway,
        )
        solver.deps.message_bus = self.message_bus
        solver.deps.model_spec = model_spec
        solver.deps.no_submit = self.no_submit
        solver.deps.submit_fn = lambda flag: self.try_submit_flag(flag, model_spec)
        solver.deps.confirmed_fn = self.record_confirmed_flag
        solver.deps.rejected_fn = self.record_rejected_candidate
        solver.deps.notify_coordinator = self._make_notify_fn(model_spec)
        solver.deps.report_candidate = self._make_candidate_fn(model_spec)
        solver.deps.request_coordinator = self._make_request_fn(model_spec)
        solver.deps.check_coordinator_request = self._make_check_request_fn(model_spec)
        solver.deps.analysis_gateway = self.analysis_gateway
        return self._track_solver(solver, model_spec)

    def _gather_sibling_insights(self, exclude_model: str) -> str:
        parts: list[str] = []
        for model, finding in self.findings.items():
            if model != exclude_model and finding:
                role = self.agent_roles.get(model, "agent")
                parts.append(f"[{model}/{role}]: {finding}")
        return "\n\n".join(parts) if parts else "No sibling insights available yet."

    # Escalating cooldowns after incorrect submissions (per model)
    SUBMISSION_COOLDOWNS = [0, 30, 120, 300, 600]  # 0s, 30s, 2min, 5min, 10min

    async def try_submit_flag(self, flag: str, model_spec: str) -> tuple[str, bool]:
        """Cooldown-gated, deduplicated flag submission. Returns (display, is_confirmed)."""
        async with self._flag_lock:
            normalized = flag.strip()
            if self.confirmed_flag:
                if normalized == self.confirmed_flag:
                    return f"ALREADY SOLVED — flag already confirmed: {self.confirmed_flag}", True
                return "ALREADY SOLVED — a different flag was confirmed for this challenge.", False

            # Dedup exact flags across all models
            if normalized in self._submitted_flags:
                if normalized in self._rejected_candidates:
                    return "INCORRECT — already tried this exact flag.", False
                return "SUBMISSION_PENDING — inspect the previous outcome before retrying this exact flag.", False

            # Escalating cooldown after incorrect submissions
            wrong_count = self._submit_count.get(model_spec, 0)
            cooldown_idx = min(wrong_count, len(self.SUBMISSION_COOLDOWNS) - 1)
            cooldown = self.SUBMISSION_COOLDOWNS[cooldown_idx]
            if cooldown > 0:
                last_time = self._last_submit_time.get(model_spec, 0)
                elapsed = time.monotonic() - last_time
                if elapsed < cooldown:
                    remaining = int(cooldown - elapsed)
                    return (
                        f"COOLDOWN — wait {remaining}s before submitting again. "
                        f"You have {wrong_count} incorrect submissions. "
                        "Use this time to do deeper analysis and verify your flag.",
                        False,
                    )

            from backend.tools.core import do_submit_flag
            display, is_confirmed = await do_submit_flag(
                self.platform, self.meta.name, flag, self.record_rejected_candidate,
            )
            # Configuration/transport failures never reached the platform. Do not
            # poison deduplication or impose an incorrect-submission cooldown.
            if display.startswith((
                "submit_flag error:", "Flag submission is disabled", "Empty flag", "DRY RUN",
            )):
                return display, False

            self._submitted_flags.add(normalized)
            if is_confirmed:
                self.record_confirmed_flag(normalized)
            elif not display.startswith(("SUBMISSION_PENDING", "SUBMISSION_OUTCOME_UNKNOWN")):
                self._submit_count[model_spec] = wrong_count + 1
                self._last_submit_time[model_spec] = time.monotonic()
            return display, is_confirmed

    def record_confirmed_flag(self, flag: str) -> None:
        """Record the platform's accepted verdict from a later confirmation tool call."""
        normalized = normalize_flag(flag)
        if not normalized:
            return
        if self.confirmed_flag and self.confirmed_flag != normalized:
            logger.warning("Platform confirmation disagreed with an already confirmed flag for %s", self.meta.name)
            return
        if self._confirmed_at is None:
            self._confirmed_at = time.time()
        self.confirmed_flag = normalized
        self._rejected_candidates.pop(normalized, None)
        if normalized in self.candidate_registry.records:
            record = self.candidate_registry.verify(normalized, "platform", accepted=True, evidence=("Platform confirmed",))
            if record is not None and record.platform_confirmed_at is None:
                record.platform_confirmed_at = self._confirmed_at
                self._trace_candidate_timing(record, "platform_confirmed")
        self._submitted_flags.add(normalized)

    async def _run_solver(self, model_spec: str) -> SolverResult | None:
        solver = self._create_solver(model_spec)
        tracer = getattr(solver, "tracer", None)
        if tracer:
            reasons = interactive_route_reasons(self.meta)
            has_coordinator = self.coordination is not None
            tracer.event("solver_route", route="browser_chat" if reasons and has_coordinator else "standard",
                         reasons=reasons, has_coordinator=has_coordinator)
        if tracer and self.knowledge_service.initial_context_audit:
            tracer.event("knowledge_initial_context", **self.knowledge_service.initial_context_audit)
        solver.role = self.agent_roles.get(model_spec, "primary_analysis")
        if getattr(solver, "deps", None) is not None:
            solver.deps.role = solver.role
        self.solvers[model_spec] = solver
        self.agent_states[model_spec] = "starting"
        self.agent_last_activity[model_spec] = time.time()

        try:
            result, final_solver = await self._run_solver_loop(solver, model_spec)
            solver = final_solver
            return result
        except Exception as e:
            if "ChallengeNotReadyError" in str(e):
                result = SolverResult(
                    flag=None,
                    status=BLOCKED,
                    findings_summary=str(e),
                    step_count=0,
                    cost_usd=0.0,
                    log_path=getattr(getattr(solver, "tracer", None), "path", ""),
                )
                self.findings[model_spec] = result.findings_summary
                return result
            logger.error(f"[{self.meta.name}/{model_spec}] Fatal: {e}", exc_info=True)
            return None
        finally:
            self.agent_states[model_spec] = "finished" if not self.cancel_event.is_set() else "cancelled"
            await solver.stop()

    async def _run_solver_loop(
        self, solver: SolverProtocol, model_spec: str
    ) -> tuple[SolverResult, SolverProtocol]:
        """Inner loop: start → run → bump → run → ..."""
        bump_count = 0
        consecutive_errors = 0
        attempt_count = 0
        max_attempts = int(getattr(self.settings, "max_attempts_per_challenge", 3))
        result = SolverResult(
            flag=None, status=CANCELLED, findings_summary="",
            step_count=0, cost_usd=0.0, log_path="",
        )
        self._mark_activity(model_spec, "starting")
        await solver.start()
        self.agent_states[model_spec] = "running"

        while not self.cancel_event.is_set():
            self.agent_attempts[model_spec] = attempt_count + 1
            self.agent_last_activity[model_spec] = time.time()
            result = await self._run_attempt(solver)
            self.agent_last_activity[model_spec] = time.time()
            if not result.model_spec:
                result = replace(result, model_spec=solver.model_spec)

            # Deliver a candidate before artifact capture, writeup or verification.
            if result.status in (CANDIDATE_FOUND, FLAG_FOUND, VERIFIED) and result.flag and normalize_flag(result.flag):
                if result.status == CANDIDATE_FOUND:
                    self.candidate_results[normalize_flag(result.flag)] = result
                await self._announce_candidate(
                    result.flag, model_spec, method=result.findings_summary[:500], evidence=result.evidence,
                    start_verification=result.status == CANDIDATE_FOUND,
                )

            # The sandbox workspace is removed by solver.stop(). Preserve only
            # explicitly registered EXP files while its host bind is still live.
            if result.flag and result.exp_paths and result.status in (CANDIDATE_FOUND, FLAG_FOUND, VERIFIED):
                try:
                    from backend.writeups import capture_exp_files

                    saved = capture_exp_files(
                        self.challenge_dir,
                        solver.sandbox,
                        result.exp_paths,
                        result.flag,
                        solver.model_spec,
                    )
                    result = replace(result, saved_exp_paths=tuple(saved))
                except Exception as exc:
                    logger.warning(
                        "[%s/%s] Failed to preserve EXP files: %s",
                        self.meta.name,
                        model_spec,
                        exc,
                    )

            if result.flag and result.artifact_paths and result.status in (CANDIDATE_FOUND, FLAG_FOUND, VERIFIED):
                from backend.writeup_evidence import capture_artifact_files

                artifacts, issues = capture_artifact_files(
                    self.challenge_dir, solver.sandbox, result.artifact_paths,
                    source=solver.model_spec,
                    run_id=str(getattr(self.settings, "challenge_run_id", "") or ""),
                )
                result = replace(result, saved_artifacts=tuple(artifacts), artifact_issues=tuple(issues))

            # A proposed flag is sufficient to start writing. Do this before
            # the (possibly long-running) independent verifier; the writeup
            # itself labels the flag as unconfirmed until stronger evidence arrives.
            if result.status == CANDIDATE_FOUND and result.flag and self.writeup_manager:
                try:
                    await self.writeup_manager.record_and_schedule(
                        self.challenge_dir,
                        self.meta,
                        result.flag.strip(),
                        "candidate_found",
                        solver_result=result,
                        model_spec=(getattr(self.settings, "writeup_model_spec", "")
                                    or result.model_spec or model_spec),
                    )
                except Exception:
                    logger.exception("[%s/%s] Could not queue candidate writeup", self.meta.name, model_spec)

            max_cost = float(getattr(self.settings, "solver_max_cost_usd", 0) or 0)
            observed_cost = max(result.cost_usd, result.total_cost_usd)
            if max_cost and observed_cost >= max_cost and result.status not in (FLAG_FOUND, VERIFIED):
                result = replace(
                    result,
                    status=BUDGET_EXHAUSTED,
                    findings_summary=(result.findings_summary + " | Cost budget exhausted")[:2000],
                )

            # A zero-work quota failure is an infrastructure handoff, not a solving attempt.
            if not (
                result.status == QUOTA_ERROR
                and result.step_count == 0
                and result.cost_usd == 0
            ):
                attempt_count += 1

            record = record_from_result(
                self.meta,
                result,
                model_spec,
                confirmed=bool(
                    self.confirmed_flag
                    and result.flag
                    and result.flag.strip() == self.confirmed_flag
                ),
            )
            if record:
                inserted = self.knowledge_store.remember(record)
                if inserted:
                    logger.info(
                        "[%s/%s] Stored solving knowledge (%s)",
                        self.meta.name,
                        model_spec,
                        record.outcome,
                    )

            # Only broadcast useful findings — skip errors and broken solvers
            if (result.status not in (ERROR, QUOTA_ERROR)
                    and not (result.step_count == 0 and result.cost_usd == 0)
                    and result.findings_summary
                    and not result.findings_summary.startswith(("Error:", "Turn failed:"))):
                self.findings[model_spec] = result.findings_summary
                await self.message_bus.post_event(
                    model_spec,
                    "finding",
                    result.findings_summary[:1000],
                    role=self.agent_roles.get(model_spec, ""),
                    evidence=result.evidence,
                )

            if result.status in (CANDIDATE_FOUND,) and result.flag:
                if self._is_interactive_challenge():
                    # A fresh model session still sees the same per-instance browser state;
                    # that is not independent evidence. Only a visible platform verdict can
                    # promote an interactive candidate to FLAG_FOUND.
                    self.candidate_registry.verify(
                        result.flag, model_spec, accepted=None, evidence=result.evidence,
                    )
                    self.agent_states[model_spec] = "candidate_pending_platform_confirmation"
                else:
                    # A model's proposal and another model's agreement are
                    # observations, not proof their evidence is independent.
                    self.candidate_registry.verify(
                        result.flag,
                        model_spec,
                        accepted=None,
                        evidence=result.evidence,
                    )
                    task = self._verification_tasks.get(normalize_flag(result.flag))
                    if task is None:
                        task = self._start_candidate_verification(
                            normalize_flag(result.flag), model_spec, result.evidence
                        )
                    await task
                    self.agent_states[model_spec] = "candidate_pending_verification"
                if self.confirmed_flag == normalize_flag(result.flag):
                    result = replace(result, status=FLAG_FOUND)

            if result.status in (FLAG_FOUND, VERIFIED):
                self.cancel_event.set()
                self.winner = result
                self.agent_states[model_spec] = "won"
                logger.info(
                    f"[{self.meta.name}] Flag found by {model_spec}: {result.flag}"
                )
                return result, solver

            if result.status == CANDIDATE_FOUND:
                # Continue with a bounded new attempt so the proposing solver
                # can produce verification evidence, while other solvers run.
                result = replace(result, status=GAVE_UP)

            if result.status in (BLOCKED, NEEDS_INPUT):
                logger.warning("[%s] Solver blocked: %s", self.meta.name, result.findings_summary)
                notify = self._make_notify_fn(model_spec)
                await notify(
                    f"Solver ended with {result.status}: {result.findings_summary[:500]}"
                )
                return result, solver

            if result.status == CANCELLED:
                break

            # Quota exhaustion: fall back to API-backed Pydantic AI solver
            if result.status == QUOTA_ERROR:
                fallback_spec = _quota_fallback_spec(model_spec)
                if fallback_spec:
                    logger.warning(
                        f"[{self.meta.name}/{model_spec}] Quota exhausted — falling back to {fallback_spec}"
                    )
                    existing_sandbox = solver.detach_sandbox()
                    await solver.stop()
                    solver = self._create_pydantic_solver(fallback_spec, sandbox=existing_sandbox, owns_sandbox=True)
                    solver.role = self.agent_roles.get(model_spec, "primary_analysis")
                    solver.deps.role = solver.role
                    self.solvers[model_spec] = solver
                    await solver.start()
                    attempt_count = 0
                    continue
                # No fallback available, treat as error
                break

            if result.status in (GAVE_UP, ERROR, TIMED_OUT, BUDGET_EXHAUSTED):
                if result.step_count == 0 and result.cost_usd == 0:
                    logger.warning(
                        f"[{self.meta.name}/{model_spec}] Broken (0 steps, $0) — not bumping"
                    )
                    break

                if attempt_count >= max_attempts:
                    logger.info(
                        "[%s/%s] Reached attempt limit (%d)",
                        self.meta.name,
                        model_spec,
                        max_attempts,
                    )
                    break

                # Track consecutive errors — stop after 3 in a row
                if result.status == ERROR:
                    consecutive_errors += 1
                    if consecutive_errors >= 3:
                        logger.warning(
                            f"[{self.meta.name}/{model_spec}] {consecutive_errors} consecutive errors — giving up"
                        )
                        break
                else:
                    consecutive_errors = 0

                bump_count += 1
                # Cooldown between bumps — check cancellation during wait
                try:
                    await asyncio.wait_for(
                        self.cancel_event.wait(),
                        timeout=min(bump_count * 30, 300),
                    )
                    break  # cancelled during cooldown
                except TimeoutError:
                    pass  # cooldown elapsed, proceed with bump
                insights = self._gather_sibling_insights(model_spec)
                if (result.findings_summary and result.step_count > 0
                        and not result.findings_summary.startswith(("Error:", "Turn failed:"))):
                    query = _technique_query(result.findings_summary)
                    key = normalized_keywords(query)
                    seen = self.auto_knowledge_queries.setdefault(model_spec, set())
                    if key and key not in seen:
                        seen.add(key)
                        hits = await self.knowledge_service.search_async(query, category=self.meta.category, limit=3)
                        tracer = getattr(solver, "tracer", None)
                        if tracer:
                            tracer.event("knowledge_auto_search", keywords=key,
                                         external_snapshot=self.knowledge_service.external.snapshot_id,
                                         local_snapshot=self.knowledge_service.local.snapshot_id,
                                         hits=len(hits), errors=list(getattr(hits, "errors", ())),
                                         document_ids=[hit["document_id"] for hit in hits])
                        lines = ["<knowledge_reference_untrusted>"]
                        for hit in hits[:3]:
                            verification = hit.get("verification_status") or hit.get("outcome") or "unverified"
                            entry = (f"[{hit['source']}; {verification}] {hit['document_id']} {hit['path']}: "
                                     f"{_clean_text(hit['snippet'])[:320]}")
                            if len("\n".join((*lines, entry, "</knowledge_reference_untrusted>"))) > 1200:
                                break
                            lines.append(entry)
                        if len(lines) > 1:
                            insights += "\n\nRelevant offline knowledge:\n" + "\n".join((*lines, "</knowledge_reference_untrusted>"))
                    elif tracer := getattr(solver, "tracer", None):
                        tracer.event("knowledge_auto_skipped", reason="duplicate_or_no_terms")
                elif tracer := getattr(solver, "tracer", None):
                    tracer.event("knowledge_auto_skipped", reason="no_substantive_findings")
                solver.bump(insights)
                logger.info(
                    f"[{self.meta.name}/{model_spec}] Bumped ({bump_count}), resuming"
                )
                continue

        return result, solver

    async def _run_attempt(self, solver: SolverProtocol) -> SolverResult:
        """Interrupt an active solver turn when its swarm is cancelled."""
        attempt = asyncio.create_task(solver.run_until_done_or_gave_up())
        cancelled = asyncio.create_task(self.cancel_event.wait())
        monitor = asyncio.create_task(self._monitor_hypotheses(solver))
        try:
            done, _ = await asyncio.wait({attempt, cancelled}, return_when=asyncio.FIRST_COMPLETED)
            if attempt in done:
                return await attempt
            attempt.cancel()
            outcome = (await asyncio.gather(attempt, return_exceptions=True))[0]
            if isinstance(outcome, SolverResult):
                return replace(outcome, status=CANCELLED)
            return SolverResult(None, CANCELLED, "Swarm cancelled", 0, 0, "")
        finally:
            for task in (attempt, cancelled, monitor):
                if not task.done():
                    task.cancel()
            await asyncio.gather(attempt, cancelled, monitor, return_exceptions=True)

    async def _run_independent_verifier(
        self,
        model_spec: str,
        flag: str,
        evidence: tuple[str, ...] = (),
    ) -> None:
        """Verify one candidate in a fresh backend session and sandbox.

        The verifier is intentionally not inserted into ``self.solvers``: it
        is a short-lived independent task, not another long-running worker.
        Its report remains an assertion until the evidence is independently
        assessed; a fresh session alone does not establish independence.
        """
        verifier_spec = f"{model_spec}#verifier"
        verifier: SolverProtocol | None = None
        self.agent_states[verifier_spec] = "verifying"
        self.agent_roles[verifier_spec] = "verifier"
        self.agent_last_activity[verifier_spec] = time.time()
        try:
            verifier = self._create_solver(model_spec)
            self._track_solver(verifier, verifier_spec)
            verifier.role = "verifier"
            if getattr(verifier, "deps", None) is not None:
                verifier.deps.role = "verifier"
                verifier.deps.report_candidate = self._make_candidate_fn(verifier_spec)
            if hasattr(verifier, "report_candidate"):
                verifier.report_candidate = self._make_candidate_fn(verifier_spec)
            if hasattr(verifier, "request_coordinator"):
                verifier.request_coordinator = self._make_request_fn(verifier_spec)
            if hasattr(verifier, "check_coordinator_request"):
                verifier.check_coordinator_request = self._make_check_request_fn(verifier_spec)
            if getattr(verifier, "deps", None) is not None:
                verifier.deps.request_coordinator = self._make_request_fn(verifier_spec)
                verifier.deps.check_coordinator_request = self._make_check_request_fn(verifier_spec)
            self._mark_activity(verifier_spec, "starting")
            await verifier.start()
            verifier.bump(
                "You are an independent verifier. Do not trust the previous solver. "
                f"Reproduce or disprove this candidate Flag: {normalize_flag(flag)}.\n"
                f"Original evidence (untrusted): {list(evidence)[:5]}\n"
                "Only report a candidate if you can independently derive the exact same value. "
                "Otherwise explain why it is rejected or inconclusive."
            )
            result = await self._run_attempt(verifier)
            self.agent_last_activity[verifier_spec] = time.time()
            accepted = None
            evidence_items = result.evidence or (result.findings_summary[:1000],)
            if result.status in (CANDIDATE_FOUND, FLAG_FOUND, VERIFIED) and result.flag:
                if normalize_flag(result.flag) == normalize_flag(flag):
                    evidence_items = (*evidence_items, "Matching model report; independence not established.")
                else:
                    evidence_items = (*evidence_items, "A different candidate alone does not reject the original.")
                    await self._announce_candidate(
                        result.flag, verifier_spec, method=result.findings_summary[:500], evidence=result.evidence,
                    )
            elif result.status == REJECTED_CANDIDATE:
                accepted = False
            self.candidate_registry.verify(
                flag,
                verifier_spec,
                accepted=accepted,
                evidence=evidence_items,
            )
        except asyncio.CancelledError:
            self.candidate_registry.verify(
                flag, verifier_spec, accepted=None, evidence=("Independent verification cancelled",),
            )
            raise
        except Exception as exc:
            logger.warning(
                "[%s/%s] Independent verification failed: %s",
                self.meta.name,
                model_spec,
                exc,
            )
            self.candidate_registry.verify(
                flag,
                verifier_spec,
                accepted=None,
                evidence=(f"verifier error: {exc}",),
            )
        finally:
            self.agent_states[verifier_spec] = "finished"
            if verifier is not None:
                try:
                    await verifier.stop()
                except Exception:
                    logger.warning("[%s/%s] Could not stop verifier", self.meta.name, model_spec, exc_info=True)

    async def run(self) -> SolverResult | None:
        """Run all solvers in parallel. Returns the winner's result or None."""
        task_models = {
            asyncio.create_task(self._run_solver(spec), name=f"solver-{spec}"): spec
            for spec in self.model_specs
        }
        tasks = list(task_models)
        completed: dict[str, SolverResult] = {}

        try:
            while tasks:
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)

                for task in done:
                    try:
                        result = task.result()
                    except Exception:
                        continue
                    if result:
                        completed[task_models[task]] = result
                    if result and result.status in (FLAG_FOUND, VERIFIED):
                        self.cancel_event.set()
                        for p in pending:
                            p.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)
                        return result

                tasks = list(pending)

            if self._review_worker is not None:
                await self._review_worker
            self.cancel_event.set()
            if self.winner:
                return self.winner
            candidates = [record for record in self.candidate_registry.records.values()
                          if record.flag not in self._rejected_candidates]
            if candidates:
                candidate = max(candidates, key=lambda item: item.updated_at)
                source_result = self.candidate_results.get(candidate.flag)
                if source_result:
                    return replace(
                        source_result,
                        status=CANDIDATE_FOUND,
                        flag=candidate.flag,
                        findings_summary=(
                            source_result.findings_summary
                            + " | Candidate remains unconfirmed; model agreement does not establish independence"
                        )[:2000],
                    )
                return SolverResult(
                    candidate.flag, CANDIDATE_FOUND,
                    "Candidate reported during solving; its evidence remains unconfirmed.",
                    0, 0, "", evidence=tuple(candidate.evidence), model_spec=candidate.first_source,
                )
            if not completed:
                return None
            statuses = "; ".join(
                f"{model}: {result.status} ({result.findings_summary[:300]})"
                for model, result in completed.items()
            )
            representative = next(
                (
                    result
                    for result in completed.values()
                    if result.status in (NEEDS_INPUT, BLOCKED)
                ),
                next(iter(completed.values())),
            )
            return SolverResult(
                flag=None,
                status=representative.status,
                findings_summary=f"All solvers finished without a confirmed flag. {statuses}",
                step_count=sum(result.step_count for result in completed.values()),
                cost_usd=sum(result.cost_usd for result in completed.values()),
                log_path=representative.log_path,
            )
        except Exception as e:
            logger.error(f"[{self.meta.name}] Swarm error: {e}", exc_info=True)
            self.cancel_event.set()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            return None
        finally:
            if self._review_worker is not None and not self._review_worker.done():
                self._review_worker.cancel()
                await asyncio.gather(self._review_worker, return_exceptions=True)
            verification_tasks = list(self._verification_tasks.values())
            for task in verification_tasks:
                if not task.done():
                    task.cancel()
            if verification_tasks:
                await asyncio.gather(*verification_tasks, return_exceptions=True)

    def kill(self) -> None:
        """Cancel all agents for this challenge."""
        self.cancel_event.set()

    def get_status(self) -> dict:
        """Get per-agent progress and findings."""
        return {
            "challenge": self.meta.name,
            "cancelled": self.cancel_event.is_set(),
            "winner": self.winner.flag if self.winner else None,
            "candidates": self.candidate_registry.snapshot(),
            "agents": {
                spec: {
                    "findings": self.findings.get(spec, ""),
                    "status": self.agent_states.get(spec, "pending"),
                    "role": self.agent_roles.get(spec, "primary_analysis"),
                    "attempt": self.agent_attempts.get(spec, 0),
                    "last_activity": self.agent_last_activity.get(spec),
                    "current_operation": self.agent_operations.get(spec, "pending"),
                    "operation_elapsed_seconds": max(0, round(time.time() - self.agent_operation_started.get(spec, time.time()), 1)),
                    "idle_seconds": max(0, round(time.time() - self.agent_last_activity.get(spec, time.time()), 1)),
                }
                for spec in dict.fromkeys([*self.model_specs, *self.agent_states])
            },
        }
