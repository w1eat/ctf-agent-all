from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import MethodType, SimpleNamespace

import pytest

from backend.agents.swarm import ChallengeSwarm
from backend.config import Settings
from backend.cost_tracker import CostTracker
from backend.prompts import ChallengeMeta
from backend.solver_base import (
    BLOCKED,
    BUDGET_EXHAUSTED,
    CANDIDATE_FOUND,
    ERROR,
    FLAG_FOUND,
    GAVE_UP,
    PROVIDER_UNAVAILABLE,
    QUOTA_ERROR,
    VERIFIED,
    SolverResult,
)


class FakePlatform:
    browser_submission = False


class FakeSolver:
    def __init__(self, model_spec: str, results: list[SolverResult], delay: float = 0) -> None:
        self.model_spec = model_spec
        self.agent_name = model_spec
        self.deps = SimpleNamespace(role="")
        self.sandbox = None
        self.results = list(results)
        self.delay = delay
        self.calls = 0
        self.bumps = 0
        self.stopped = False

    async def start(self) -> None:
        return None

    async def run_until_done_or_gave_up(self) -> SolverResult:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]

    def bump(self, insights: str) -> None:
        self.bumps += 1
        self.last_insights = insights

    def detach_sandbox(self):
        sandbox = self.sandbox
        self.sandbox = None
        return sandbox

    async def stop(self) -> None:
        self.stopped = True


def result(status: str, *, flag: str | None = None, steps: int = 1, cost: float = 0.01) -> SolverResult:
    return SolverResult(flag, status, status, steps, cost, "trace.jsonl")


def make_swarm(tmp_path, model_specs: list[str], attempts: int = 3) -> ChallengeSwarm:
    settings = Settings(
        _env_file=None,
        knowledge_enabled=False,
        knowledge_db_path=str(tmp_path / "knowledge.sqlite3"),
        max_attempts_per_challenge=attempts,
    )
    return ChallengeSwarm(
        challenge_dir=str(tmp_path),
        meta=ChallengeMeta(name="demo", category="misc"),
        platform=FakePlatform(),
        cost_tracker=CostTracker(),
        settings=settings,
        model_specs=model_specs,
        no_submit=True,
    )


def test_status_refreshes_for_model_and_tool_activity_without_resetting_same_operation(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from backend.tracing import SolverTracer

    spec = "openai/gpt-5.4-mini"
    swarm = make_swarm(tmp_path, [spec])
    tracer = SolverTracer("demo", "model", log_dir=str(tmp_path / "logs"))
    now = [100.0]
    monkeypatch.setattr("backend.agents.swarm.time.time", lambda: now[0])
    solver = swarm._track_solver(SimpleNamespace(tracer=tracer), spec)
    try:
        now[0] = 105
        tracer.event("model_request")
        now[0] = 108
        tracer.model_response("analysis", 0)
        now[0] = 109
        tracer.tool_call("bash", {"command": "sleep 20"}, 1)
        now[0] = 115
        status = swarm.get_status()["agents"][spec]
        assert status["current_operation"] == "tool:bash"
        assert status["operation_elapsed_seconds"] == 6
        assert status["last_activity"] == 109
        now[0] = 120
        tracer.tool_result("bash", "done", 1)
        assert swarm.get_status()["agents"][spec]["last_activity"] == 120
        assert solver.agent_name == f"demo/{spec}"
    finally:
        tracer.close()


@pytest.mark.asyncio
async def test_duplicate_models_have_distinct_roles_messages_and_results(tmp_path, monkeypatch):
    swarm = make_swarm(tmp_path, ["model", "model"], attempts=1)
    created = []

    def create(_self, spec):
        solver = FakeSolver(spec, [result(BLOCKED)], delay=0.05)
        created.append(solver)
        return solver

    monkeypatch.setattr(ChallengeSwarm, "_create_solver", create)
    running = asyncio.create_task(swarm.run())
    await asyncio.sleep(0.01)
    ids = list(swarm.agent_models)
    assert len(ids) == 2 and ids[0] != ids[1]
    assert len(swarm.solvers) == 2
    assert {solver.role for solver in created} == {"recon", "primary_analysis"}
    assert all(solver.model_spec == "model" for solver in created)
    assert {solver.deps.agent_id for solver in created} == set(ids)
    await swarm.message_bus.post(ids[0], "first solver finding")
    assert [finding.content for finding in await swarm.message_bus.check(ids[1])] == ["first solver finding"]
    assert len(swarm.get_status()["agents"]) == 2
    final = await running
    assert final is not None and final.step_count == 2
    assert final.cost_usd == pytest.approx(0.02)


@pytest.mark.asyncio
async def test_strategy_receives_experiments_and_assigns_to_one_solver(tmp_path):
    from backend.hypothesis_tracking import HypothesisTracker
    from backend.tools.hypothesis import do_report_experiment

    swarm = make_swarm(tmp_path, ["model", "model", "model"])
    first, second, strategist = swarm._main_agent_ids
    assert swarm.agent_roles[strategist] == "strategy_analysis"
    solvers = {}
    for agent_id in swarm._main_agent_ids:
        solver = FakeSolver("model", [])
        swarm._bind_solver(solver, agent_id, swarm.agent_roles[agent_id])
        swarm.solvers[agent_id] = solver
        swarm.agent_states[agent_id] = "running"
        solvers[agent_id] = solver
    await do_report_experiment(
        HypothesisTracker(), swarm.message_bus, first, swarm.agent_roles[first],
        hypothesis_id="h", claim="candidate layout", test_id="t1", outcome="progress",
        observation="header matches", scope="local sample",
    )
    reports = await swarm.message_bus.check(strategist)
    assert len(reports) == 1 and reports[0].event_type == "experiment_report"
    assert "Unverified" in reports[0].content and "local sample" in reports[0].content
    message = await solvers[strategist].deps.assign_experiment(second, "Test the alternate layout on the local sample")
    assert "queued" in message
    assert await swarm.message_bus.check(first) == []
    assignments = await swarm.message_bus.check(second)
    assert len(assignments) == 1 and assignments[0].event_type == "experiment_assignment"
    assert "alternate layout" in assignments[0].content
    assert "Only the strategy" in await solvers[first].deps.assign_experiment(second, "test")


@pytest.mark.asyncio
async def test_unregistered_hypotheses_prompt_update_without_claiming_stall(tmp_path):
    from backend.hypothesis_tracking import HypothesisTracker

    swarm = make_swarm(tmp_path, ["first", "second", "strategy"])
    swarm.settings.hypothesis_review_interval_seconds = 0.05
    solver = FakeSolver("first", [])
    solver.hypothesis_tracker = HypothesisTracker()
    swarm._bind_solver(solver, "first", "recon")
    monitor = asyncio.create_task(swarm._monitor_hypotheses(solver))
    try:
        await asyncio.sleep(0.12)
        update = await swarm.message_bus.check("first")
        strategy = await swarm.message_bus.check("strategy")
        assert any(item.event_type == "progress_request" and "not proof of a stall" in item.content for item in update)
        assert any(item.event_type == "tracking_gap" for item in strategy)
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)


