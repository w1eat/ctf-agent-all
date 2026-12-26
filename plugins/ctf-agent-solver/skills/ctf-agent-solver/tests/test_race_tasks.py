"""Behavioral checks for task handoff, evidence retention, and review checkpoints."""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "race_tasks.py"
SPEC = importlib.util.spec_from_file_location("race_tasks", SCRIPT)
tasks = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tasks)


def assignment(task_id: str = "layout-1", **fields: object) -> dict:
    return {
        "event_id": f"{task_id}-assigned", "type": "assign", "task_id": task_id,
        "owner": "solver-a", "route": "records:sample-a:byte-order",
        "hypothesis_id": "record-layout", "claim": "Fields encode record boundaries",
        "experiment": "Check both byte orders against five observed lengths and checksums",
        "support_signal": "One interpretation matches every sampled record",
        "refute_signal": "Both interpretations violate at least one boundary",
        "budget_seconds": 120, **fields,
    }


def update(state: str, task_id: str = "layout-1", **fields: object) -> dict:
    return {
        "event_id": f"{task_id}-{state}", "type": "update", "task_id": task_id,
        "owner": "solver-a", "state": state, **fields,
    }


class RaceTasksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "run-测试"
        self.root.mkdir()
        self.database = self.root / tasks.DATABASE

    def status(self, now: float = 1000, task_id: str | None = None) -> dict:
        return tasks.summarize_tasks(self.root, now=now, task_id=task_id)

    def apply(self, *events: dict, now: float = 100) -> dict:
        return tasks.apply_events(self.root, list(events), now=now)

    def cli(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--run-dir", str(self.root), *arguments],
            capture_output=True, text=True, encoding="utf-8",
            env={**os.environ, "PYTHONIOENCODING": "ascii"},
        )

    def test_unreported_status_does_not_create_a_database(self) -> None:
        self.assertEqual(self.status()["status"], "unreported")
        result = self.cli("status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["tasks"], [])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_handoff_completion_links_the_observed_result(self) -> None:
        self.apply(assignment())
        self.assertEqual(self.status(129)["attention_count"], 0)
        self.assertEqual(self.status(130)["tasks"][0]["attention"], "acknowledgment_missing")
        self.apply(update("accepted"), now=140)
        self.assertEqual(self.status(259)["attention_count"], 0)
        self.assertEqual(self.status(260)["tasks"][0]["attention"], "review_due")
        self.apply(update("running"), now=270)
        self.assertEqual(self.status(389)["attention_count"], 0)
        self.apply(update(
            "completed", result="Both orders fail within the five sampled records",
            outcome="hypothesis_contradicted", artifacts=["solver-a/result.json"],
            test_ids=["record-layout/test-1"],
        ), now=300)
        before = self.database.read_bytes()
        summary = self.status()
        task = summary["tasks"][0]
        self.assertEqual(summary["counts"]["completed"], 1)
        self.assertEqual(summary["attention_count"], 0)
        self.assertEqual(task["outcome"], "hypothesis_contradicted")
        self.assertEqual(task["artifacts"], ["solver-a/result.json"])
        self.assertEqual(task["test_ids"], ["record-layout/test-1"])
        self.assertIsNotNone(task["acknowledged_at"])
        self.assertIsNotNone(task["started_at"])
        self.assertEqual(self.database.read_bytes(), before)

    def test_fast_result_needs_no_separate_acknowledgment(self) -> None:
        self.apply(assignment(), update(
            "completed", result="Observed the sample boundary", test_ids=["layout/fast-1"],
        ))
        task = self.status()["tasks"][0]
        self.assertEqual(task["state"], "completed")
        self.assertIsNotNone(task["acknowledged_at"])
        self.assertIsNone(task["started_at"])
        with self.assertRaisesRegex(ValueError, "invalid task transition"):
            self.apply(update("accepted"))
        self.assertEqual(self.status()["tasks"][0]["state"], "completed")

    def test_owner_and_route_conflicts_do_not_block_distinct_tests_of_one_hypothesis(self) -> None:
        self.apply(assignment())
        for fields in ({"route": "another-experiment"}, {"owner": "solver-b"}):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, "active task"):
                self.apply(assignment("layout-2", **fields))
        self.apply(assignment("layout-2", owner="solver-b", route="independent-reference"))
        summary = self.status()
        self.assertEqual(len(summary["tasks"]), 2)
        self.assertEqual({task["hypothesis_id"] for task in summary["tasks"]}, {"record-layout"})

    def test_conflicting_batch_rolls_back_tasks_and_event_ids(self) -> None:
        self.apply(assignment())
        second = assignment("layout-2", owner="solver-b", route="reference")
        with self.assertRaisesRegex(ValueError, "active task"):
            self.apply(second, assignment("layout-3", owner="solver-c"))
        self.assertEqual(len(self.status()["tasks"]), 1)
        replay = self.apply(second)
        self.assertEqual(replay["events"][0]["status"], "recorded")

    def test_event_replay_is_idempotent_and_changed_replay_is_rejected(self) -> None:
        event = assignment()
        self.apply(event)
        original = self.status()
        self.assertEqual(self.apply(event, now=900)["events"][0]["status"], "duplicate")
        self.assertEqual(self.status(), original)
        with self.assertRaisesRegex(ValueError, "different content"):
            self.apply({**event, "budget_seconds": 150})
        self.assertEqual(self.status(), original)

    def test_review_never_cancels_running_work_or_releases_its_owner(self) -> None:
        self.apply(assignment(), update("running", result="Five records processed",
                                      artifacts=["solver-a/progress.json"], outcome="progress"))
        self.apply(update("running", event_id="heartbeat"), now=300)
        task = self.status(301)["tasks"][0]
        self.assertEqual(task["attention"], "review_due")
        self.assertEqual(task["state"], "running")
        self.assertEqual(task["result"], "Five records processed")
        self.assertEqual(task["artifacts"], ["solver-a/progress.json"])
        with self.assertRaisesRegex(ValueError, "active task"):
            self.apply(assignment("follow-up", route="another-route"), now=500)
        extension = update("running", event_id="observed-progress", result="Ten records processed",
                           review_after_seconds=60)
        self.apply(extension, now=310)
        self.assertEqual(self.status(369)["attention_count"], 0)
        self.apply(extension, now=380)
        self.assertEqual(self.status(381)["tasks"][0]["attention"], "review_due")
        self.assertEqual(self.status()["tasks"][0]["state"], "running")

    def test_terminal_results_do_not_reuse_intermediate_evidence(self) -> None:
        self.apply(assignment(), update("running", result="Observed partial data",
                                      artifacts=["partial.json"], outcome="progress"))
        with self.assertRaisesRegex(ValueError, "artifact or experiment"):
            self.apply(update("completed", result="Finished"))
        self.apply(update("blocked", result="Input sample is missing"))
        task = self.status()["tasks"][0]
        self.assertEqual(task["outcome"], "")
        self.assertEqual(task["artifacts"], [])

    def test_cancellation_allows_fresh_task_but_late_result_cannot_reopen_old_one(self) -> None:
        self.apply(assignment(), update("running"))
        with self.assertRaisesRegex(ValueError, "owner"):
            self.apply(update("cancelled", owner="solver-b", result="Process stopped"))
        self.apply(update("cancelled", result="Owner confirmed the process exited"), assignment("next"))
        with self.assertRaisesRegex(ValueError, "invalid task transition"):
            self.apply(update("completed", result="Late result", artifacts=["old.json"]))
        summary = self.status()
        self.assertEqual(summary["counts"]["cancelled"], 1)
        self.assertEqual(summary["counts"]["queued"], 1)
        with self.assertRaisesRegex(ValueError, "task ID already exists"):
            self.apply(assignment(event_id="new-event-id"))

    def test_invalid_events_are_rejected_before_creating_a_database(self) -> None:
        invalid = [
            assignment(budget_seconds=True), assignment(budget_seconds=0),
            assignment(owner=""), assignment(unexpected="field"),
            update("queued"), update("blocked"),
            update("completed", result="No referenced evidence"),
            update("completed", result="Bad references", artifacts="not-a-list"),
            update("running", review_after_seconds=60),
            update("accepted", result="Observed", review_after_seconds=60),
            update("running", outcome="platform_confirmed"),
        ]
        for event in invalid:
            with self.subTest(event=event), self.assertRaises(ValueError):
                self.apply(event)
            self.assertFalse(self.database.exists())

    def test_summary_bounds_keep_attention_visible_and_specific_task_accessible(self) -> None:
        events = [assignment("needs-ack")]
        for index in range(42):
            task_id = f"done-{index}"
            events.extend([
                assignment(task_id, owner="solver-b", route="other-route"),
                update("completed", task_id, owner="solver-b", result="x" * 600,
                       artifacts=[f"solver-b/{index}.json"]),
            ])
        self.apply(*events)
        summary = self.status()
        self.assertEqual(len(summary["tasks"]), 40)
        self.assertEqual(summary["omitted_tasks"], 3)
        self.assertEqual(summary["attention_count"], 1)
        self.assertEqual(summary["tasks"][0]["task_id"], "needs-ack")
        selected = self.status(task_id="done-41")["tasks"][0]
        self.assertEqual(len(selected["result"]), 400)
        self.assertIn("result", selected["truncated_fields"])
        self.assertEqual(self.status(task_id="unknown")["status"], "unavailable")

    def test_corrupt_database_is_unavailable_and_remains_unchanged(self) -> None:
        self.database.write_bytes(b"not a task database")
        self.assertEqual(self.status()["status"], "unavailable")
        result = self.cli("status")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["status"], "unavailable")
        self.assertEqual(self.database.read_bytes(), b"not a task database")

    def test_malformed_record_returns_an_error_and_rolls_back_updates(self) -> None:
        self.apply(assignment())
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE race_tasks SET data='{}'")
        before = self.database.read_bytes()
        self.assertEqual(self.status()["status"], "unavailable")
        with self.assertRaisesRegex(ValueError, "invalid recorded task data"):
            self.apply(update("running"))
        self.assertEqual(self.database.read_bytes(), before)

    def test_simultaneous_replay_records_one_assignment(self) -> None:
        barrier = Barrier(2)

        def record() -> str:
            barrier.wait(timeout=5)
            return self.apply(assignment())["events"][0]["status"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(record) for _ in range(2)]
            outcomes = [future.result(timeout=5) for future in futures]
        self.assertCountEqual(outcomes, ["recorded", "duplicate"])
        self.assertEqual(len(self.status()["tasks"]), 1)

    def test_cli_handles_bom_unicode_paths_and_invalid_input(self) -> None:
        event_file = self.root / "任务.json"
        event_file.write_text(json.dumps({"events": [assignment(claim="记录边界📦")]}), encoding="utf-8-sig")
        result = self.cli("apply", "--file", str(event_file))
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.cli("status", "--task-id", "layout-1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["tasks"][0]["claim"], "记录边界📦")
        before = self.database.read_bytes()
        event_file.write_text("{broken", encoding="utf-8")
        result = self.cli("apply", "--file", str(event_file))
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stderr)["status"], "error")
        self.assertEqual(self.database.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
