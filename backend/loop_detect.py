"""Warn about repeated completed calls with unchanged results."""

from __future__ import annotations

import hashlib
import json
from collections import deque
from dataclasses import dataclass, field


def _digest(value: object) -> str:
    try:
        raw = json.dumps(value, sort_keys=True, ensure_ascii=True, default=str)
    except (TypeError, ValueError, RecursionError):
        raw = repr(value)
    return hashlib.sha256(raw.encode("utf-8", errors="backslashreplace")).hexdigest()


@dataclass
class LoopDetector:
    """Track completed calls without blocking potentially useful polling."""

    window: int = 12
    warn_threshold: int = 3
    _recent: deque[tuple[str, str]] = field(init=False)

    def __post_init__(self) -> None:
        self._recent = deque(maxlen=self.window)

    def observe(self, tool_name: str, args: object, result: object) -> str | None:
        """Warn once when a completed call repeatedly yields the same result.

        Different results reset the count for that call signature. Other calls
        may occur between repetitions. A warning never blocks the next call.
        """
        sig = f"{tool_name}:{_digest(args)}"
        digest = _digest(result)
        count = 1
        for previous_sig, previous_digest in reversed(self._recent):
            if previous_sig != sig:
                continue
            if previous_digest != digest:
                break
            count += 1
        self._recent.append((sig, digest))
        return "warn" if count == self.warn_threshold else None

    @property
    def last_sig(self) -> str:
        return self._recent[-1][0] if self._recent else ""

    def reset(self) -> None:
        self._recent.clear()


LOOP_WARNING_MESSAGE = (
    "The same tool call has returned the same result repeatedly. If this is expected "
    "polling or a progressing task, continue as needed. Otherwise review the tested "
    "scope, competing hypotheses and a discriminating next test; repeated failures "
    "do not by themselves disprove an entire clue."
)