@pytest.mark.asyncio
async def test_strategy_restarts_on_new_evidence_while_solvers_are_active(tmp_path, monkeypatch):
    swarm = make_swarm(tmp_path, ["first", "second", "strategy"], attempts=3)
    first_strategy_turn = asyncio.Event()
    second_strategy_turn = asyncio.Event()
    release_workers = asyncio.Event()

    class Worker(FakeSolver):
        async def run_until_done_or_gave_up(self):
            await release_workers.wait()
            return result(BLOCKED)

    class Strategy(FakeSolver):
        async def run_until_done_or_gave_up(self):
            self.calls += 1
            (first_strategy_turn if self.calls == 1 else second_strategy_turn).set()
            return result(GAVE_UP)

    solvers = {"first": Worker("first", []), "second": Worker("second", []), "strategy": Strategy("strategy", [])}
    monkeypatch.setattr(swarm, "_create_solver", lambda spec: solvers[spec])
    running = asyncio.create_task(swarm.run())
    try:
        await asyncio.wait_for(first_strategy_turn.wait(), 1)
        await swarm.message_bus.post_event("first", "finding", "A competing hypothesis has evidence")
        await asyncio.wait_for(second_strategy_turn.wait(), 1)
        assert not release_workers.is_set()
    finally:
        release_workers.set()
        await asyncio.wait_for(running, 2)


@pytest.mark.asyncio
async def test_idle_strategy_releases_the_only_container_slot(tmp_path, monkeypatch):
    import backend.sandbox as sandbox_module
    from backend.sandbox import DockerSandbox

    monkeypatch.setattr(sandbox_module, "_start_semaphore", asyncio.Semaphore(1))

    class FakeContainer:
        async def delete(self, force):
            pass

    async def start_container(self):
        self._container = FakeContainer()

    monkeypatch.setattr(DockerSandbox, "_start_container", start_container)
    swarm = make_swarm(tmp_path, ["first", "second", "strategy"], attempts=3)
    swarm.agent_states.update(first="starting", second="finished")
    strategy_finished_turn = asyncio.Event()

    class Strategy(FakeSolver):
        def __init__(self):
            super().__init__("strategy", [])
            self.sandbox = DockerSandbox(image="unused", challenge_dir=str(tmp_path))

        async def start(self):
            await self.sandbox.start()

        async def run_until_done_or_gave_up(self):
            strategy_finished_turn.set()
            return result(GAVE_UP)

        async def stop(self):
            await self.sandbox.stop()

    strategy = Strategy()
    monkeypatch.setattr(swarm, "_create_solver", lambda _spec: strategy)
    running = asyncio.create_task(swarm._run_solver("strategy"))
    worker = DockerSandbox(image="unused", challenge_dir=str(tmp_path))
    try:
        await asyncio.wait_for(strategy_finished_turn.wait(), 1)
        await asyncio.wait_for(worker.start(), 1)
        assert swarm.agent_states["strategy"] == "waiting_for_evidence"
    finally:
        await worker.stop()
        swarm.cancel_event.set()
        await asyncio.wait_for(running, 1)
    assert sandbox_module._capacity_in_use == 0


def test_solver_factory_accepts_sdk_backend_arguments(tmp_path, monkeypatch):
    from backend.agents.claude_solver import ClaudeSolver
    from backend.agents.codex_solver import CodexSolver

    monkeypatch.chdir(tmp_path)
    swarm = make_swarm(tmp_path, ["claude-sdk/claude-opus-4-6", "codex/gpt-5.4"])
    solvers = [swarm._create_solver(spec) for spec in swarm.model_specs]
    try:
        assert isinstance(solvers[0], ClaudeSolver)
        assert isinstance(solvers[1], CodexSolver)
        assert solvers[0].tracer.path != solvers[1].tracer.path
    finally:
        for solver in solvers:
            solver.tracer.close()


@pytest.mark.asyncio
async def test_blocked_solver_does_not_cancel_sibling_that_finds_flag(tmp_path, monkeypatch):
    swarm = make_swarm(tmp_path, ["blocked-model", "winning-model"])
    solvers = {
        "blocked-model": FakeSolver("blocked-model", [result(BLOCKED)]),
        "winning-model": FakeSolver(
            "winning-model", [result(FLAG_FOUND, flag="FLAG{ok}")], delay=0.01
        ),
    }
    monkeypatch.setattr(ChallengeSwarm, "_create_solver", lambda self, spec: solvers[spec])

    final = await swarm.run()

    assert final is not None
    assert final.status == FLAG_FOUND
    assert final.flag == "FLAG{ok}"
    assert solvers["winning-model"].calls == 1


