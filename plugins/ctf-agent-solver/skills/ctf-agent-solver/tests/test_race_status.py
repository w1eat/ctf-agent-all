"""Integration checks for the plugin's read-only experiment summary."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "race_status.py"
TASK_SCRIPT = SCRIPT.with_name("race_tasks.py")
REPOSITORY = Path(os.environ.get("CTF_AGENT_ROOT") or Path.cwd())


class RaceStatusTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "run-\u6d4b\u8bd5"
        self.root.mkdir()
        self.primary = self.root / "primary"
        self.primary.mkdir()
        self.alternative = self.root / "alternative"
        self.alternative.mkdir()

    def record(self, hypothesis: str, test_id: str, outcome: str) -> None:
        command = [
            sys.executable,
            "-B",
            "-m",
            "tools.ctf_experiment",
            "--workspace",
            str(self.primary),
            "--source",
            "solver-a",
            "--hypothesis-id",
            hypothesis,
            "--claim",
            f"claim-{hypothesis}",
            "--test-id",
            test_id,
            "--outcome",
            outcome,
            "--observation",
            f"result-{test_id}",
            "--scope",
            "fixture",
        ]
        subprocess.run(command, cwd=REPOSITORY, check=True, capture_output=True, text=True)

    def status(self, *workspaces: Path) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, "-B", str(SCRIPT), "--run-dir", str(self.root)]
        for workspace in workspaces:
            command.extend(["--workspace", str(workspace)])
        return subprocess.run(command, capture_output=True, text=True, encoding="utf-8")

    def test_tracker_reports_are_summarized_without_modifying_ledger(self) -> None:
        self.record("layout", "a", "no_new_evidence")
        self.record("layout", "a", "no_new_evidence")
        self.record("layout", "b", "no_new_evidence")
        self.record("layout", "c", "no_new_evidence")
        self.record("candidate", "d", "candidate_rejected")
        self.record("candidate", "e", "no_new_evidence")

        ledger = self.primary / ".ctf-experiments.sqlite3"
        original_bytes = ledger.read_bytes()
        result = self.status(self.primary, self.alternative, self.primary)
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        self.assertEqual(len(summary["workspaces"]), 2)
        self.assertEqual(summary["task_board"]["status"], "unreported")
        self.assertFalse((self.root / ".ctf-race-tasks.sqlite3").exists())
        primary, alternative = summary["workspaces"]
        self.assertEqual(primary["status"], "available")
        self.assertEqual(alternative["status"], "unreported")
        self.assertFalse((self.alternative / ".ctf-experiments.sqlite3").exists())
        self.assertEqual(ledger.read_bytes(), original_bytes)

        hypotheses = {item["hypothesis_id"]: item for item in primary["hypotheses"]}
        self.assertEqual(hypotheses["layout"]["tests"], 3)
        self.assertTrue(hypotheses["layout"]["review_requested"])
        self.assertFalse(hypotheses["candidate"]["review_requested"])
        self.assertEqual(summary["current_review_count"], 1)
        self.assertEqual(summary["recorded_review_event_count"], 2)
        self.assertEqual(
            {event["reason"] for event in primary["review_events"]},
            {"three_no_new_evidence", "candidate_rejected"},
        )
        self.assertEqual(len({event["event_id"] for event in primary["review_events"]}), 2)

    def test_progress_resets_the_current_stagnation_count(self) -> None:
        for test_id in ("a", "b", "c"):
            self.record("layout", test_id, "no_new_evidence")
        self.record("layout", "d", "progress")
        result = self.status(self.primary)
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        hypothesis = summary["workspaces"][0]["hypotheses"][0]
        self.assertEqual(hypothesis["consecutive_no_new_evidence"], 0)
        self.assertFalse(hypothesis["review_requested"])
        self.assertEqual(summary["current_review_count"], 0)
        self.assertEqual(summary["recorded_review_event_count"], 1)

    def test_missing_and_corrupt_inputs_remain_unknown(self) -> None:
        corrupt = self.primary / ".ctf-experiments.sqlite3"
        corrupt.write_bytes(b"not a database")
        missing_workspace = self.root / "not-created"
        result = self.status(self.primary, self.alternative, missing_workspace)
        self.assertEqual(result.returncode, 0, result.stderr)
        statuses = [item["status"] for item in json.loads(result.stdout)["workspaces"]]
        self.assertEqual(statuses, ["unavailable", "unreported", "unavailable"])
        self.assertEqual(corrupt.read_bytes(), b"not a database")
        self.assertFalse(missing_workspace.exists())

    def test_malformed_report_does_not_hide_other_workspaces(self) -> None:
        self.record("valid", "a", "progress")
        malformed = self.alternative / ".ctf-experiments.sqlite3"
        with closing(sqlite3.connect(malformed)) as connection, connection:
            connection.execute(
                "CREATE TABLE ctf_experiment_reports "
                "(id INTEGER, source TEXT, hypothesis_id TEXT, test_id TEXT, "
                "outcome TEXT, observation TEXT, scope TEXT, claim TEXT)"
            )
            connection.execute(
                "INSERT INTO ctf_experiment_reports VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (1, "solver", "hypothesis", "test", "progress", None, "scope", "claim"),
            )
        result = self.status(self.alternative, self.primary)
        self.assertEqual(result.returncode, 0, result.stderr)
        statuses = [item["status"] for item in json.loads(result.stdout)["workspaces"]]
        self.assertEqual(statuses, ["unavailable", "available"])

    def test_large_summaries_prioritize_reviews_and_report_truncation(self) -> None:
        self.record("seed", "seed", "progress")
        ledger = self.primary / ".ctf-experiments.sqlite3"
        with closing(sqlite3.connect(ledger)) as connection, connection:
            connection.executemany(
                "INSERT INTO ctf_experiment_reports "
                "(source, hypothesis_id, test_id, outcome, observation, scope, claim) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        "solver-b",
                        f"hyp-{index}",
                        f"test-{index}",
                        "candidate_rejected" if index == 0 else "progress",
                        "x" * 600,
                        "fixture",
                        "claim",
                    )
                    for index in range(25)
                ],
            )
        result = self.status(self.primary)
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        primary = summary["workspaces"][0]
        self.assertEqual(len(primary["hypotheses"]), 20)
        self.assertEqual(primary["omitted_hypotheses"], 6)
        self.assertEqual(summary["current_review_count"], 1)
        self.assertEqual(primary["hypotheses"][0]["hypothesis_id"], "hyp-0")
        self.assertTrue(primary["hypotheses"][0]["observation_truncated"])
        self.assertEqual(len(primary["hypotheses"][0]["observation"]), 400)

    def test_workspace_outside_run_is_rejected(self) -> None:
        result = self.status(Path(self.temporary.name))
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stderr)["status"], "error")

    def test_task_results_and_experiment_reports_share_references_without_writes(self) -> None:
        self.record("layout", "a", "hypothesis_contradicted")
        event_file = self.root / "task-events.json"
        event_file.write_text(json.dumps({"events": [
            {
                "event_id": "task-assigned", "type": "assign", "task_id": "layout-1",
                "owner": "solver-a", "route": "layout:sample", "hypothesis_id": "layout",
                "claim": "The sample has fixed boundaries", "experiment": "Check lengths",
                "support_signal": "Lengths match", "refute_signal": "A boundary mismatch",
                "budget_seconds": 120,
            },
            {
                "event_id": "task-result", "type": "update", "task_id": "layout-1",
                "owner": "solver-a", "state": "completed", "result": "A boundary mismatch",
                "outcome": "hypothesis_contradicted", "test_ids": ["layout/a"],
            },
        ]}), encoding="utf-8")
        subprocess.run(
            [sys.executable, "-B", str(TASK_SCRIPT), "--run-dir", str(self.root),
             "apply", "--file", str(event_file)],
            check=True, capture_output=True,
        )
        database = self.root / ".ctf-race-tasks.sqlite3"
        original_bytes = database.read_bytes()
        result = self.status(self.primary)
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        task = summary["task_board"]["tasks"][0]
        report = summary["workspaces"][0]["hypotheses"][0]
        self.assertEqual(task["state"], "completed")
        self.assertEqual(task["test_ids"], [f"{report['hypothesis_id']}/{report['latest_test_id']}"])
        self.assertEqual(summary["current_review_count"], 1)
        self.assertEqual(database.read_bytes(), original_bytes)

    def test_corrupt_task_board_does_not_hide_experiment_reports(self) -> None:
        self.record("layout", "a", "progress")
        database = self.root / ".ctf-race-tasks.sqlite3"
        database.write_bytes(b"not a database")
        result = self.status(self.primary)
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        self.assertEqual(summary["task_board"]["status"], "unavailable")
        self.assertEqual(summary["workspaces"][0]["status"], "available")
        self.assertEqual(database.read_bytes(), b"not a database")


if __name__ == "__main__":
    unittest.main()
