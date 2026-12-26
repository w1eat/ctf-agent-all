"""Record CTF race assignments and acknowledgments; never dispatch or stop agents."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

DATABASE = ".ctf-race-tasks.sqlite3"
ACTIVE = {"queued", "accepted", "running"}
TERMINAL = {"completed", "blocked", "cancelled"}
OUTCOMES = {
    "progress", "no_new_evidence", "candidate_rejected", "hypothesis_contradicted", "inconclusive",
}
TRANSITIONS = {
    "queued": {"accepted", "running", "completed", "blocked", "cancelled"},
    "accepted": {"running", "completed", "blocked", "cancelled"},
    "running": {"running", "completed", "blocked", "cancelled"},
}
ASSIGN_FIELDS = {
    "event_id", "type", "task_id", "owner", "route", "hypothesis_id", "claim", "experiment",
    "support_signal", "refute_signal", "budget_seconds",
}
UPDATE_FIELDS = {
    "event_id", "type", "task_id", "owner", "state", "result", "artifacts", "test_ids",
    "outcome", "review_after_seconds",
}
MAX_TASKS = 500
MAX_EVENTS = 10000
MAX_SUMMARY = 40
ACK_REVIEW_SECONDS = 30


def _location(run_dir: Path) -> tuple[Path, Path]:
    root = run_dir.expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError("run directory must be an existing directory")
    database = root / DATABASE
    if database.resolve().parent != root:
        raise ValueError("task database resolves outside its run directory")
    if database.exists() and not database.is_file():
        raise ValueError("task database is not a regular file")
    return root, database


def _text(value: object, name: str, limit: int = 2000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{name} must be non-empty text of at most {limit} characters")
    return value.strip()


def _seconds(value: object, name: str) -> int:
    if type(value) is not int or not 1 <= value <= 86400:
        raise ValueError(f"{name} must be an integer between 1 and 86400")
    return value


def _references(value: object, name: str) -> list[str]:
    if not isinstance(value, list) or len(value) > 16:
        raise ValueError(f"{name} must be a list of at most 16 references")
    return [_text(item, name, 1000) for item in value]


def _normalize(event: object) -> dict:
    if not isinstance(event, dict):
        raise ValueError("each event must be an object")
    kind = event.get("type")
    allowed = ASSIGN_FIELDS if kind == "assign" else UPDATE_FIELDS if kind == "update" else set()
    if not allowed or set(event) - allowed:
        raise ValueError("invalid event type or unknown event fields")
    normalized = {key: _text(event.get(key), key, 128) for key in ("event_id", "task_id", "owner")}
    normalized["type"] = kind
    if kind == "assign":
        for key in ("route", "hypothesis_id"):
            normalized[key] = _text(event.get(key), key, 128)
        for key in ("claim", "experiment", "support_signal", "refute_signal"):
            normalized[key] = _text(event.get(key), key)
        normalized["budget_seconds"] = _seconds(event.get("budget_seconds"), "budget_seconds")
    else:
        state = event.get("state")
        if not isinstance(state, str) or state not in (ACTIVE | TERMINAL) - {"queued"}:
            raise ValueError("invalid update state")
        normalized["state"] = state
        if "result" in event:
            normalized["result"] = _text(event["result"], "result")
        for key in ("artifacts", "test_ids"):
            if key in event:
                normalized[key] = _references(event[key], key)
        if "outcome" in event:
            outcome = event["outcome"]
            if not isinstance(outcome, str) or (outcome and outcome not in OUTCOMES):
                raise ValueError("invalid experiment outcome")
            normalized["outcome"] = outcome
        if state in TERMINAL:
            for key in ("artifacts", "test_ids"):
                normalized.setdefault(key, [])
            normalized.setdefault("outcome", "")
        if state in TERMINAL and not normalized.get("result"):
            raise ValueError("terminal updates need a result or reason")
        if state == "completed" and not (normalized.get("artifacts") or normalized.get("test_ids")):
            raise ValueError("completed tasks need an artifact or experiment test reference")
        if "review_after_seconds" in event:
            if state != "running" or not normalized.get("result"):
                raise ValueError("extending a review needs a running task and an observed reason")
            normalized["review_after_seconds"] = _seconds(event["review_after_seconds"], "review_after_seconds")
    return normalized


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _schema(connection: sqlite3.Connection) -> None:
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, 1):
        raise ValueError("unsupported task database version")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS race_tasks (task_id TEXT PRIMARY KEY, owner TEXT NOT NULL, "
        "route TEXT NOT NULL, state TEXT NOT NULL, data TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS race_task_events "
        "(event_id TEXT PRIMARY KEY, payload TEXT NOT NULL, recorded_at REAL NOT NULL)"
    )
    for field in ("owner", "route"):
        connection.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS active_{field} ON race_tasks ({field}) "
            "WHERE state IN ('queued', 'accepted', 'running')"
        )
    connection.execute("PRAGMA user_version=1")


def _apply(connection: sqlite3.Connection, event: dict, now: float) -> str:
    task_id = event["task_id"]
    row = connection.execute("SELECT data FROM race_tasks WHERE task_id=?", (task_id,)).fetchone()
    if event["type"] == "assign":
        if row is not None:
            raise ValueError("task ID already exists; use a new task ID for a follow-up")
        if connection.execute("SELECT COUNT(*) FROM race_tasks").fetchone()[0] >= MAX_TASKS:
            raise ValueError("task limit reached; preserve this run and start another")
        conflict = connection.execute(
            "SELECT task_id FROM race_tasks WHERE state IN ('queued', 'accepted', 'running') "
            "AND (owner=? OR route=?)", (event["owner"], event["route"]),
        ).fetchone()
        if conflict:
            raise ValueError(f"owner or experiment route already has active task {conflict[0]}")
        task = {key: value for key, value in event.items() if key not in {"type", "event_id"}}
        task.update(
            state="queued", assigned_at=now, acknowledged_at=None, started_at=None,
            updated_at=now, review_at=None, result="", artifacts=[], test_ids=[], outcome="",
        )
        connection.execute(
            "INSERT INTO race_tasks VALUES (?, ?, ?, ?, ?)",
            (task_id, task["owner"], task["route"], task["state"], _json(task)),
        )
        return task["state"]
    if row is None:
        raise ValueError("unknown task ID")
    task = json.loads(row[0])
    if event["owner"] != task["owner"]:
        raise ValueError("update owner does not match the task owner")
    state = event["state"]
    if state not in TRANSITIONS.get(task["state"], set()):
        raise ValueError(f"invalid task transition {task['state']} -> {state}")
    # A fast solver may finish before its first acknowledgment is recorded.
    if state in {"accepted", "running", "completed", "blocked"} and task["acknowledged_at"] is None:
        task["acknowledged_at"] = now
        task["review_at"] = now + task["budget_seconds"]
    if state == "running" and task["started_at"] is None:
        task["started_at"] = now
        task["review_at"] = now + task["budget_seconds"]
    if "review_after_seconds" in event:
        task["review_at"] = now + event["review_after_seconds"]
    task.update({key: event[key] for key in ("state", "result", "artifacts", "test_ids", "outcome") if key in event})
    task["updated_at"] = now
    connection.execute("UPDATE race_tasks SET state=?, data=? WHERE task_id=?", (state, _json(task), task_id))
    return state


def apply_events(run_dir: Path, events: list, *, now: float | None = None) -> dict:
    """Apply one atomic batch. An event replay is idempotent; changed replays fail."""
    if not isinstance(events, list) or not 1 <= len(events) <= 100:
        raise ValueError("provide between 1 and 100 events")
    normalized = [_normalize(event) for event in events]
    root, database = _location(run_dir)
    now = time.time() if now is None else now
    results = []
    with closing(sqlite3.connect(database, timeout=1)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        _schema(connection)
        for event in normalized:
            payload = _json(event)
            old = connection.execute(
                "SELECT payload FROM race_task_events WHERE event_id=?", (event["event_id"],),
            ).fetchone()
            if old:
                if old[0] != payload:
                    raise ValueError("event ID was already recorded with different content")
                results.append({"event_id": event["event_id"], "status": "duplicate"})
                continue
            if connection.execute("SELECT COUNT(*) FROM race_task_events").fetchone()[0] >= MAX_EVENTS:
                raise ValueError("task event limit reached")
            try:
                state = _apply(connection, event, now)
            except (TypeError, KeyError) as exc:
                raise ValueError("invalid recorded task data") from exc
            connection.execute("INSERT INTO race_task_events VALUES (?, ?, ?)", (event["event_id"], payload, now))
            results.append({"event_id": event["event_id"], "status": "recorded", "state": state})
    return {"run_dir": str(root), "status": "recorded", "events": results}


def summarize_tasks(run_dir: Path, *, now: float | None = None, task_id: str | None = None) -> dict:
    """Read recorded state, with soft review hints and no writes or agent actions."""
    root, database = _location(run_dir)
    base = {"status": "unreported", "tasks": [], "attention_count": 0, "omitted_tasks": 0}
    if not database.exists():
        return base
    now = time.time() if now is None else now
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as connection:
            if connection.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise ValueError("unsupported task database version")
            rows = connection.execute("SELECT data FROM race_tasks LIMIT ?", (MAX_TASKS + 1,)).fetchall()
        if len(rows) > MAX_TASKS:
            raise ValueError("task database exceeds the task limit")
        tasks = []
        for row in rows:
            task = json.loads(row[0])
            state = task["state"]
            if state not in ACTIVE | TERMINAL:
                raise ValueError("invalid recorded state")
            age = max(0, now - task["assigned_at"])
            review_at = task["review_at"]
            attention = ""
            if state == "queued" and age >= ACK_REVIEW_SECONDS:
                attention = "acknowledgment_missing"
            elif state in {"accepted", "running"} and review_at is not None and now >= review_at:
                attention = "review_due"
            task.update(age_seconds=round(age, 1), attention=attention)
            tasks.append(task)
        if task_id is not None:
            tasks = [task for task in tasks if task["task_id"] == task_id]
            if not tasks:
                raise ValueError("unknown task ID")
        tasks.sort(key=lambda task: (not bool(task["attention"]), task["state"] not in ACTIVE, -task["updated_at"]))
        attention_count = sum(bool(task["attention"]) for task in tasks)
        counts = {state: sum(task["state"] == state for task in tasks) for state in sorted(ACTIVE | TERMINAL)}
        for task in tasks:
            truncated = []
            for key in ("claim", "experiment", "support_signal", "refute_signal", "result"):
                if len(task[key]) > 400:
                    task[key] = task[key][:400]
                    truncated.append(key)
            task["truncated_fields"] = truncated
            for key in ("assigned_at", "acknowledged_at", "started_at", "updated_at", "review_at"):
                if task[key] is not None:
                    task[key] = datetime.fromtimestamp(task[key], UTC).isoformat()
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, OverflowError) as exc:
        return {**base, "status": "unavailable", "error": str(exc)}
    return {
        **base, "status": "available", "run_dir": str(root), "counts": counts,
        "tasks": tasks[:MAX_SUMMARY], "attention_count": attention_count,
        "omitted_tasks": max(0, len(tasks) - MAX_SUMMARY),
        "note": "Recorded acknowledgments and results are unverified. Review hints never cancel tasks or release resources.",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    subparsers = parser.add_subparsers(dest="command", required=True)
    apply_parser = subparsers.add_parser("apply", help="record a coordinator-observed event batch")
    apply_parser.add_argument("--file", type=Path, required=True, help="UTF-8 JSON object containing an events list")
    status_parser = subparsers.add_parser("status", help="read task states without modifying the run")
    status_parser.add_argument("--task-id")
    args = parser.parse_args(argv)
    try:
        if args.command == "apply":
            payload = json.loads(args.file.read_text(encoding="utf-8-sig"))
            if not isinstance(payload, dict) or set(payload) != {"events"}:
                raise ValueError("input must contain only an events list")
            result = apply_events(args.run_dir, payload["events"])
        else:
            result = summarize_tasks(args.run_dir, task_id=args.task_id)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}), file=sys.stderr)
        return 2
    # ASCII JSON also works through Windows pipes with legacy output encodings.
    print(json.dumps(result, sort_keys=True))
    return 2 if result["status"] == "unavailable" else 0


if __name__ == "__main__":
    raise SystemExit(main())