@pytest.mark.asyncio
async def test_solver_stops_at_per_model_attempt_limit(tmp_path, monkeypatch):
    swarm = make_swarm(tmp_path, ["model"], attempts=3)
    solver = FakeSolver("model", [result(GAVE_UP)])
    monkeypatch.setattr(ChallengeSwarm, "_create_solver", lambda self, spec: solver)

    async def skip_cooldown(awaitable, timeout):
        awaitable.close()
        raise TimeoutError

    monkeypatch.setattr("backend.agents.swarm.asyncio.wait_for", skip_cooldown)

    final = await swarm.run()

    assert final is not None
    assert final.status == GAVE_UP
    assert solver.calls == 3
    assert solver.bumps == 2


@pytest.mark.asyncio
async def test_cost_budget_includes_prior_sessions_for_the_same_agent(tmp_path):
    swarm = make_swarm(tmp_path, ["model"], attempts=3)
    swarm.settings.solver_max_cost_usd = 0.1
    swarm.cost_tracker.by_agent["model"] = SimpleNamespace(cost_usd=0.12)
    solver = FakeSolver("model", [result(GAVE_UP, cost=0.01)])
    final, _ = await asyncio.wait_for(swarm._run_solver_loop(solver, "model"), 1)
    assert final.status == BUDGET_EXHAUSTED
    assert solver.calls == 1


@pytest.mark.asyncio
async def test_failed_quota_handoff_stops_detached_sandbox(tmp_path, monkeypatch):
    swarm = make_swarm(tmp_path, ["codex/gpt-5.4"], attempts=1)

    class Sandbox:
        stopped = False

        async def stop(self):
            self.stopped = True

    sandbox = Sandbox()
    solver = FakeSolver("codex/gpt-5.4", [result(QUOTA_ERROR, steps=0, cost=0)])
    solver.sandbox = sandbox
    monkeypatch.setattr(swarm, "_create_solver", lambda _spec: solver)

    def fail_fallback(*_args, **_kwargs):
        raise RuntimeError("fallback unavailable")

    monkeypatch.setattr(swarm, "_create_pydantic_solver", fail_fallback)
    await swarm.run()
    assert sandbox.stopped


@pytest.mark.asyncio
async def test_planetary_clues_trigger_auto_retrieval_before_retry(tmp_path, monkeypatch):
    """Sanitized terms from saved Planetary trace; no live challenge is contacted."""
    swarm = make_swarm(tmp_path, ["model"], attempts=2)
    swarm.meta = ChallengeMeta(name="Planetary Probe", category="web")
    fixture = json.loads((Path(__file__).parent / "fixtures" / "planetary-retrieval-clues.json")
                         .read_text(encoding="utf-8"))
    assert fixture["verification_status"] == "unconfirmed"
    clue = "; ".join(fixture["technical_terms"]) + " privilege check"
    first = SolverResult(None, GAVE_UP, clue, 3, 0.01, "saved-trace")
    second = result(GAVE_UP)
    solver = FakeSolver("model", [first, second])

    class FakeTracer:
        def __init__(self):
            self.events = []

        def event(self, name, **fields):
            self.events.append((name, fields))

    class FakeKnowledge:
        initial_context_audit = {}
        external = type("Snapshot", (), {"snapshot_id": "external-v5"})()
        local = type("Snapshot", (), {"snapshot_id": "local-v1"})()

        def __init__(self):
            self.queries = []

        async def search_async(self, query, **kwargs):
            self.queries.append(query)
            return [{"source": "local-curated", "document_id": "local:card",
                     "path": "knowledge/local/postgresql-boolean-injection.md",
                      "verification_status": "pending",
                     "snippet": "Compare repeatable true and false responses."}]

    solver.tracer = FakeTracer()
    knowledge = FakeKnowledge()
    swarm.knowledge_service = knowledge

    async def skip_cooldown(awaitable, timeout):
        awaitable.close()
        raise TimeoutError

    monkeypatch.setattr("backend.agents.swarm.asyncio.wait_for", skip_cooldown)
    await swarm._run_solver_loop(solver, "model")
    assert len(knowledge.queries) == 1
    assert "PostgreSQL" in knowledge.queries[0]
    assert "boolean oracle" in knowledge.queries[0]
    assert "local:card" in solver.last_insights
    assert "[local-curated; pending]" in solver.last_insights
    assert len(solver.last_insights) < 1400
    events = [fields for name, fields in solver.tracer.events if name == "knowledge_auto_search"]
    assert events and events[0]["document_ids"] == ["local:card"]
    assert events[0]["external_snapshot"] == "external-v5"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "findings", "steps", "cost", "expected_searches"),
    [
        (GAVE_UP, "", 3, 0.01, 0),
        (GAVE_UP, "PostgreSQL boolean oracle observed", 0, 0.0, 0),
        (ERROR, "Error: PostgreSQL transport unavailable", 3, 0.01, 0),
        (ERROR, "PostgreSQL boolean oracle observed; later command failed", 3, 0.01, 1),
        (GAVE_UP, "COPY ... TO PROGRAM exit status oracle observed", 3, 0.01, 1),
        (GAVE_UP, "COPY FROM/TO PROGRAM exit status oracle observed", 3, 0.01, 1),
        (QUOTA_ERROR, "PostgreSQL boolean oracle observed", 3, 0.01, 0),
    ],
)
async def test_retry_auto_retrieval_requires_substantive_findings(
    tmp_path, monkeypatch, status, findings, steps, cost, expected_searches,
):
    swarm = make_swarm(tmp_path, ["model"], attempts=2)
    first = SolverResult(None, status, findings, steps, cost, "trace.jsonl")
    solver = FakeSolver("model", [first, result(GAVE_UP)])

    class FakeKnowledge:
        external = type("Snapshot", (), {"snapshot_id": "upstream"})()
        local = type("Snapshot", (), {"snapshot_id": "local"})()

        def __init__(self):
            self.queries = []

        async def search_async(self, query, **_kwargs):
            self.queries.append(query)
            return []

    knowledge = FakeKnowledge()
    swarm.knowledge_service = knowledge

    async def skip_cooldown(awaitable, timeout):
        awaitable.close()
        raise TimeoutError

    monkeypatch.setattr("backend.agents.swarm.asyncio.wait_for", skip_cooldown)
    await swarm._run_solver_loop(solver, "model")

    assert len(knowledge.queries) == expected_searches
    if status == QUOTA_ERROR or not steps and not cost:
        assert solver.bumps == 0
    else:
        assert solver.bumps == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_status", [QUOTA_ERROR, PROVIDER_UNAVAILABLE])
