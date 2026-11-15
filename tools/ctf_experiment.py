"""Persist scoped hypothesis tests for the Codex CTF solver workflow."""

from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from backend.hypothesis_tracking import HypothesisTracker

_FIELDS = ("source", "hypothesis_id", "test_id", "outcome", "observation", "scope", "claim")
_MAX_REPORTS = 5000


def record_experiment(workspace: Path, **report: str) -> dict[str, object]:
    """Record a self-reported test atomically in the solver's existing workspace."""
    workspace = workspace.expanduser().resolve(strict=True)
    if not workspace.is_dir():
        raise ValueError("workspace must be an existing directory")
    # Validate and normalize before creating a ledger.
    normalized = HypothesisTracker().record(**report)
    values = {key: str(normalized[key]) for key in _FIELDS}
    database = workspace / ".ctf-experiments.sqlite3"
    with closing(sqlite3.connect(database, timeout=3)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS ctf_experiment_reports ("
            "id INTEGER PRIMARY KEY, source TEXT NOT NULL, hypothesis_id TEXT NOT NULL, "
            "test_id TEXT NOT NULL, outcome TEXT NOT NULL, observation TEXT NOT NULL, "
            "scope TEXT NOT NULL, claim TEXT NOT NULL, UNIQUE(source, hypothesis_id, test_id))"
        )
        rows = connection.execute(
            "SELECT source, hypothesis_id, test_id, outcome, observation, scope, claim "
            "FROM ctf_experiment_reports ORDER BY id"
        ).fetchall()
        tracker = HypothesisTracker(max_hypotheses=_MAX_REPORTS, max_tests_per_hypothesis=_MAX_REPORTS)
        for row in rows:
            tracker.record(**dict(zip(_FIELDS, row, strict=True)))
        result = tracker.record(**values)
        if result["status"] == "recorded":
            if len(rows) >= _MAX_REPORTS:
                raise ValueError("experiment ledger is full; start a new run workspace")
            connection.execute(
                "INSERT INTO ctf_experiment_reports "
                "(source, hypothesis_id, test_id, outcome, observation, scope, claim) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                tuple(values[key] for key in _FIELDS),
            )
    result["ledger_path"] = str(database)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True, help="existing private solver workspace")
    parser.add_argument("--source", required=True)
    parser.add_argument("--hypothesis-id", required=True)
    parser.add_argument("--claim", required=True)
    parser.add_argument("--test-id", required=True)
    parser.add_argument(
        "--outcome", required=True,
        choices=("progress", "no_new_evidence", "candidate_rejected", "hypothesis_contradicted"),
    )
    parser.add_argument("--observation", required=True)
    parser.add_argument("--scope", required=True)
    args = parser.parse_args(argv)
    try:
        result = record_experiment(args.workspace, **{key: getattr(args, key) for key in _FIELDS})
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
