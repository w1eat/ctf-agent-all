"""Publish a candidate without claiming verification or submitting it."""

from __future__ import annotations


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