async def test_zero_work_provider_handoff_does_not_consume_fallback_attempts(
    tmp_path, monkeypatch, failure_status
):
    original_spec = "claude-sdk/claude-opus-4-6"
    swarm = make_swarm(tmp_path, [original_spec], attempts=3)
    original = FakeSolver(original_spec, [result(failure_status, steps=0, cost=0)])
    fallback = FakeSolver("bedrock/us.anthropic.claude-opus-4-6-v1", [result(GAVE_UP)])
    monkeypatch.setattr(ChallengeSwarm, "_create_solver", lambda self, spec: original)

    async def skip_cooldown(awaitable, timeout):
        awaitable.close()
        raise TimeoutError

    monkeypatch.setattr("backend.agents.swarm.asyncio.wait_for", skip_cooldown)

    def create_fallback(self, model_spec, sandbox=None, owns_sandbox=None):
        assert model_spec == fallback.model_spec
        return fallback

    swarm._create_pydantic_solver = MethodType(create_fallback, swarm)

    final = await swarm.run()

    assert final is not None
    assert original.calls == 1
    assert fallback.calls == 3


@pytest.mark.asyncio
async def test_matching_model_report_does_not_prove_independent_verification(tmp_path, monkeypatch):
    swarm = make_swarm(tmp_path, ["model"], attempts=1)
    proposer = FakeSolver("model", [result(CANDIDATE_FOUND, flag="FLAG{ok}")])
    verifier = FakeSolver("model", [result(CANDIDATE_FOUND, flag="FLAG{ok}")])
    created = iter([proposer, verifier])
    monkeypatch.setattr(ChallengeSwarm, "_create_solver", lambda self, spec: next(created))

    final = await swarm.run()

    assert final is not None
    assert final.status == CANDIDATE_FOUND
    assert final.flag == "FLAG{ok}"
    assert proposer.calls == 1
    assert verifier.calls == 1
    record = swarm.candidate_registry.records["FLAG{ok}"]
    assert record.accepted_sources == set()
    assert record.inconclusive_sources == {"model", "model#verifier"}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [ERROR, GAVE_UP, BLOCKED, QUOTA_ERROR, "timed_out", "budget_exhausted", "needs_input", "cancelled"])
async def test_inconclusive_verifier_does_not_reject_candidate(tmp_path, monkeypatch, status):
    swarm = make_swarm(tmp_path, ["model"])
    swarm.candidate_registry.propose("FLAG{ok}", "model")
    swarm.candidate_registry.verify("FLAG{ok}", "model", accepted=True)
    verifier = FakeSolver("model", [result(status)])
    monkeypatch.setattr(ChallengeSwarm, "_create_solver", lambda self, spec: verifier)

    await swarm._run_independent_verifier("model", "FLAG{ok}")

    record = swarm.candidate_registry.records["FLAG{ok}"]
    assert record.inconclusive_sources == {"model#verifier"}
    assert not record.rejected_sources
    assert record.verification_count == 1
    assert verifier.stopped


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_at", ["create", "start", "run", "stop"])
async def test_verifier_errors_preserve_candidate_and_cleanup(tmp_path, monkeypatch, failure_at):
    swarm = make_swarm(tmp_path, ["model"])
    swarm.candidate_registry.propose("FLAG{ok}", "model")

    class FailingVerifier(FakeSolver):
        async def start(self):
            if failure_at == "start":
                raise RuntimeError("start failed")

        async def run_until_done_or_gave_up(self):
            if failure_at == "run":
                raise RuntimeError("model output invalid")
            return result(CANDIDATE_FOUND, flag="FLAG{ok}")

        async def stop(self):
            await super().stop()
            if failure_at == "stop":
                raise RuntimeError("stop failed")

    verifier = FailingVerifier("model", [])

    def create(self, spec):
        if failure_at == "create":
            raise RuntimeError("backend unavailable")
        return verifier

    monkeypatch.setattr(ChallengeSwarm, "_create_solver", create)
    await swarm._run_independent_verifier("model", "FLAG{ok}")
    record = swarm.candidate_registry.records["FLAG{ok}"]
    assert not record.rejected_sources
    assert record.inconclusive_sources == {"model#verifier"}
    assert record.accepted_sources == set()
    assert verifier.stopped == (failure_at != "create")


@pytest.mark.asyncio
async def test_explicit_verifier_rejection_is_preserved(tmp_path, monkeypatch):
    swarm = make_swarm(tmp_path, ["model"])
    swarm.candidate_registry.propose("FLAG{ok}", "model")
    verifier = FakeSolver("model", [result("rejected_candidate")])
    monkeypatch.setattr(ChallengeSwarm, "_create_solver", lambda self, spec: verifier)
    await swarm._run_independent_verifier("model", "FLAG{ok}")
    record = swarm.candidate_registry.records["FLAG{ok}"]
    assert record.rejected_sources == {"model#verifier"}
    assert not record.inconclusive_sources


