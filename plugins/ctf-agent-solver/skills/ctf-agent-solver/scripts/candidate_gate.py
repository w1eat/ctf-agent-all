#!/usr/bin/env python3
"""Track CTF candidates and gate final answers on an observed verifier result."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

STATE_NAME = "candidate-gate.json"
SCHEMA_VERSION = 1
ROLES = frozenset({"intermediate", "structural", "delivery"})
FLOW_STATUSES = frozenset({"observed", "assumed"})
PROOF_KINDS = frozenset({"local", "independent"})


def _text(value: object, name: str, limit: int = 4096) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    value = value.strip()
    if not value:
        raise ValueError(f"{name} must not be empty")
    if len(value) > limit:
        raise ValueError(f"{name} must be at most {limit} characters")
    return value


def _run_dir(path: Path) -> Path:
    path = path.expanduser().resolve(strict=True)
    if not path.is_dir():
        raise ValueError("--run-dir must be an existing directory")
    return path


def _state_path(run_dir: Path) -> Path:
    return run_dir / STATE_NAME


def _empty_state(run_dir: Path) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "run_dir": str(run_dir),
        "updated_at": time.time(),
        "candidates": {},
        "events": [],
    }


def _load(run_dir: Path, *, create: bool = False) -> dict[str, Any]:
    path = _state_path(run_dir)
    if not path.exists():
        if create:
            state = _empty_state(run_dir)
            _save(run_dir, state)
            return state
        raise ValueError(f"{STATE_NAME} does not exist; run init first")
    state = json.loads(path.read_text(encoding="utf-8"))
    if state.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"unsupported {STATE_NAME} schema")
    if not isinstance(state.get("candidates"), dict) or not isinstance(state.get("events"), list):
        raise ValueError(f"invalid {STATE_NAME} structure")
    return state


def _save(run_dir: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = time.time()
    path = _state_path(run_dir)
    payload = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    handle, temporary = tempfile.mkstemp(prefix=f".{STATE_NAME}.", dir=run_dir, text=True)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        Path(temporary).replace(path)
    finally:
        temporary_path = Path(temporary)
        if temporary_path.exists():
            temporary_path.unlink()


def _append_event(state: dict[str, Any], kind: str, **fields: object) -> None:
    state["events"].append(
        {
            "at": time.time(),
            "kind": _text(kind, "event kind", 64),
            **fields,
        }
    )
    if len(state["events"]) > 5000:
        del state["events"][:-5000]


def _candidate(state: dict[str, Any], value: str, *, create: bool = False) -> dict[str, Any]:
    record = state["candidates"].get(value)
    if record is None:
        if not create:
            raise ValueError("candidate is not registered")
        record = {
            "value": value,
            "role": "intermediate",
            "sources": [],
            "evidence": [],
            "data_flow": [],
            "proofs": [],
            "created_at": time.time(),
            "updated_at": time.time(),
        }
        state["candidates"][value] = record
    return record


def _load_data_flow(path: Path) -> list[dict[str, str]]:
    path = path.expanduser().resolve(strict=True)
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, list) or not value:
        raise ValueError("data-flow JSON must be a non-empty array")
    normalized = []
    seen = set()
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValueError(f"data-flow item {index} must be an object")
        value_name = _text(item.get("name"), f"data-flow[{index}].name", 256)
        if value_name in seen:
            raise ValueError(f"duplicate data-flow name: {value_name}")
        seen.add(value_name)
        status = _text(item.get("status"), f"data-flow[{index}].status", 32)
        if status not in FLOW_STATUSES:
            raise ValueError(
                f"data-flow[{index}].status must be one of: {', '.join(sorted(FLOW_STATUSES))}"
            )
        normalized.append(
            {
                "name": value_name,
                "source": _text(item.get("source"), f"data-flow[{index}].source", 1000),
                "location": _text(item.get("location"), f"data-flow[{index}].location", 1000),
                "transform": str(item.get("transform") or "")[:1000],
                "status": status,
            }
        )
    return normalized


def _assessment(record: dict[str, Any]) -> dict[str, Any]:
    proofs = [proof for proof in record.get("proofs", []) if proof.get("passed") is True]
    platform = next(
        (
            proof
            for proof in proofs
            if proof.get("kind") == "platform" and proof.get("accepted") is True
        ),
        None,
    )
    independent = []
    names = set()
    commands = set()
    for proof in proofs:
        if proof.get("kind") != "independent":
            continue
        name = proof.get("verifier")
        command = proof.get("command_digest")
        if name in names or command in commands:
            continue
        names.add(name)
        commands.add(command)
        independent.append(proof)
    flow_complete = bool(record.get("data_flow")) and all(
        item.get("status") == "observed" for item in record.get("data_flow", [])
    )
    if platform is not None:
        verification = "platform_confirmed"
    elif len(independent) >= 2:
        verification = "independent_verified"
    elif proofs:
        verification = "locally_verified"
    else:
        verification = "unverified"
    answerable = (
        record.get("role") == "delivery"
        and flow_complete
        and verification != "unverified"
    )
    if answerable:
        final_text = f"Flag（{verification}）：{record['value']}"
    else:
        final_text = (
            "未解。以下只是中间值，不得当作 Flag 提交："
            f"{record['value']}（role={record.get('role')}, verification={verification}）"
        )
    return {
        "candidate": record["value"],
        "role": record.get("role"),
        "verification": verification,
        "flow_complete": flow_complete,
        "answerable": answerable,
        "final_text": final_text,
        "proof_count": len(proofs),
        "independent_proof_count": len(independent),
    }


def command_init(args: argparse.Namespace) -> int:
    run_dir = _run_dir(args.run_dir)
    path = _state_path(run_dir)
    if path.exists() and not args.force:
        print(json.dumps({"status": "exists", "path": str(path)}))
        return 0
    state = _empty_state(run_dir)
    _append_event(state, "initialized")
    _save(run_dir, state)
    print(json.dumps({"status": "initialized", "path": str(path)}))
    return 0


def command_set_candidate(args: argparse.Namespace) -> int:
    run_dir = _run_dir(args.run_dir)
    candidate = _text(args.candidate, "candidate", 512)
    role = _text(args.role, "role", 32)
    if role not in ROLES:
        raise ValueError(f"role must be one of: {', '.join(sorted(ROLES))}")
    data_flow = _load_data_flow(args.data_flow) if args.data_flow else []
    state = _load(run_dir, create=True)
    record = _candidate(state, candidate, create=True)
    previous_role = record["role"]
    record["role"] = role
    record["updated_at"] = time.time()
    source = _text(args.source, "source", 256)
    if source not in record["sources"]:
        record["sources"].append(source)
    evidence = str(args.evidence or "").strip()[:2000]
    if evidence and evidence not in record["evidence"]:
        record["evidence"].append(evidence)
        del record["evidence"][:-20]
    if data_flow:
        record["data_flow"] = data_flow
    _append_event(
        state,
        "candidate_set",
        candidate=candidate,
        role=role,
        previous_role=previous_role,
        source=source,
    )
    _save(run_dir, state)
    print(json.dumps(_assessment(record), ensure_ascii=False))
    return 0


def command_verify(args: argparse.Namespace) -> int:
    run_dir = _run_dir(args.run_dir)
    candidate = _text(args.candidate, "candidate", 512)
    verifier = _text(args.verifier, "verifier", 256)
    kind = _text(args.kind, "kind", 32)
    if kind not in PROOF_KINDS:
        raise ValueError(f"kind must be one of: {', '.join(sorted(PROOF_KINDS))}")
    argv = list(args.command)
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        raise ValueError("a verifier command is required after --")
    data_flow = _load_data_flow(args.data_flow)
    if any(item["status"] == "assumed" for item in data_flow):
        raise ValueError("final verifier requires every data-flow item to be observed")

    state = _load(run_dir, create=True)
    record = _candidate(state, candidate, create=False)
    if record["role"] != "delivery":
        raise ValueError("only a candidate with role=delivery can carry a final verifier proof")
    record["data_flow"] = data_flow
    command_digest = hashlib.sha256(
        json.dumps(argv, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    started_at = time.time()
    try:
        completed = subprocess.run(
            argv,
            cwd=str(Path(args.cwd).expanduser().resolve()) if args.cwd else None,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=args.timeout,
            check=False,
        )
        output = completed.stdout or b""
        exit_code = completed.returncode
        timed_out = False
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or b""
        exit_code = None
        timed_out = True
    exact_match = candidate.encode("utf-8") in output
    passed = not timed_out and exit_code == 0 and exact_match
    output_digest = hashlib.sha256(output).hexdigest()
    proof = {
        "kind": kind,
        "verifier": verifier,
        "command": argv,
        "command_digest": command_digest,
        "started_at": started_at,
        "completed_at": time.time(),
        "exit_code": exit_code,
        "timed_out": timed_out,
        "exact_candidate_in_output": exact_match,
        "output_sha256": output_digest,
        "output_preview": output[-2000:].decode("utf-8", errors="replace"),
        "passed": passed,
        "accepted": None,
    }
    if kind == "independent" and any(
        existing.get("kind") == "independent"
        and existing.get("command_digest") == command_digest
        for existing in record["proofs"]
    ):
        proof["passed"] = False
        proof["duplicate_command"] = True
        passed = False
    record["proofs"].append(proof)
    del record["proofs"][:-40]
    record["updated_at"] = time.time()
    _append_event(
        state,
        "verification",
        candidate=candidate,
        verifier=verifier,
        verification_kind=kind,
        passed=passed,
        exit_code=exit_code,
        output_sha256=output_digest,
    )
    _save(run_dir, state)
    result = {
        "passed": passed,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "exact_candidate_in_output": exact_match,
        "output_sha256": output_digest,
        "assessment": _assessment(record),
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if passed else 3


def command_platform_confirm(args: argparse.Namespace) -> int:
    run_dir = _run_dir(args.run_dir)
    candidate = _text(args.candidate, "candidate", 512)
    state = _load(run_dir, create=True)
    record = _candidate(state, candidate, create=False)
    if record["role"] != "delivery":
        raise ValueError("only a candidate with role=delivery can be platform-confirmed")
    if not record["data_flow"]:
        raise ValueError("record an observed data-flow before platform confirmation")
    if any(item["status"] != "observed" for item in record["data_flow"]):
        raise ValueError("all data-flow items must be observed")
    proof = {
        "kind": "platform",
        "verifier": _text(args.source, "source", 256),
        "accepted": bool(args.accepted),
        "passed": bool(args.accepted),
        "evidence": _text(args.evidence, "evidence", 2000),
        "completed_at": time.time(),
    }
    record["proofs"].append(proof)
    del record["proofs"][:-40]
    record["updated_at"] = time.time()
    _append_event(
        state,
        "platform_confirmation",
        candidate=candidate,
        accepted=bool(args.accepted),
    )
    _save(run_dir, state)
    print(json.dumps(_assessment(record), ensure_ascii=False))
    return 0


def command_assess(args: argparse.Namespace) -> int:
    run_dir = _run_dir(args.run_dir)
    state = _load(run_dir)
    record = _candidate(state, _text(args.candidate, "candidate", 512), create=False)
    result = _assessment(record)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["answerable"] else 3


def command_status(args: argparse.Namespace) -> int:
    run_dir = _run_dir(args.run_dir)
    state = _load(run_dir)
    rows = [_assessment(record) for record in state["candidates"].values()]
    rows.sort(key=lambda item: (item["answerable"], item["candidate"]), reverse=True)
    print(json.dumps({"path": str(_state_path(run_dir)), "candidates": rows}, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    init_parser = subparsers.add_parser("init", help="initialize a run-level candidate gate")
    init_parser.add_argument("--run-dir", type=Path, required=True)
    init_parser.add_argument("--force", action="store_true")
    init_parser.set_defaults(handler=command_init)

    set_parser = subparsers.add_parser("set-candidate", help="register or update a candidate")
    set_parser.add_argument("--run-dir", type=Path, required=True)
    set_parser.add_argument("--candidate", required=True)
    set_parser.add_argument("--role", choices=sorted(ROLES), required=True)
    set_parser.add_argument("--source", required=True)
    set_parser.add_argument("--evidence", default="")
    set_parser.add_argument("--data-flow", type=Path)
    set_parser.set_defaults(handler=command_set_candidate)

    verify_parser = subparsers.add_parser(
        "verify", help="execute an end-to-end verifier and record its observed result"
    )
    verify_parser.add_argument("--run-dir", type=Path, required=True)
    verify_parser.add_argument("--candidate", required=True)
    verify_parser.add_argument("--verifier", required=True)
    verify_parser.add_argument("--kind", choices=sorted(PROOF_KINDS), required=True)
    verify_parser.add_argument("--data-flow", type=Path, required=True)
    verify_parser.add_argument("--cwd", type=Path)
    verify_parser.add_argument("--timeout", type=int, default=120)
    verify_parser.add_argument("command", nargs=argparse.REMAINDER)
    verify_parser.set_defaults(handler=command_verify)

    platform_parser = subparsers.add_parser(
        "platform-confirm", help="record an exact platform acceptance"
    )
    platform_parser.add_argument("--run-dir", type=Path, required=True)
    platform_parser.add_argument("--candidate", required=True)
    platform_parser.add_argument("--source", default="platform")
    platform_parser.add_argument("--accepted", action=argparse.BooleanOptionalAction, required=True)
    platform_parser.add_argument("--evidence", required=True)
    platform_parser.set_defaults(handler=command_platform_confirm)

    assess_parser = subparsers.add_parser("assess", help="check whether a candidate may be final")
    assess_parser.add_argument("--run-dir", type=Path, required=True)
    assess_parser.add_argument("--candidate", required=True)
    assess_parser.set_defaults(handler=command_assess)

    status_parser = subparsers.add_parser("status", help="show all candidate assessments")
    status_parser.add_argument("--run-dir", type=Path, required=True)
    status_parser.set_defaults(handler=command_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
