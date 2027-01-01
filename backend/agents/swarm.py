"""ChallengeSwarm — Parallel solvers racing on one challenge."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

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
    PROVIDER_UNAVAILABLE,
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
    initial_hypotheses: list[str] = field(default_factory=list)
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
    _strategy_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    _main_agent_ids: tuple[str, ...] = field(default=(), init=False, repr=False)
    agent_models: dict[str, str] = field(default_factory=dict, init=False)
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
        counts = Counter(self.model_specs)
        reserved = set(self.model_specs)
        for index, spec in enumerate(self.model_specs, 1):
            agent_id = spec if counts[spec] == 1 else f"{spec}#solver-{index}"
            while agent_id in self.agent_models or (agent_id != spec and agent_id in reserved):
                agent_id += "-agent"
            self.agent_models[agent_id] = spec
        self._main_agent_ids = tuple(self.agent_models)
        self.agent_roles = self._assign_roles()
        self.message_bus.strategy_agent_id = next(
            (agent_id for agent_id, role in self.agent_roles.items() if role == "strategy_analysis"), ""
        )

    def _on_message_bus_event(self, event: Finding) -> None:
        strategy = self.message_bus.strategy_agent_id
        if strategy and event.model != strategy and (not event.target or event.target == strategy):
            self._strategy_event.set()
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
        reviewer_spec = self._auxiliary_id(model_spec, "hypothesis-review")
        self.agent_states[reviewer_spec] = "reviewing"
        self.agent_roles[reviewer_spec] = "verifier"
        timeout = float(getattr(self.settings, "hypothesis_review_timeout_seconds", 60))
        deadline = asyncio.get_running_loop().time() + timeout
        try:
            reviewer = self._create_solver(self._model_for_agent(model_spec))
            self._bind_solver(reviewer, reviewer_spec, "verifier")
            await asyncio.wait_for(reviewer.start(), timeout=max(0.001, deadline - asyncio.get_running_loop().time()))
            reviewer.bump(
                "Review this unverified finding. Identify the most consequential unsupported assumption, "
                "a plausible counterexample, and the cheapest distinguishing test. Inspect the actual "
                "script and local/remote differences where relevant. A rejected candidate does not "
                f"refute the whole clue. Report concrete evidence and limitations.\n\n{context}"
            )
            result = await asyncio.wait_for(
                self._run_attempt(reviewer), timeout=max(0.001, deadline - asyncio.get_running_loop().time())
            )
            if result.flag and result.status in (CANDIDATE_FOUND, FLAG_FOUND, VERIFIED):
                await self._announce_candidate(result.flag, reviewer_spec, evidence=result.evidence,
                                               start_verification=False)
                if self.confirmed_flag == normalize_flag(result.flag):
                    self.winner = replace(
                        result,
                        flag=normalize_flag(result.flag),
                        status=FLAG_FOUND,
                        model_spec=result.model_spec or reviewer.model_spec,
                        agent_id=result.agent_id or reviewer_spec,
                    )
                    self.cancel_event.set()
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
                    await asyncio.wait_for(reviewer.stop(), timeout=min(timeout, 10.0))
                except Exception:
                    logger.warning("[%s] Could not stop hypothesis reviewer", self.meta.name, exc_info=True)

    async def _monitor_hypotheses(self, solver: SolverProtocol) -> None:
        interval = float(getattr(self.settings, "hypothesis_review_interval_seconds", 300))
        tracker = getattr(solver, "hypothesis_tracker", None)
        solver_deps = getattr(solver, "deps", None)
        if tracker is None and solver_deps is not None:
            tracker = getattr(solver_deps, "hypothesis_tracker", None)
        if interval <= 0 or tracker is None or getattr(solver, "role", "") in {"verifier", "strategy_analysis"}:
            return
        agent_id = getattr(solver, "agent_id", getattr(solver, "model_spec", "solver"))
        last_unregistered_request = time.monotonic()
        while not self.cancel_event.is_set():
            await asyncio.sleep(max(0.05, min(30.0, interval / 4)))
            for review in tracker.overdue_reviews(interval):
                summary = (
                    f"Unverified hypothesis: {review['claim']} | Scope: {review['scope']} | "
                    f"Observation: {review['observation']} | {review['review_message']}"
                )
                await self.message_bus.post_event(review["source"], "hypothesis_review", summary)
                await self._make_notify_fn(review["source"])(summary)
            if not tracker.snapshot() and time.monotonic() - last_unregistered_request >= interval:
                summary = (
                    "No structured hypothesis has been reported yet. At a suitable opportunity, share the current "
                    "hypothesis, evidence, exact test scope and next distinguishing test. This is not proof of a stall."
                )
                await self.message_bus.post_event("coordinator", "progress_request", summary, target=agent_id)
                strategy = self.message_bus.strategy_agent_id
                if strategy:
                    await self.message_bus.post_event(agent_id, "tracking_gap", summary, target=strategy)
                last_unregistered_request = time.monotonic()

    def _assign_roles(self) -> dict[str, str]:
        """Assign complementary initial roles deterministically."""
        if len(self.agent_models) == 1:
            return {next(iter(self.agent_models)): "primary_analysis"}
        category = (self.meta.category or "").lower()
        if category in {"pwn", "reverse", "binary"} or category in {"web", "mobile", "blockchain"}:
            roles = ["recon", "primary_analysis", "static_analysis", "dynamic_exploit", "verifier"]
        else:
            roles = ["recon", "primary_analysis", "alternative_path", "verifier"]
        if len(self.agent_models) >= 3:
            roles.insert(2, "strategy_analysis")
        assigned = {}
        for index, agent_id in enumerate(self.agent_models):
            role = roles[index % len(roles)]
            if index >= len(roles) and role in {"primary_analysis", "strategy_analysis"}:
                role = "alternative_path"
            assigned[agent_id] = role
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
            return ClaudeSolver(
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
                verify_candidate=self._make_verify_candidate_fn(model_spec),
                request_coordinator=_request,
                check_coordinator_request=_check_request,
                knowledge_context=self.knowledge_context,
                knowledge_service=self.knowledge_service,
                analysis_gateway=self.analysis_gateway,
            )

        if provider == "codex":
            from backend.agents.codex_solver import CodexSolver
            return CodexSolver(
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
                verify_candidate=self._make_verify_candidate_fn(model_spec),
                request_coordinator=_request,
                check_coordinator_request=_check_request,
                knowledge_context=self.knowledge_context,
                knowledge_service=self.knowledge_service,
                analysis_gateway=self.analysis_gateway,
            )

        if provider == "bedrock":
            return self._create_pydantic_solver(model_spec)

        return self._create_unified_solver(model_spec)

    def _mark_activity(self, model_spec: str, operation: str) -> None:
        now = time.time()
        if self.agent_operations.get(model_spec) != operation:
            self.agent_operation_started[model_spec] = now
        self.agent_operations[model_spec] = operation
        self.agent_last_activity[model_spec] = now

    def _track_solver(self, solver, model_spec: str):
        solver.agent_id = model_spec
        solver.agent_name = f"{self.meta.name}/{model_spec}"
        if tracer := getattr(solver, "tracer", None):
            tracer.activity_callback = lambda operation: self._mark_activity(model_spec, operation)
        self.agent_operations.setdefault(model_spec, "pending")
        self.agent_operation_started.setdefault(model_spec, time.time())
        return solver

    def _model_for_agent(self, agent_id: str) -> str:
        solver = self.solvers.get(agent_id)
        return getattr(solver, "model_spec", self.agent_models.get(agent_id, agent_id))

    def _auxiliary_id(self, agent_id: str, kind: str) -> str:
        base = f"{agent_id}#{kind}"
        result = base
        index = 2
        while result in self.agent_models or result in self.agent_states:
            result = f"{base}-{index}"
            index += 1
        self.agent_models[result] = self._model_for_agent(agent_id)
        return result

    def _bind_solver(self, solver, agent_id: str, role: str) -> None:
        self._track_solver(solver, agent_id)
        solver.role = role
        solver.agent_roster = "\n".join(
            f"- {item}: {self.agent_roles.get(item, 'agent')}" for item in self._main_agent_ids
        )
        if agent_id in self._main_agent_ids and self.initial_hypotheses:
            idx = self._main_agent_ids.index(agent_id)
            if idx < len(self.initial_hypotheses) and str(self.initial_hypotheses[idx]).strip():
                solver.assigned_hypothesis = str(self.initial_hypotheses[idx]).strip()[:1500]
        callbacks = {
            "submit_fn": lambda flag: self.try_submit_flag(flag, solver.model_spec),
            "rejection_fn": self.record_rejected_candidate,
            "notify_coordinator": self._make_notify_fn(agent_id),
            "report_candidate": self._make_candidate_fn(agent_id),
            "verify_candidate": self._make_verify_candidate_fn(agent_id, solver=solver),
            "request_coordinator": self._make_request_fn(agent_id),
            "check_coordinator_request": self._make_check_request_fn(agent_id),
            "assign_experiment": self._make_assignment_fn(agent_id),
        }
        for name, callback in callbacks.items():
            if hasattr(solver, name):
                setattr(solver, name, callback)
        deps = getattr(solver, "deps", None)
        if deps is not None:
            deps.agent_id = agent_id
            deps.role = role
            for name, callback in callbacks.items():
                setattr(deps, name, callback)

    def _make_assignment_fn(self, source: str):
        async def _assign(target: str, experiment: str) -> str:
            target, experiment = str(target).strip(), str(experiment).strip()
            if self.agent_roles.get(source) != "strategy_analysis":
                return "Only the strategy agent can assign experiments."
            if target == source or target not in self._main_agent_ids:
                return "Choose a different solver agent from the roster."
            if self.agent_states.get(target) not in {"starting", "running", "candidate_pending_verification"}:
                return "The requested solver is not active."
            if not experiment or len(experiment) > 2000:
                return "Provide a non-empty experiment of at most 2000 characters."
            await self.message_bus.post_event(
                source, "experiment_assignment", experiment, role="strategy_analysis", target=target,
            )
            return f"Experiment queued for {target}; delivery occurs when it next checks for findings."
        return _assign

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

    @staticmethod
    def _is_trivial_echo_command(command: str, candidate: str) -> bool:
        stripped = command.strip()
        if not candidate or candidate not in stripped:
            return False
        first = stripped.split(None, 1)[0].lower() if stripped else ""
        return first in {"echo", "printf"} and not any(
            op in stripped for op in ("|", "&&", "||", ";", "`", "$(")
        )

    def _make_verify_candidate_fn(self, model_spec: str, solver: Any | None = None):
        async def _verify(
            flag: str,
            role: str,
            data_flow_path: str,
            command: str,
            verifier_name: str,
            kind: str,
            timeout_seconds: int,
        ) -> dict[str, object]:
            candidate = normalize_flag(flag)
            target_solver = solver if solver is not None else self.solvers.get(model_spec)
            sandbox = getattr(target_solver, "sandbox", None)
            if not candidate:
                raise ValueError("candidate is empty")
            if role != "delivery":
                raise ValueError("final verification requires candidate role=delivery")
            if sandbox is None:
                raise RuntimeError("solver sandbox is unavailable")
            if self._is_trivial_echo_command(command, candidate):
                raise ValueError(
                    "Verification command must derive or check the candidate rather than echoing a literal flag"
                )
            raw_flow = await sandbox.read_file(data_flow_path)
            if isinstance(raw_flow, bytes):
                raw_flow = raw_flow.decode("utf-8")
            data_flow = json.loads(raw_flow)
            if not isinstance(data_flow, list) or not data_flow:
                raise ValueError("data-flow JSON must be a non-empty array")
            for index, item in enumerate(data_flow):
                if not isinstance(item, dict):
                    raise ValueError(f"data-flow item {index} must be an object")
                if item.get("status") != "observed":
                    raise ValueError(
                        f"data-flow item {index} is not observed; final verification cannot use assumptions"
                    )
                for field_name in ("name", "source", "location"):
                    if not isinstance(item.get(field_name), str) or not item[field_name].strip():
                        raise ValueError(f"data-flow item {index}.{field_name} is required")
            record = self.candidate_registry.propose(
                candidate,
                model_spec,
                method=f"{kind} candidate verification",
                data_flow_complete=False,
                role=role,
            )
            if record is None:
                raise ValueError("candidate could not be registered")
            record.role = role
            proof_result = await sandbox.exec(command, timeout_seconds)
            output = f"{proof_result.stdout}\n{proof_result.stderr}"
            exact_match = candidate in output
            passed = proof_result.exit_code == 0 and exact_match
            timed_out = proof_result.exit_code == -1 and "timed out" in proof_result.stderr.lower()
            output_digest = hashlib.sha256(output.encode("utf-8")).hexdigest()
            command_digest = hashlib.sha256(command.encode("utf-8")).hexdigest()
            evidence = (
                f"{kind} verifier {verifier_name}: exit={proof_result.exit_code}, "
                f"exact_candidate={exact_match}, output_sha256={output_digest}"
            )
            self.candidate_registry.record_proof(
                candidate,
                kind=kind,
                verifier=verifier_name,
                accepted=passed,
                evidence=evidence,
                command=command,
                command_digest=command_digest,
                exit_code=proof_result.exit_code,
                output_sha256=output_digest,
                data_flow_complete=passed,
                timed_out=timed_out,
            )
            await self._announce_candidate(
                candidate,
                model_spec,
                method=f"{verifier_name} verifier",
                evidence=(evidence,),
                start_verification=False,
            )
            return {
                "status": "verified" if passed else "failed",
                "verified": passed,
                "candidate": candidate,
                "role": role,
                "verification_level": record.verification_level,
                "exit_code": proof_result.exit_code,
                "exact_candidate_in_output": exact_match,
                "output_sha256": output_digest,
            }

        return _verify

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
        event_fn = getattr(tracer, "event", None)
        if callable(event_fn):
            try:
                event_fn(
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

    def _create_unified_solver(self, model_spec: str, sandbox=None, owns_sandbox: bool | None = None):
        """Create a UnifiedSolver powered by the shared CTCO UnifiedAgentRuntime."""
        from backend.agents.unified_solver import UnifiedSolver

        solver = UnifiedSolver(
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
        solver.deps.verify_candidate = self._make_verify_candidate_fn(model_spec, solver=solver)
        solver.deps.request_coordinator = self._make_request_fn(model_spec)
        solver.deps.check_coordinator_request = self._make_check_request_fn(model_spec)
        solver.deps.analysis_gateway = self.analysis_gateway
        return solver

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
        solver.deps.verify_candidate = self._make_verify_candidate_fn(model_spec, solver=solver)
        solver.deps.request_coordinator = self._make_request_fn(model_spec)
        solver.deps.check_coordinator_request = self._make_check_request_fn(model_spec)
        solver.deps.analysis_gateway = self.analysis_gateway
        return solver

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
                record.role = "delivery"
                self.candidate_registry.record_proof(
                    normalized,
                    kind="platform",
                    verifier="platform",
                    accepted=True,
                    evidence="Exact candidate accepted by the platform",
                    data_flow_complete=record.data_flow_complete,
                )
                record.platform_confirmed_at = self._confirmed_at
                self._trace_candidate_timing(record, "platform_confirmed")
        self._submitted_flags.add(normalized)

    async def _run_solver(self, model_spec: str, agent_id: str | None = None) -> SolverResult | None:
        agent_id = agent_id or model_spec
        solver = None
        self.agent_states[agent_id] = "starting"
        self.agent_last_activity[agent_id] = time.time()
        try:
            solver = self._create_solver(model_spec)
            tracer = getattr(solver, "tracer", None)
            if tracer:
                reasons = interactive_route_reasons(self.meta)
                has_coordinator = self.coordination is not None
                tracer.event("solver_route", route="browser_chat" if reasons and has_coordinator else "standard",
                             reasons=reasons, has_coordinator=has_coordinator)
            if tracer and self.knowledge_service.initial_context_audit:
                tracer.event("knowledge_initial_context", **self.knowledge_service.initial_context_audit)
            self._bind_solver(solver, agent_id, self.agent_roles.get(agent_id, "primary_analysis"))
            self.solvers[agent_id] = solver
            result, final_solver = await self._run_solver_loop(solver, agent_id)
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
                    model_spec=model_spec,
                    agent_id=agent_id,
                )
                self.findings[agent_id] = result.findings_summary
                return result
            logger.error(f"[{self.meta.name}/{model_spec}] Fatal: {e}", exc_info=True)
            return None
        finally:
            self.agent_states[agent_id] = "finished" if not self.cancel_event.is_set() else "cancelled"
            try:
                if solver is not None:
                    await self.solvers.get(agent_id, solver).stop()
            finally:
                if self.agent_roles.get(agent_id) != "strategy_analysis":
                    self._strategy_event.set()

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
            if result.model_spec != solver.model_spec or result.agent_id != model_spec:
                result = replace(result, model_spec=solver.model_spec, agent_id=model_spec)

            # Deliver a candidate before artifact capture, writeup or verification.
            if result.status in (CANDIDATE_FOUND, FLAG_FOUND, VERIFIED) and result.flag and normalize_flag(result.flag):
                if result.status == CANDIDATE_FOUND:
                    self.candidate_results[normalize_flag(result.flag)] = result
                await self._announce_candidate(
                    result.flag, model_spec, method=result.findings_summary[:500], evidence=result.evidence,
                    start_verification=result.status == CANDIDATE_FOUND,
                )
                runtime_record = self.candidate_registry.records.get(normalize_flag(result.flag))
                if (
                    result.status == CANDIDATE_FOUND
                    and runtime_record is not None
                    and runtime_record.locally_verified
                ):
                    result = replace(
                        result,
                        status=VERIFIED,
                        verified_by=runtime_record.accepted_verifier_sources,
                        findings_summary=(
                            result.findings_summary
                            + f" | Runtime verification: {runtime_record.verification_level}"
                        )[:2000],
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
                try:
                    from backend.writeup_evidence import capture_artifact_files

                    artifacts, issues = capture_artifact_files(
                        self.challenge_dir, solver.sandbox, result.artifact_paths,
                        source=solver.model_spec,
                        run_id=str(getattr(self.settings, "challenge_run_id", "") or ""),
                    )
                    result = replace(result, saved_artifacts=tuple(artifacts), artifact_issues=tuple(issues))
                except Exception as exc:
                    logger.warning(
                        "[%s/%s] Failed to preserve artifact files: %s",
                        self.meta.name,
                        model_spec,
                        exc,
                    )

            if result.flag and result.status in (CANDIDATE_FOUND, FLAG_FOUND, VERIFIED) and normalize_flag(result.flag):
                self.candidate_results[normalize_flag(result.flag)] = result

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
            usage = self.cost_tracker.by_agent.get(getattr(solver, "agent_name", ""))
            observed_cost = max(result.cost_usd, result.total_cost_usd, usage.cost_usd if usage else 0.0)
            cost_exhausted = bool(max_cost and observed_cost >= max_cost)
            candidate_record = (
                self.candidate_registry.records.get(normalize_flag(result.flag))
                if result.flag else None
            )
            runtime_verified = bool(candidate_record and candidate_record.locally_verified)
            if cost_exhausted and result.status not in (FLAG_FOUND, VERIFIED) and not runtime_verified:
                result = replace(
                    result,
                    status=BUDGET_EXHAUSTED,
                    findings_summary=(result.findings_summary + " | Cost budget exhausted")[:2000],
                )

            # A zero-work quota failure is an infrastructure handoff, not a solving attempt.
            if not (
                result.status in (QUOTA_ERROR, PROVIDER_UNAVAILABLE)
                and result.step_count == 0
                and result.cost_usd == 0
            ):
                attempt_count += 1

            record = record_from_result(
                self.meta,
                result,
                solver.model_spec,
                confirmed=bool(
                    self.confirmed_flag
                    and result.flag
                    and result.flag.strip() == self.confirmed_flag
                ),
            )
            if record:
                inserted = await asyncio.to_thread(self.knowledge_store.remember, record)
                if inserted:
                    logger.info(
                        "[%s/%s] Stored solving knowledge (%s)",
                        self.meta.name,
                        model_spec,
                        record.outcome,
                    )

            # Only broadcast useful findings — skip errors and broken solvers
            if (result.status not in (ERROR, QUOTA_ERROR, PROVIDER_UNAVAILABLE)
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
                record = self.candidate_registry.records.get(normalize_flag(result.flag))
                if record is not None and record.locally_verified:
                    result = replace(
                        result,
                        status=VERIFIED,
                        verified_by=record.accepted_verifier_sources,
                        findings_summary=(
                            result.findings_summary
                            + f" | Runtime verification: {record.verification_level}"
                        )[:2000],
                    )
                elif self._is_interactive_challenge():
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

            # Quota or transient provider unavailability: fall back to an
            # API-backed solver instead of consuming the challenge attempt.
            if result.status in (QUOTA_ERROR, PROVIDER_UNAVAILABLE):
                fallback_spec = _quota_fallback_spec(solver.model_spec)
                if fallback_spec:
                    logger.warning(
                        f"[{self.meta.name}/{model_spec}] Quota exhausted — falling back to {fallback_spec}"
                    )
                    existing_sandbox = solver.detach_sandbox()
                    try:
                        await solver.stop()
                        solver = self._create_pydantic_solver(fallback_spec, sandbox=existing_sandbox, owns_sandbox=True)
                    except BaseException:
                        if existing_sandbox is not None:
                            await existing_sandbox.stop()
                        raise
                    self._bind_solver(solver, model_spec, self.agent_roles.get(model_spec, "primary_analysis"))
                    self.solvers[model_spec] = solver
                    await solver.start()
                    attempt_count = 0
                    continue
                # No fallback available, treat as error
                break

            if result.status in (GAVE_UP, ERROR, TIMED_OUT, BUDGET_EXHAUSTED):
                if cost_exhausted:
                    break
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

                if self.agent_roles.get(model_spec) == "strategy_analysis" and result.status in (GAVE_UP, TIMED_OUT):
                    if not any(
                        agent_id != model_spec and self.agent_states.get(agent_id) not in {"finished", "cancelled"}
                        for agent_id in self._main_agent_ids
                    ):
                        break
                    await solver.stop()
                    self.agent_states[model_spec] = "waiting_for_evidence"
                    ready = asyncio.create_task(self._strategy_event.wait())
                    cancelled = asyncio.create_task(self.cancel_event.wait())
                    try:
                        await asyncio.wait({ready, cancelled}, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        for task in (ready, cancelled):
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(ready, cancelled, return_exceptions=True)
                    self._strategy_event.clear()
                    if self.cancel_event.is_set() or not any(
                        agent_id != model_spec and self.agent_states.get(agent_id) not in {"finished", "cancelled"}
                        for agent_id in self._main_agent_ids
                    ):
                        break
                    recent = [
                        event for event in self.message_bus.findings
                        if not event.target or event.target == model_spec or event.model == model_spec
                    ][-20:]
                    context = self.message_bus.format_unread(recent)[:6000]
                    solver = self._create_solver(self._model_for_agent(model_spec))
                    self._bind_solver(solver, model_spec, "strategy_analysis")
                    self.solvers[model_spec] = solver
                    self.agent_states[model_spec] = "starting"
                    await solver.start()
                    self.agent_states[model_spec] = "running"
                    solver.bump(
                        "Review this unverified recent evidence and the previous assignments, then assign the "
                        f"cheapest distinguishing tests.\n\n{context}"
                    )
                    continue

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
        verifier_spec = self._auxiliary_id(model_spec, "verifier")
        verifier: SolverProtocol | None = None
        self.agent_states[verifier_spec] = "verifying"
        self.agent_roles[verifier_spec] = "verifier"
        self.agent_last_activity[verifier_spec] = time.time()
        timeout = float(getattr(self.settings, "candidate_verification_timeout_seconds", 120))
        deadline = asyncio.get_running_loop().time() + timeout
        try:
            verifier = self._create_solver(self._model_for_agent(model_spec))
            self._bind_solver(verifier, verifier_spec, "verifier")
            self._mark_activity(verifier_spec, "starting")
            await asyncio.wait_for(verifier.start(), timeout=max(0.001, deadline - asyncio.get_running_loop().time()))
            verifier.bump(
                "You are an independent verifier. Do not trust the previous solver. "
                f"Reproduce or disprove this candidate Flag: {normalize_flag(flag)}.\n"
                f"Original evidence (untrusted): {list(evidence)[:5]}\n"
                "Only report a candidate if you can independently derive the exact same value. "
                "Otherwise explain why it is rejected or inconclusive."
            )
            result = await asyncio.wait_for(
                self._run_attempt(verifier), timeout=max(0.001, deadline - asyncio.get_running_loop().time())
            )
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
            if self.confirmed_flag == normalize_flag(flag):
                source = self.candidate_results.get(normalize_flag(flag), result)
                self.winner = replace(
                    source, flag=normalize_flag(flag), status=FLAG_FOUND,
                    model_spec=source.model_spec or verifier.model_spec,
                    agent_id=source.agent_id or verifier_spec,
                )
                self.cancel_event.set()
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
                    await asyncio.wait_for(verifier.stop(), timeout=min(timeout, 10.0))
                except Exception:
                    logger.warning("[%s/%s] Could not stop verifier", self.meta.name, model_spec, exc_info=True)

    async def run(self) -> SolverResult | None:
        """Run all solvers in parallel. Returns the winner's result or None."""
        task_models = {
            asyncio.create_task(self._run_solver(self.agent_models[agent_id], agent_id), name=f"solver-{agent_id}"): agent_id
            for agent_id in self._main_agent_ids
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

            if self._verification_tasks:
                await asyncio.gather(*self._verification_tasks.values(), return_exceptions=True)
            if self._review_worker is not None:
                review_worker = self._review_worker
                done, _ = await asyncio.wait(
                    {review_worker},
                    timeout=float(getattr(self.settings, "hypothesis_review_timeout_seconds", 60)),
                )
                if not done:
                    logger.warning("[%s] Timed out waiting for pending hypothesis reviews", self.meta.name)
                    review_worker.cancel()
                await asyncio.gather(review_worker, return_exceptions=True)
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
                    0, 0, "", evidence=tuple(candidate.evidence),
                    model_spec=self._model_for_agent(candidate.first_source), agent_id=candidate.first_source,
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
            self.cancel_event.set()
            remaining_solvers = [task for task in task_models if not task.done()]
            for task in remaining_solvers:
                task.cancel()
            if remaining_solvers:
                await asyncio.gather(*remaining_solvers, return_exceptions=True)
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
        if self._review_worker is not None and not self._review_worker.done():
            self._review_worker.cancel()
        for task in self._verification_tasks.values():
            if not task.done():
                task.cancel()

    def get_status(self) -> dict:
        """Get per-agent progress and findings."""
        return {
            "challenge": self.meta.name,
            "cancelled": self.cancel_event.is_set(),
            "winner": self.winner.flag if self.winner else None,
            "candidates": self.candidate_registry.snapshot(),
            "agents": {
                spec: {
                    "model_spec": self._model_for_agent(spec),
                    "findings": self.findings.get(spec, ""),
                    "status": self.agent_states.get(spec, "pending"),
                    "role": self.agent_roles.get(spec, "primary_analysis"),
                    "attempt": self.agent_attempts.get(spec, 0),
                    "last_activity": self.agent_last_activity.get(spec),
                    "current_operation": self.agent_operations.get(spec, "pending"),
                    "operation_elapsed_seconds": max(0, round(time.time() - self.agent_operation_started.get(spec, time.time()), 1)),
                    "idle_seconds": max(0, round(time.time() - self.agent_last_activity.get(spec, time.time()), 1)),
                }
                for spec in dict.fromkeys([*self.agent_models, *self.agent_states])
            },
        }