@pytest.mark.asyncio
async def test_different_verifier_candidate_is_reported_without_rejecting_original(tmp_path, monkeypatch):
    swarm = make_swarm(tmp_path, ["model"])
    swarm.candidate_registry.propose("FLAG{original}", "model")
    reported = []
    swarm.on_candidate = lambda flag, source: reported.append((flag, source))
    verifier = FakeSolver("model", [result(CANDIDATE_FOUND, flag="FLAG{different}")])
    monkeypatch.setattr(ChallengeSwarm, "_create_solver", lambda self, spec: verifier)

    await swarm._run_independent_verifier("model", "FLAG{original}")

    original = swarm.candidate_registry.records["FLAG{original}"]
    assert original.inconclusive_sources == {"model#verifier"}
    assert not original.rejected_sources
    assert "does not reject the original" in original.evidence_by_source["model#verifier"][-1]
    assert reported == [("FLAG{different}", "model#verifier")]
    assert swarm.candidate_registry.records["FLAG{different}"].verification_count == 0


@pytest.mark.asyncio
async def test_cancelled_verification_is_inconclusive_and_propagates(tmp_path, monkeypatch):
    swarm = make_swarm(tmp_path, ["model"])
    swarm.candidate_registry.propose("FLAG{ok}", "model")

    class CancelledVerifier(FakeSolver):
        async def start(self):
            raise asyncio.CancelledError

    verifier = CancelledVerifier("model", [])
    monkeypatch.setattr(ChallengeSwarm, "_create_solver", lambda self, spec: verifier)
    with pytest.raises(asyncio.CancelledError):
        await swarm._run_independent_verifier("model", "FLAG{ok}")
    assert swarm.candidate_registry.records["FLAG{ok}"].inconclusive_sources == {"model#verifier"}
    assert verifier.stopped


@pytest.mark.asyncio
async def test_submit_configuration_error_does_not_poison_flag_dedup(tmp_path):
    class RecoveringPlatform:
        browser_submission = True

        def __init__(self):
            self.calls = 0

        async def submit_flag(self, _name, _flag):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("No submit recipe is available")
            return type("Submission", (), {"status": "pending", "display": "SUBMISSION_PENDING — inspect page"})()

    swarm = make_swarm(tmp_path, ["model"])
    platform = RecoveringPlatform()
    swarm.platform = platform

    first, confirmed = await swarm.try_submit_flag("FLAG{ok}", "model")
    assert first.startswith("submit_flag error:")
    assert not confirmed
    assert swarm._submitted_flags == set()
    assert swarm._submit_count == {}

    second, confirmed = await swarm.try_submit_flag("FLAG{ok}", "model")
    assert second.startswith("SUBMISSION_PENDING")
    assert not confirmed
    assert platform.calls == 2
    assert swarm._submitted_flags == {"FLAG{ok}"}
    assert swarm._submit_count == {}


@pytest.mark.asyncio
async def test_candidate_writeup_queues_before_independent_verification(tmp_path, monkeypatch):
    swarm = make_swarm(tmp_path, ["model"], attempts=1)
    proposer = FakeSolver("model", [result(CANDIDATE_FOUND, flag="FLAG{ok}")])
    release_verifier = asyncio.Event()
    queued = asyncio.Event()
    calls = []

    class PausedVerifier(FakeSolver):
        async def run_until_done_or_gave_up(self):
            await release_verifier.wait()
            return await super().run_until_done_or_gave_up()

    verifier = PausedVerifier("model", [result(CANDIDATE_FOUND, flag="FLAG{ok}")])
    created = iter([proposer, verifier])
    monkeypatch.setattr(ChallengeSwarm, "_create_solver", lambda self, spec: next(created))

    class RecordingManager:
        async def record_and_schedule(self, *args, **kwargs):
            calls.append((args, kwargs))
            queued.set()

    swarm.writeup_manager = RecordingManager()
    running = asyncio.create_task(swarm.run())
    await asyncio.wait_for(queued.wait(), 1)
    assert not running.done()
    assert calls[0][0][2:4] == ("FLAG{ok}", "candidate_found")

    release_verifier.set()
    final = await asyncio.wait_for(running, 2)
    assert final is not None and final.status == CANDIDATE_FOUND


@pytest.mark.asyncio
async def test_candidate_is_reported_before_writeup_and_verification(tmp_path, monkeypatch):
    swarm = make_swarm(tmp_path, ["model"], attempts=1)
    proposer = FakeSolver("model", [result(CANDIDATE_FOUND, flag="FLAG{early}")])
    verifier = FakeSolver("model", [result(CANDIDATE_FOUND, flag="FLAG{early}")])
    created = iter([proposer, verifier])
    monkeypatch.setattr(ChallengeSwarm, "_create_solver", lambda self, spec: next(created))
    swarm.coordinator_inbox = asyncio.Queue()
    reported = []
    swarm.on_candidate = lambda flag, source: reported.append((flag, source))
    writeup_started = asyncio.Event()
    release_writeup = asyncio.Event()

    class PausedWriteup:
        async def record_and_schedule(self, *args, **kwargs):
            writeup_started.set()
            await release_writeup.wait()

    swarm.writeup_manager = PausedWriteup()
    running = asyncio.create_task(swarm.run())
    try:
        await asyncio.wait_for(writeup_started.wait(), 1)
        assert reported == [("FLAG{early}", "model")]
        message = swarm.coordinator_inbox.get_nowait()
        assert "FLAG{early}" in message and "unverified" in message
        assert swarm.candidate_registry.records["FLAG{early}"].verification_count == 0
        assert verifier.calls == 0
    finally:
        release_writeup.set()
    final = await asyncio.wait_for(running, 2)
    assert final is not None and final.status == CANDIDATE_FOUND


