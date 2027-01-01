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


def _validate_inline_data_flow(raw_flow: object) -> tuple[list[dict[str, str]] | None, str]:
    parsed = raw_flow
    if isinstance(raw_flow, str):
        text = raw_flow.strip()
        if not text:
            return None, ""
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            return None, f"data_flow must be a valid JSON array: {exc}"
    if not isinstance(parsed, list) or not parsed:
        return None, "data_flow must be a non-empty array of observed steps."
    normalized_items: list[dict[str, str]] = []
    for index, item in enumerate(parsed):
        if not isinstance(item, dict):
            return None, f"data_flow item {index} must be an object."
        if item.get("status") != "observed":
            return None, f"data_flow item {index}.status must be 'observed'; final verification cannot use assumptions."
        clean_item: dict[str, str] = {"status": "observed"}
        for field_name in ("name", "source", "location"):
            val = item.get(field_name)
            if not isinstance(val, str) or not val.strip():
                return None, f"data_flow item {index}.{field_name} must be a non-empty string."
            clean_item[field_name] = val.strip()
        normalized_items.append(clean_item)
    return normalized_items, ""


async def do_verify_candidate(
    verify_fn,
    flag: object,
    *,
    role: object,
    data_flow_path: object = "",
    command: object,
    verifier_name: object = "end-to-end",
    kind: object = "local",
    timeout_seconds: object = 120,
    data_flow: object = None,
    sandbox: object = None,
) -> str:
    """Execute a runtime-owned candidate verifier and return its observed proof."""
    if not isinstance(flag, str) or not flag.strip():
        return "Empty or invalid candidate — nothing verified."
    if role not in {"intermediate", "structural", "delivery"}:
        return "role must be intermediate, structural, or delivery."
    resolved_path = data_flow_path.strip() if isinstance(data_flow_path, str) else ""
    if data_flow is not None and not (isinstance(data_flow, (list, str)) and not data_flow):
        inline_items, err = _validate_inline_data_flow(data_flow)
        if err:
            return f"Invalid inline data_flow: {err}"
        if inline_items:
            target_path = resolved_path or "/challenge/workspace/.auto_data_flow.json"
            serialized = json.dumps(inline_items, ensure_ascii=False, indent=2)
            writer = getattr(sandbox, "write_file", None) if sandbox is not None else None
            if callable(writer):
                try:
                    await writer(target_path, serialized)
                except Exception as exc:
                    return f"Could not stage inline data_flow to {target_path}: {type(exc).__name__}: {exc}"
            resolved_path = target_path
    if not resolved_path:
        return "data_flow or data_flow_path is required; final verification cannot use assumed inputs."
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
            resolved_path,
            command.strip(),
            verifier_name.strip(),
            kind,
            timeout,
        )
    except Exception as exc:
        return f"Candidate verification failed: {type(exc).__name__}: {exc}"
    return json.dumps(result, ensure_ascii=False)
