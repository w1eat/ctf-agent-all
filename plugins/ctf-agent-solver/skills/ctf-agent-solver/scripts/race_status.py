"""Summarize recorded experiments from one CTF Solver run without changing them."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
from race_tasks import summarize_tasks

MAX_HYPOTHESES = 20
MAX_REVIEW_EVENTS = 50
MAX_DETAIL = 400
MAX_REPORTS = 5000
OUTCOMES = {"progress", "no_new_evidence", "candidate_rejected", "hypothesis_contradicted"}


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _clip(value: str) -> tuple[str, bool]:
    return value[:MAX_DETAIL], len(value) > MAX_DETAIL


def _workspace_status(workspace: Path) -> dict:
    result = {
        "workspace": str(workspace),
        "status": "unreported",
        "hypotheses": [],
        "review_events": [],
    }
    ledger = workspace / ".ctf-experiments.sqlite3"
    try:
        if not ledger.exists():
            return result
        resolved = ledger.resolve(strict=True)
        if not _inside(resolved, workspace):
            raise ValueError("experiment database resolves outside its workspace")
        if not resolved.is_file():
            raise ValueError("experiment database is not a regular file")

        uri = resolved.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as connection:
            rows = connection.execute(
                "SELECT id, source, hypothesis_id, test_id, outcome, observation, scope, claim "
                "FROM ctf_experiment_reports ORDER BY id LIMIT ?",
                (MAX_REPORTS + 1,),
            ).fetchall()
        mtime = datetime.fromtimestamp(resolved.stat().st_mtime, UTC).isoformat()
    except (OSError, ValueError, sqlite3.Error) as exc:
        result.update(status="unavailable", error=str(exc))
        return result

    if len(rows) > MAX_REPORTS:
        result.update(status="unavailable", error="experiment database exceeds the report limit")
        return result
    hypotheses = {}
    review_events = []
    for event_id, source, hypothesis_id, test_id, outcome, observation, scope, claim in rows:
        if (
            not isinstance(event_id, int)
            or not all(
                isinstance(value, str)
                for value in (source, hypothesis_id, test_id, outcome, observation, scope, claim)
            )
            or outcome not in OUTCOMES
        ):
            result.update(
                status="unavailable", error="experiment database contains an invalid report"
            )
            return result
        key = (source, hypothesis_id)
        current = hypotheses.setdefault(key, {"tests": 0, "consecutive_no_new_evidence": 0})
        current["tests"] += 1
        if outcome == "no_new_evidence":
            current["consecutive_no_new_evidence"] += 1
        else:
            current["consecutive_no_new_evidence"] = 0
        if outcome in {"candidate_rejected", "hypothesis_contradicted"}:
            reason = outcome
        elif current["consecutive_no_new_evidence"] == 3:
            reason = "three_no_new_evidence"
        else:
            reason = ""
        if reason:
            review_events.append(
                {
                    "event_id": event_id,
                    "source": source,
                    "hypothesis_id": hypothesis_id,
                    "test_id": test_id,
                    "reason": reason,
                }
            )
        clipped_claim, claim_truncated = _clip(claim)
        clipped_observation, observation_truncated = _clip(observation)
        clipped_scope, scope_truncated = _clip(scope)
        current.update(
            source=source,
            hypothesis_id=hypothesis_id,
            claim=clipped_claim,
            claim_truncated=claim_truncated,
            latest_event_id=event_id,
            latest_test_id=test_id,
            latest_outcome=outcome,
            observation=clipped_observation,
            observation_truncated=observation_truncated,
            scope=clipped_scope,
            scope_truncated=scope_truncated,
        )

    for current in hypotheses.values():
        current["review_requested"] = (
            current["latest_outcome"] in {"candidate_rejected", "hypothesis_contradicted"}
            or current["consecutive_no_new_evidence"] >= 3
        )
    ordered = sorted(
        hypotheses.values(),
        key=lambda item: (not item["review_requested"], -item["latest_event_id"]),
    )
    result.update(
        status="available",
        ledger_mtime_utc=mtime,
        hypotheses=ordered[:MAX_HYPOTHESES],
        omitted_hypotheses=max(0, len(ordered) - MAX_HYPOTHESES),
        current_review_count=sum(bool(item["review_requested"]) for item in ordered),
        review_events=review_events[-MAX_REVIEW_EVENTS:],
        omitted_review_events=max(0, len(review_events) - MAX_REVIEW_EVENTS),
    )
    return result


def summarize(run_dir: Path, workspaces: list[Path]) -> dict:
    root = run_dir.expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError("run directory must be a directory")
    seen = set()
    results = []
    for path in workspaces:
        workspace = path.expanduser().resolve()
        if workspace == root or not _inside(workspace, root):
            raise ValueError(f"workspace must be a directory inside the run: {path}")
        if workspace not in seen:
            seen.add(workspace)
            if workspace.is_dir():
                results.append(_workspace_status(workspace))
            else:
                results.append(
                    {
                        "workspace": str(workspace),
                        "status": "unavailable",
                        "error": "workspace is missing or not a directory",
                        "hypotheses": [],
                        "review_events": [],
                    }
                )
    try:
        tasks = summarize_tasks(root)
    except (OSError, ValueError) as exc:
        tasks = {"status": "unavailable", "error": str(exc), "tasks": [], "attention_count": 0}
    return {
        "run_dir": str(root),
        "task_board": tasks,
        "workspaces": results,
        "current_review_count": sum(
            workspace.get("current_review_count", 0) for workspace in results
        ),
        "recorded_review_event_count": sum(
            len(workspace["review_events"]) + workspace.get("omitted_review_events", 0)
            for workspace in results
        ),
        "note": "Reports are unverified; database modification time is not a progress timer.",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, action="append", required=True)
    args = parser.parse_args(argv)
    try:
        result = summarize(args.run_dir, args.workspace)
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}), file=sys.stderr)
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