@pytest.mark.asyncio
async def test_streamed_candidate_is_reported_before_solver_finishes(tmp_path, monkeypatch):
    swarm = make_swarm(tmp_path, ["model"], attempts=1)
    swarm.coordinator_inbox = asyncio.Queue()
    reported = []
    swarm.on_candidate = lambda flag, source: reported.append((flag, source))
    streamed = asyncio.Event()
    release_solver = asyncio.Event()
    verifier_started = asyncio.Event()

    class StreamingSolver(FakeSolver):
        async def run_until_done_or_gave_up(self):
            self.calls += 1
            assert await swarm._make_candidate_fn("model")("FLAG{stream}", "target response") == (
                "Candidate reported as unverified."
            )
            streamed.set()
            await release_solver.wait()
            return result(CANDIDATE_FOUND, flag="FLAG{stream}")

    proposer = StreamingSolver("model", [])
    class StreamingVerifier(FakeSolver):
        async def run_until_done_or_gave_up(self):
            verifier_started.set()
            return await super().run_until_done_or_gave_up()

    verifier = StreamingVerifier("model", [result(CANDIDATE_FOUND, flag="FLAG{stream}")])
    created = iter([proposer, verifier])
    monkeypatch.setattr(ChallengeSwarm, "_create_solver", lambda self, spec: next(created))
    running = asyncio.create_task(swarm.run())
    try:
        await asyncio.wait_for(streamed.wait(), 1)
        await asyncio.wait_for(verifier_started.wait(), 1)
        assert not running.done() and not release_solver.is_set()
        assert reported == [("FLAG{stream}", "model")]
        assert "FLAG{stream}" in swarm.coordinator_inbox.get_nowait()
        record = swarm.candidate_registry.records["FLAG{stream}"]
        assert record.verification_count == 0
        assert record.evidence_by_source["model"] == ["target response"]
    finally:
        release_solver.set()
    final = await asyncio.wait_for(running, 2)
    assert final is not None and final.status == CANDIDATE_FOUND
    assert reported == [("FLAG{stream}", "model")]


@pytest.mark.asyncio
async def test_candidate_delivery_does_not_wait_for_message_bus(tmp_path, monkeypatch):
    swarm = make_swarm(tmp_path, ["model"])
    swarm.coordinator_inbox = asyncio.Queue()
    reported = []
    swarm.on_candidate = lambda flag, source: reported.append((flag, source))
    swarm.on_candidate_is_user_delivery = True
    release_bus = asyncio.Event()

    async def blocked_bus(*args, **kwargs):
        await release_bus.wait()

    monkeypatch.setattr(swarm.message_bus, "post_event", blocked_bus)
    delivery = asyncio.create_task(swarm._announce_candidate(
        "FLAG{early}", "model", evidence=("local checker accepted",),
    ))
    try:
        await asyncio.sleep(0)
        assert reported == [("FLAG{early}", "model")]
        assert "local checker accepted" in swarm.coordinator_inbox.get_nowait()
        record = swarm.candidate_registry.records["FLAG{early}"]
        assert record.created_at <= record.user_notified_at <= record.coordinator_forwarded_at
        assert record.platform_confirmed_at is None
        assert not delivery.done()
    finally:
        release_bus.set()
        await delivery


@pytest.mark.asyncio
async def test_rejected_candidate_starts_review_while_main_solver_continues(tmp_path, monkeypatch):
    from backend.hypothesis_tracking import HypothesisTracker
    from backend.tools.hypothesis import do_report_experiment

    swarm = make_swarm(tmp_path, ["model"], attempts=1)
    review_started = asyncio.Event()
    release_main = asyncio.Event()

    class MainSolver(FakeSolver):
        def __init__(self):
            super().__init__("model", [])
            self.hypothesis_tracker = HypothesisTracker()

        async def run_until_done_or_gave_up(self):
            await do_report_experiment(
                self.hypothesis_tracker, swarm.message_bus, "model", "primary_analysis",
                hypothesis_id="first-curve", claim="first curve is relevant", test_id="candidate-1",
                outcome="candidate_rejected", observation="checker rejected one value",
                scope="only candidate 1",
            )
            await release_main.wait()
            return result(GAVE_UP)

    class ReviewingSolver(FakeSolver):
        async def run_until_done_or_gave_up(self):
            assert "candidate does not refute the whole clue" in self.last_insights
            assert "checker rejected one value" in self.last_insights
            review_started.set()
            return result(GAVE_UP)

    main = MainSolver()
    reviewer = ReviewingSolver("model", [])
    created = iter([main, reviewer])
    monkeypatch.setattr(ChallengeSwarm, "_create_solver", lambda self, spec: next(created))
    running = asyncio.create_task(swarm.run())
    try:
        await asyncio.wait_for(review_started.wait(), 2)
        assert not release_main.is_set() and not running.done()
    finally:
        release_main.set()
        await asyncio.wait_for(running, 2)
    assert reviewer.stopped


@pytest.mark.asyncio
async def test_review_timeout_includes_startup(tmp_path, monkeypatch):
    swarm = make_swarm(tmp_path, ["model"])
    swarm.settings.hypothesis_review_timeout_seconds = 0.05
    reviewer = FakeSolver("model", [])

    async def stuck_start():
        await asyncio.Event().wait()

    reviewer.start = stuck_start
    monkeypatch.setattr(swarm, "_create_solver", lambda _spec: reviewer)
    await asyncio.wait_for(swarm._review_hypothesis("model", "review"), 1)
    assert reviewer.stopped


