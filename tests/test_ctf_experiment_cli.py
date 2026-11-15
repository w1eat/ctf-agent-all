from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

from tools.ctf_experiment import main, record_experiment


def report(test_id, outcome="no_new_evidence", **changes):
    values = {
        "source": "recon", "hypothesis_id": "first-curve", "test_id": test_id,
        "outcome": outcome, "observation": "one candidate did not match",
        "scope": "only that candidate", "claim": "the first curve is relevant",
    }
    values.update(changes)
    return values


def test_rejected_candidate_requests_scoped_review(tmp_path):
    result = record_experiment(tmp_path, **report("candidate", "candidate_rejected"))
    assert result["review_requested"] is True
    assert result["hypothesis_status"] == "open"
    assert result["report_verified"] is False
    assert "Only the reported candidate or test" in result["review_message"]


def test_stagnation_persists_across_calls_and_duplicates_do_not_count(tmp_path):
    assert not record_experiment(tmp_path, **report("one"))["review_requested"]
    assert record_experiment(tmp_path, **report("one"))["status"] == "duplicate"
    assert not record_experiment(tmp_path, **report("two"))["review_requested"]
    assert record_experiment(tmp_path, **report("three"))["review_requested"]
    assert not record_experiment(tmp_path, **report("four"))["review_requested"]
    assert record_experiment(tmp_path, **report("progress", "progress"))["consecutive_no_progress"] == 0


def test_concurrent_reports_are_serialized_without_losing_events(tmp_path):
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda i: record_experiment(tmp_path, **report(str(i))), range(3)))
    assert sum(result["review_requested"] for result in results) == 1
    assert max(result["consecutive_no_progress"] for result in results) == 3


def test_cli_rejects_conflicting_test_id_without_mutating_prior_data(tmp_path, capsys):
    args = [
        "--workspace", str(tmp_path), "--source", "recon", "--hypothesis-id", "h1",
        "--claim", "claim", "--test-id", "t1", "--outcome", "no_new_evidence",
        "--observation", "first", "--scope", "one input",
    ]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "recorded"
    args[args.index("first")] = "different"
    assert main(args) == 2
    assert "different contents" in json.loads(capsys.readouterr().out)["error"]
    args[args.index("different")] = "first"
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "duplicate"


def test_invalid_workspace_does_not_create_a_ledger(tmp_path, capsys):
    args = [
        "--workspace", str(tmp_path / "missing"), "--source", "recon", "--hypothesis-id", "h1",
        "--claim", "claim", "--test-id", "t1", "--outcome", "progress",
        "--observation", "result", "--scope", "one input",
    ]
    assert main(args) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "error"
    assert not (tmp_path / "missing").exists()
