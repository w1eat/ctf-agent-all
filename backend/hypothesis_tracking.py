"""Track explicitly reported tests without inferring meaning from tool output."""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass, field

_OUTCOMES = frozenset(
    {"progress", "no_new_evidence", "candidate_rejected", "hypothesis_contradicted"}
)


@dataclass(frozen=True)
class _TestReport:
    outcome: str
    observation: str
    scope: str


@dataclass
class _Hypothesis:
    claim: str
    tests: OrderedDict[str, _TestReport] = field(default_factory=OrderedDict)
    consecutive_no_progress: int = 0
    stagnation_alerted: bool = False
    last_progress_at: float = field(default_factory=time.monotonic)
    last_review_at: float | None = None


def _text(value: object, name: str, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a non-empty string of at most {limit} characters")
    value = value.strip()
    if not value or len(value) > limit:
        raise ValueError(f"{name} must be a non-empty string of at most {limit} characters")
    return value


def _positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


class HypothesisTracker:
    """Keep bounded, per-source reports for a single challenge.

    Reports and their outcome labels are solver assertions, not verified evidence.
    Idempotency is retained for the most recent ``max_tests_per_hypothesis`` tests
    of each of the most recent ``max_hypotheses`` hypotheses.
    """

    def __init__(
        self,
        *,
        no_progress_threshold: int = 3,
        max_hypotheses: int = 200,
        max_tests_per_hypothesis: int = 128,
    ) -> None:
        self.no_progress_threshold = _positive_int(no_progress_threshold, "no_progress_threshold")
        self.max_hypotheses = _positive_int(max_hypotheses, "max_hypotheses")
        self.max_tests_per_hypothesis = _positive_int(
            max_tests_per_hypothesis, "max_tests_per_hypothesis"
        )
        self._hypotheses: OrderedDict[tuple[str, str], _Hypothesis] = OrderedDict()

    def record(
        self,
        *,
        source: str,
        hypothesis_id: str,
        test_id: str,
        outcome: str,
        observation: str,
        scope: str,
        claim: str,
    ) -> dict[str, object]:
        """Record one explicit test and return any one-time review request.

        The scope should identify exactly what was tested. Reusing a retained
        test ID with different contents or changing an existing claim is an
        error; use a new ID for a different experiment or claim.
        """
        source = _text(source, "source", 128)
        hypothesis_id = _text(hypothesis_id, "hypothesis_id", 128)
        test_id = _text(test_id, "test_id", 128)
        outcome = _text(outcome, "outcome", 64)
        observation = _text(observation, "observation", 2000)
        scope = _text(scope, "scope", 1000)
        claim = _text(claim, "claim", 1500)
        if outcome not in _OUTCOMES:
            raise ValueError(f"outcome must be one of: {', '.join(sorted(_OUTCOMES))}")

        key = (source, hypothesis_id)
        state = self._hypotheses.get(key)
        if state is not None and state.claim != claim:
            raise ValueError("claim differs from the existing hypothesis; use a new hypothesis_id")

        report = _TestReport(outcome=outcome, observation=observation, scope=scope)
        if state is not None and test_id in state.tests:
            if state.tests[test_id] != report:
                raise ValueError("test_id already exists with different contents")
            return self._result(
                source, hypothesis_id, test_id, report, claim, state, "duplicate", ""
            )

        if state is None:
            if len(self._hypotheses) >= self.max_hypotheses:
                self._hypotheses.popitem(last=False)
            state = _Hypothesis(claim=claim)
            self._hypotheses[key] = state
        else:
            self._hypotheses.move_to_end(key)

        state.tests[test_id] = report
        if len(state.tests) > self.max_tests_per_hypothesis:
            state.tests.popitem(last=False)

        review_message = ""
        if outcome == "no_new_evidence":
            state.consecutive_no_progress += 1
            if (
                state.consecutive_no_progress >= self.no_progress_threshold
                and not state.stagnation_alerted
            ):
                state.stagnation_alerted = True
                review_message = (
                    "Several distinct tests reported no new evidence for this hypothesis. "
                    "Review shared assumptions and choose a discriminating test; "
                    "do not interrupt a progressing task solely for this warning."
                )
        else:
            state.consecutive_no_progress = 0
            state.stagnation_alerted = False
            if outcome == "progress":
                state.last_progress_at = time.monotonic()
            if outcome == "candidate_rejected":
                review_message = (
                    "Review the rejected candidate and this test's scope. Only the reported "
                    "candidate or test is rejected; consider a competing explanation."
                )
            elif outcome == "hypothesis_contradicted":
                review_message = (
                    "Review the reported contradiction, its evidence and scope, and a competing "
                    "explanation. The hypothesis is not automatically disproved."
                )

        if review_message:
            state.last_review_at = time.monotonic()

        return self._result(
            source, hypothesis_id, test_id, report, claim, state, "recorded", review_message
        )

    def overdue_reviews(self, interval_seconds: float, *, now: float | None = None) -> list[dict[str, object]]:
        """Request a periodic review for reported hypotheses without new progress."""
        if interval_seconds <= 0:
            return []
        now = time.monotonic() if now is None else now
        reviews = []
        for (source, hypothesis_id), state in self._hypotheses.items():
            last_activity = max(state.last_progress_at, state.last_review_at or state.last_progress_at)
            if now - last_activity < interval_seconds or not state.tests:
                continue
            test_id = next(reversed(state.tests))
            report = state.tests[test_id]
            state.last_review_at = now
            reviews.append(self._result(
                source, hypothesis_id, test_id, report, state.claim, state, "overdue",
                "No new progress has been reported for this hypothesis during the review interval. "
                "Check the evidence, script assumptions and a competing explanation; "
                "do not interrupt a computation that is making progress.",
            ))
        return reviews

    @staticmethod
    def _result(
        source: str,
        hypothesis_id: str,
        test_id: str,
        report: _TestReport,
        claim: str,
        state: _Hypothesis,
        status: str,
        review_message: str,
    ) -> dict[str, object]:
        return {
            "status": status,
            "source": source,
            "hypothesis_id": hypothesis_id,
            "test_id": test_id,
            "claim": claim,
            "outcome": report.outcome,
            "observation": report.observation,
            "scope": report.scope,
            "report_verified": False,
            "hypothesis_status": "open",
            "consecutive_no_progress": state.consecutive_no_progress,
            "review_requested": bool(review_message),
            "review_message": review_message,
        }

    def snapshot(self) -> list[dict[str, object]]:
        """Return bounded hypothesis summaries without treating reports as facts."""
        return [
            {
                "source": source,
                "hypothesis_id": hypothesis_id,
                "claim": state.claim,
                "hypothesis_status": "open",
                "consecutive_no_progress": state.consecutive_no_progress,
                "recorded_tests": len(state.tests),
            }
            for (source, hypothesis_id), state in self._hypotheses.items()
        ]