@pytest.mark.asyncio
async def test_candidate_verifier_startup_timeout_preserves_candidate(tmp_path, monkeypatch):
    swarm = make_swarm(tmp_path, ["model"], attempts=1)
    swarm.settings.candidate_verification_timeout_seconds = 0.05
    proposer = FakeSolver("model", [result(CANDIDATE_FOUND, flag="FLAG{candidate}")])
    verifier = FakeSolver("model", [])

    async def stuck_start():
        await asyncio.Event().wait()

    verifier.start = stuck_start
    created = iter([proposer, verifier])
    monkeypatch.setattr(swarm, "_create_solver", lambda _spec: next(created))
    final = await asyncio.wait_for(swarm.run(), 1)
    assert final is not None and final.status == CANDIDATE_FOUND
    assert proposer.stopped and verifier.stopped


@pytest.mark.asyncio
async def test_cancelling_swarm_stops_active_solver(tmp_path, monkeypatch):
    swarm = make_swarm(tmp_path, ["model"])
    entered = asyncio.Event()

    class WaitingSolver(FakeSolver):
        async def run_until_done_or_gave_up(self):
            entered.set()
            await asyncio.Event().wait()

    solver = WaitingSolver("model", [])
    monkeypatch.setattr(swarm, "_create_solver", lambda _spec: solver)
    running = asyncio.create_task(swarm.run())
    await asyncio.wait_for(entered.wait(), 1)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, 1)
    assert solver.stopped


@pytest.mark.asyncio
async def test_kill_cancels_verifier_waiting_in_startup(tmp_path, monkeypatch):
    swarm = make_swarm(tmp_path, ["model"], attempts=1)
    proposer = FakeSolver("model", [result(CANDIDATE_FOUND, flag="FLAG{candidate}")])
    verifier = FakeSolver("model", [])
    started = asyncio.Event()

    async def stuck_start():
        started.set()
        await asyncio.Event().wait()

    verifier.start = stuck_start
    created = iter([proposer, verifier])
    monkeypatch.setattr(swarm, "_create_solver", lambda _spec: next(created))
    running = asyncio.create_task(swarm.run())
    await asyncio.wait_for(started.wait(), 1)
    swarm.kill()
    final = await asyncio.wait_for(running, 1)
    assert final is not None and final.status == CANDIDATE_FOUND
    assert proposer.stopped and verifier.stopped


@pytest.mark.asyncio
async def test_verifier_can_run_when_main_solver_fills_container_capacity(tmp_path, monkeypatch):
    import backend.sandbox as sandbox_module
    from backend.sandbox import DockerSandbox

    monkeypatch.setattr(sandbox_module, "_start_semaphore", asyncio.Semaphore(1))
    peak = []

    class FakeContainer:
        async def delete(self, force):
            pass

    async def start_container(self):
        self._container = FakeContainer()
        peak.append(sandbox_module._capacity_in_use)

    monkeypatch.setattr(DockerSandbox, "_start_container", start_container)
    swarm = make_swarm(tmp_path, ["model"], attempts=1)

    class SandboxSolver(FakeSolver):
        def __init__(self, results):
            super().__init__("model", results)
            self.sandbox = DockerSandbox(image="unused", challenge_dir=str(tmp_path))

        async def start(self):
            await self.sandbox.start()

        async def stop(self):
            await self.sandbox.stop()
            self.stopped = True

    proposer = SandboxSolver([result(CANDIDATE_FOUND, flag="FLAG{candidate}")])
    verifier = SandboxSolver([result(GAVE_UP)])
    created = iter([proposer, verifier])
    monkeypatch.setattr(swarm, "_create_solver", lambda _spec: next(created))
    final = await asyncio.wait_for(swarm.run(), 2)
    assert final is not None and final.status == CANDIDATE_FOUND
    assert proposer.stopped and verifier.stopped
    assert peak == [1, 1]
    assert sandbox_module._capacity_in_use == 0


@pytest.mark.asyncio
async def test_identical_intermediate_evidence_does_not_confirm_offcuts_candidate(tmp_path, monkeypatch):
    shared = ("historical receipt contains handoff_id; final authentication not tested",)
    candidate = SolverResult("FLAG{intermediate}", CANDIDATE_FOUND, "extracted field", 1, 0.01, "", evidence=shared)
    swarm = make_swarm(tmp_path, ["model"], attempts=1)
    created = iter([FakeSolver("model", [candidate]), FakeSolver("model", [candidate])])
    monkeypatch.setattr(ChallengeSwarm, "_create_solver", lambda self, spec: next(created))
    final = await swarm.run()
    assert final is not None and final.status == CANDIDATE_FOUND
    assert not swarm.candidate_registry.verified(candidate.flag)
    assert "independence" in final.findings_summary


@pytest.mark.asyncio
async def test_runtime_end_to_end_verifier_promotes_candidate(tmp_path, monkeypatch):
    swarm = make_swarm(tmp_path, ["model"], attempts=1)
    candidate = "FLAG{runtime-proof}"

    class Sandbox:
        async def read_file(self, path):
            assert path == "/challenge/workspace/data-flow.json"
            return json.dumps([
                {
                    "name": "verifier-input",
                    "source": "artifact.bin",
                    "location": "[0:16]",
                    "transform": "none",
                    "status": "observed",
                }
            ])

        async def exec(self, command, timeout_s):
            assert command == "python verify.py"
            assert timeout_s == 120
            return SimpleNamespace(exit_code=0, stdout=candidate, stderr="")

    class VerifyingSolver(FakeSolver):
        def __init__(self):
            super().__init__("model", [])
            self.sandbox = Sandbox()
            self.verify_candidate = None

        async def run_until_done_or_gave_up(self):
            self.calls += 1
            proof = await self.verify_candidate(
                candidate,
                "delivery",
                "/challenge/workspace/data-flow.json",
                "python verify.py",
                "end-to-end",
                "local",
                120,
            )
            assert proof["verified"] is True
            return result(CANDIDATE_FOUND, flag=candidate)

    solver = VerifyingSolver()
    monkeypatch.setattr(swarm, "_create_solver", lambda _spec: solver)
    final = await asyncio.wait_for(swarm.run(), 2)
    assert final is not None
    assert final.status == VERIFIED
    assert final.flag == candidate
    assert final.verified_by == ("local:end-to-end",)


