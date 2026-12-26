"""Report scoped experiments and surface counterexample reviews."""

from __future__ import annotations

import json
import logging

logger = logging.getLogger(__name__)


async def do_report_experiment(
    tracker, message_bus, source: str, role: str, *,
    hypothesis_id: str, claim: str, test_id: str, outcome: str,
    observation: str, scope: str, notify_coordinator=None,
) -> str:
    """Record a solver assertion; the return value never claims independent proof."""
    try:
        result = tracker.record(
            source=source, hypothesis_id=hypothesis_id, claim=claim, test_id=test_id,
            outcome=outcome, observation=observation, scope=scope,
        )
    except ValueError as exc:
        return json.dumps({"status": "invalid", "error": str(exc)}, ensure_ascii=False)

    strategy = getattr(message_bus, "strategy_agent_id", "") if message_bus is not None else ""
    if result["status"] == "recorded" and strategy and source != strategy:
        summary = (
            f"Unverified experiment from {source}: {result['claim']} | "
            f"Outcome: {result['outcome']} | Scope: {result['scope']} | Observation: {result['observation']}"
        )
        try:
            await message_bus.post_event(source, "experiment_report", summary, role=role, target=strategy)
        except Exception:
            logger.exception("Could not share experiment with strategy agent")
            result["sharing_error"] = True

    if result["review_requested"]:
        summary = (
            "Unverified experiment report requires counterexample review. "
            f"Hypothesis: {result['claim']} | Scope: {result['scope']} | "
            f"Observation: {result['observation']} | {result['review_message']}"
        )
        if message_bus is not None:
            try:
                await message_bus.post_event(source, "hypothesis_review", summary, role=role)
            except Exception:
                logger.exception("Could not share hypothesis review request")
                result["sharing_error"] = True
        if notify_coordinator is not None:
            try:
                await notify_coordinator(summary)
            except Exception:
                logger.exception("Could not notify coordinator of hypothesis review")
                result["notification_error"] = True
    return json.dumps(result, ensure_ascii=False)
