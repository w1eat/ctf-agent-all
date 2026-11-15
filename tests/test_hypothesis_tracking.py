import pytest

from backend.hypothesis_tracking import HypothesisTracker


def report(
    tracker: HypothesisTracker,
    test_id: str,
    outcome: str,
    *,
    source: str = "solver-a",
    hypothesis_id: str = "first-curve",
    claim: str = "The first curve is relevant",
    observation: str = "The specified test returned no new evidence",
    scope: str = "Only this candidate was tested",
) -> dict[str, object]:
    return tracker.record(
        source=source,
        hypothesis_id=hypothesis_id,
        test_id=test_id,
        outcome=outcome,
        observation=observation,
        scope=scope,
        claim=claim,
    )


def test_candidate_rejection_only_requests_scoped_review():
    tracker = HypothesisTracker()
    result = report(
        tracker,
        "candidate-one",
        "candidate_rejected",
        observation="The real checker rejected this exact input",
        scope="Only candidate one",
    )

    assert result["review_requested"] is True
    assert "Only the reported candidate or test" in result["review_message"]
    assert result["hypothesis_status"] == "open"
    assert result["report_verified"] is False
    assert tracker.snapshot()[0]["hypothesis_status"] == "open"


def test_time_based_review_uses_progress_not_repeated_tests():
    tracker = HypothesisTracker()
    report(tracker, "one", "progress")
    state = tracker._hypotheses[("solver-a", "first-curve")]
    started = state.last_progress_at
    report(tracker, "two", "no_new_evidence")
    assert tracker.overdue_reviews(60, now=started + 59) == []
    review = tracker.overdue_reviews(60, now=started + 60)
    assert len(review) == 1 and review[0]["review_requested"]
    assert review[0]["hypothesis_status"] == "open"
    assert tracker.overdue_reviews(60, now=started + 61) == []
    assert len(tracker.overdue_reviews(60, now=started + 120)) == 1


def test_explicit_contradiction_requests_review_not_automatic_disproof():
    tracker = HypothesisTracker()
    result = report(tracker, "conflict", "hypothesis_contradicted")

    assert result["review_requested"] is True
    assert "not automatically disproved" in result["review_message"]
    assert result["hypothesis_status"] == "open"
    assert result["report_verified"] is False


def test_rejected_candidate_resets_stagnation_without_rejecting_claim():
    tracker = HypothesisTracker()
    report(tracker, "test-1", "no_new_evidence")
    report(tracker, "test-2", "no_new_evidence")
    rejected = report(tracker, "candidate", "candidate_rejected")
    after = report(tracker, "test-3", "no_new_evidence")

    assert rejected["review_requested"] is True
    assert rejected["consecutive_no_progress"] == 0
    assert after["consecutive_no_progress"] == 1
    assert after["review_requested"] is False
    assert after["hypothesis_status"] == "open"


def test_three_distinct_no_progress_tests_trigger_once_until_progress():
    tracker = HypothesisTracker()
    first = report(tracker, "test-1", "no_new_evidence")
    second = report(tracker, "test-2", "no_new_evidence")
    third = report(tracker, "test-3", "no_new_evidence")
    fourth = report(tracker, "test-4", "no_new_evidence")

    assert first["consecutive_no_progress"] == 1
    assert second["review_requested"] is False
    assert third["consecutive_no_progress"] == 3
    assert third["review_requested"] is True
    assert "do not interrupt a progressing task" in third["review_message"]
    assert fourth["consecutive_no_progress"] == 4
    assert fourth["review_requested"] is False

    assert report(tracker, "progress-1", "progress")["consecutive_no_progress"] == 0
    assert report(tracker, "test-5", "no_new_evidence")["review_requested"] is False
    assert report(tracker, "test-6", "no_new_evidence")["review_requested"] is False
    assert report(tracker, "test-7", "no_new_evidence")["review_requested"] is True


def test_duplicate_is_idempotent_and_conflicting_reuse_is_rejected():
    tracker = HypothesisTracker(no_progress_threshold=1)
    first = report(tracker, "test-1", "no_new_evidence")
    duplicate = report(tracker, "test-1", "no_new_evidence")

    assert first["review_requested"] is True
    assert duplicate["status"] == "duplicate"
    assert duplicate["review_requested"] is False
    assert duplicate["consecutive_no_progress"] == 1
    with pytest.raises(ValueError, match="test_id already exists"):
        report(tracker, "test-1", "progress")
    assert tracker.snapshot()[0]["recorded_tests"] == 1


def test_source_and_hypothesis_ids_are_isolated():
    tracker = HypothesisTracker()
    report(tracker, "test-1", "no_new_evidence")
    report(tracker, "test-2", "no_new_evidence")

    other_source = report(tracker, "test-1", "no_new_evidence", source="solver-b")
    other_hypothesis = report(tracker, "test-1", "no_new_evidence", hypothesis_id="other")
    assert other_source["consecutive_no_progress"] == 1
    assert other_hypothesis["consecutive_no_progress"] == 1
    assert other_source["review_requested"] is False
    assert len(tracker.snapshot()) == 3


def test_claim_cannot_be_silently_replaced_for_same_id():
    tracker = HypothesisTracker()
    report(tracker, "test-1", "no_new_evidence")
    with pytest.raises(ValueError, match="new hypothesis_id"):
        report(tracker, "test-2", "progress", claim="A different claim")
    assert tracker.snapshot()[0]["consecutive_no_progress"] == 1


@pytest.mark.parametrize(
    ("field_name", "bad_value"),
    [
        ("source", ""),
        ("hypothesis_id", " "),
        ("test_id", None),
        ("outcome", "verified"),
        ("observation", ""),
        ("scope", ""),
        ("claim", ""),
    ],
)
def test_invalid_reports_do_not_mutate_tracker(field_name, bad_value):
    tracker = HypothesisTracker()
    values = {
        "source": "solver-a",
        "hypothesis_id": "h1",
        "test_id": "t1",
        "outcome": "progress",
        "observation": "result",
        "scope": "the checked input",
        "claim": "a claim",
    }
    values[field_name] = bad_value
    with pytest.raises(ValueError):
        tracker.record(**values)
    assert tracker.snapshot() == []


@pytest.mark.parametrize("bad_limit", [0, -1, True, 1.5, "3"])
def test_invalid_limits_are_rejected(bad_limit):
    with pytest.raises(ValueError, match="positive integer"):
        HypothesisTracker(no_progress_threshold=bad_limit)


def test_storage_is_bounded_for_hypotheses_and_tests():
    tracker = HypothesisTracker(max_hypotheses=2, max_tests_per_hypothesis=2)
    for test_id in ("test-1", "test-2", "test-3"):
        report(tracker, test_id, "progress")
    assert tracker.snapshot()[0]["recorded_tests"] == 2

    report(tracker, "test-1", "progress", hypothesis_id="second")
    report(tracker, "test-1", "progress", hypothesis_id="third")
    assert [item["hypothesis_id"] for item in tracker.snapshot()] == ["second", "third"]