@pytest.mark.asyncio
async def test_timed_stagnation_starts_review_without_stopping_main_solver(tmp_path, monkeypatch):
    from backend.hypothesis_tracking import HypothesisTracker

    swarm = make_swarm(tmp_path, ["model"], attempts=1)
    swarm.settings.hypothesis_review_interval_seconds = 0.1
    review_started = asyncio.Event()
    release_main = asyncio.Event()

    class MainSolver(FakeSolver):
        def __init__(self):
            super().__init__("model", [])
            self.hypothesis_tracker = HypothesisTracker()

        async def run_until_done_or_gave_up(self):
            self.hypothesis_tracker.record(
                source="model", hypothesis_id="layout", claim="layout is correct", test_id="initial",
                outcome="progress", observation="partial layout", scope="local build",
            )
            await release_main.wait()
            return result(GAVE_UP)

    class ReviewingSolver(FakeSolver):
        async def run_until_done_or_gave_up(self):
            assert "No new progress" in self.last_insights
            review_started.set()
            return result(GAVE_UP)

    main = MainSolver()
    reviewer = ReviewingSolver("model", [])
    created = iter([main, reviewer])
    monkeypatch.setattr(ChallengeSwarm, "_create_solver", lambda self, spec: next(created))
    running = asyncio.create_task(swarm.run())
    try:
        await asyncio.wait_for(review_started.wait(), 2)
        assert not swarm.cancel_event.is_set() and not running.done()
    finally:
        release_main.set()
        await asyncio.wait_for(running, 2)


@pytest.mark.asyncio
async def test_platform_confirmation_during_verification_is_returned(tmp_path, monkeypatch):
    swarm = make_swarm(tmp_path, ["model"], attempts=1)
    proposer = FakeSolver("model", [result(CANDIDATE_FOUND, flag="FLAG{ok}")])

    class ConfirmingVerifier(FakeSolver):
        async def run_until_done_or_gave_up(self):
            swarm.record_confirmed_flag("FLAG{ok}")
            return result(FLAG_FOUND, flag="FLAG{ok}")

    verifier = ConfirmingVerifier("model", [])
    created = iter([proposer, verifier])
    monkeypatch.setattr(ChallengeSwarm, "_create_solver", lambda self, spec: next(created))
    final = await swarm.run()
    assert final is not None and final.status == FLAG_FOUND and final.flag == "FLAG{ok}"
    record = swarm.candidate_registry.records["FLAG{ok}"]
    assert record.platform_confirmed_at is not None


@pytest.mark.asyncio
async def test_verifier_streams_new_candidate_with_its_own_identity(tmp_path, monkeypatch):
    swarm = make_swarm(tmp_path, ["model"], attempts=1)
    reported = []
    swarm.on_candidate = lambda flag, source: reported.append((flag, source))
    proposer = FakeSolver("model", [result(CANDIDATE_FOUND, flag="FLAG{first}")])

    class StreamingVerifier(FakeSolver):
        report_candidate = None

        async def run_until_done_or_gave_up(self):
            await self.report_candidate("FLAG{second}", "alternative checker output")
            return result(GAVE_UP)

    verifier = StreamingVerifier("model", [])
    created = iter([proposer, verifier])
    monkeypatch.setattr(ChallengeSwarm, "_create_solver", lambda self, spec: next(created))
    await swarm.run()
    assert reported == [("FLAG{first}", "model"), ("FLAG{second}", "model#verifier")]
    assert set(swarm._verification_tasks) == {"FLAG{first}"}


@pytest.mark.asyncio
async def test_rejection_before_candidate_report_keeps_platform_timestamp(tmp_path):
    swarm = make_swarm(tmp_path, ["model"])
    await swarm.record_rejected_candidate("FLAG{late}", "platform rejected")
    assert not await swarm._announce_candidate("FLAG{late}", "model")
    record = swarm.candidate_registry.records["FLAG{late}"]
    assert record.platform_rejected_at is not None
    assert record.rejected_sources == {"platform"}


@pytest.mark.asyncio
async def test_failed_candidate_delivery_can_be_retried(tmp_path):
    swarm = make_swarm(tmp_path, ["model"])

    def failed(_flag, _source):
        raise OSError("output unavailable")

    swarm.on_candidate = failed
    report = swarm._make_candidate_fn("model")
    assert "No live candidate delivery" in await report("FLAG{retry}", "observed response")
    delivered = []
    swarm.on_candidate = lambda flag, source: delivered.append((flag, source))
    assert await report("FLAG{retry}", "observed response") == "Candidate reported as unverified."
    assert delivered == [("FLAG{retry}", "model")]


@pytest.mark.asyncio
async def test_candidate_timing_uses_coordinator_trace_after_solver_finishes(tmp_path):
    swarm = make_swarm(tmp_path, ["model"])
    events = []
    swarm.event_tracer = SimpleNamespace(event=lambda name, **fields: events.append((name, fields)))
    swarm.coordinator_inbox = asyncio.Queue()
    await swarm._announce_candidate("FLAG{late}", "model")
    swarm.record_confirmed_flag("FLAG{late}")
    assert [fields["stage"] for _, fields in events] == ["candidate_reported", "platform_confirmed"]
    assert events[0][1]["coordinator_forwarded_at"] is not None
    assert events[0][1]["user_notified_at"] is None
    assert events[1][1]["platform_confirmed_at"] is not None
    assert "FLAG{late}" not in repr(events)
