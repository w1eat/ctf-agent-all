"""Publish a candidate without claiming verification or submitting it."""

from __future__ import annotations

import json


async def do_report_candidate(report_fn, notify_fn, flag: object, evidence: object = "") -> str:
    if not isinstance(flag, str) or not flag.strip():
        return "Empty or invalid candidate — nothing reported."
    if not isinstance(evidence, str):
        return "Candidate evidence must be text."
    candidate = flag.strip()
    evidence = evidence[:1000]
    try:
        if report_fn is not None:
            return await report_fn(candidate, evidence)
        if notify_fn is not None:
            await notify_fn(f"Flag candidate (unverified): {candidate} | Evidence: {evidence}")
            return "Candidate reported to coordinator as unverified."
    except Exception as exc:
        return f"Candidate notification failed: {type(exc).__name__}; return the candidate in your result."
    return "No live candidate channel; return the candidate and evidence in your result."


async def do_verify_candidate(
    verify_fn,
    flag: object,
    *,
    role: object,
    data_flow_path: object,
    command: object,
    verifier_name: object = "end-to-end",
    kind: object = "local",
    timeout_seconds: object = 120,
) -> str:
    """Execute a runtime-owned candidate verifier and return its observed proof."""
    if not isinstance(flag, str) or not flag.strip():
        return "Empty or invalid candidate — nothing verified."
    if role not in {"intermediate", "structural", "delivery"}:
        return "role must be intermediate, structural, or delivery."
    if not isinstance(data_flow_path, str) or not data_flow_path.strip():
        return "data_flow_path is required; final verification cannot use assumed inputs."
    if not isinstance(command, str) or not command.strip() or "\x00" in command:
        return "A verifier command is required."
    if not isinstance(verifier_name, str) or not verifier_name.strip():
        return "verifier_name must be non-empty."
    if kind not in {"local", "independent"}:
        return "kind must be local or independent."
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, str)):
        return "timeout_seconds must be an integer."
    try:
        timeout = int(timeout_seconds)
    except (TypeError, ValueError):
        return "timeout_seconds must be an integer."
    if timeout <= 0 or timeout > 3600:
        return "timeout_seconds must be between 1 and 3600."
    if verify_fn is None:
        return "Candidate verification is unavailable in this solver."
    try:
        result = await verify_fn(
            flag.strip(),
            role,
            data_flow_path.strip(),
            command.strip(),
            verifier_name.strip(),
            kind,
            timeout,
        )
    except Exception as exc:
        return f"Candidate verification failed: {type(exc).__name__}: {exc}"
    return json.dumps(result, ensure_ascii=False)
