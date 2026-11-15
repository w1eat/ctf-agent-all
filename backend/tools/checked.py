"""Execute a sandbox command only after an explicit preflight succeeds."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from backend.tools.core import _truncate
from backend.writeup_evidence import observe_execution

_DISPLAY_STREAM_LIMIT = 5_800
_EVIDENCE_STREAM_LIMIT = 12_000


def _argument_error(
    preflight_command: Any,
    command: Any,
    timeout_seconds: Any,
    preflight_timeout_seconds: Any,
) -> str:
    for name, value in (("preflight_command", preflight_command), ("command", command)):
        if not isinstance(value, str) or not value.strip() or "\0" in value:
            return f"{name} must be a non-empty command without NUL bytes"
    for name, value in (
        ("timeout_seconds", timeout_seconds),
        ("preflight_timeout_seconds", preflight_timeout_seconds),
    ):
        if type(value) is not int or value <= 0:
            return f"{name} must be a positive integer"
    return ""


def _render_stage(name: str, result: Any, *, stream_limit: int) -> str:
    parts = [f"[{name} exit {result.exit_code}]"]
    for label, value in (("stdout", result.stdout), ("stderr", result.stderr)):
        if value:
            parts.append(f"[{label}]\n{_truncate(str(value), stream_limit)}")
    return "\n".join(parts)


def _record(stages: list[str], exit_code: int | None) -> None:
    # The recorder stores one execution per tool call, so retain both stages there.
    observe_execution(SimpleNamespace(stdout="\n".join(stages), stderr="", exit_code=exit_code))


async def do_checked_bash(
    sandbox: Any,
    preflight_command: str,
    command: str,
    timeout_seconds: int = 60,
    preflight_timeout_seconds: int = 15,
) -> str:
    """Run a preflight and, only on exit 0, a command in a separate shell.

    Both executions use the same sandbox. Shell-local variables, working-directory
    changes and other process state are not carried from preflight to command.
    """
    error = _argument_error(preflight_command, command, timeout_seconds, preflight_timeout_seconds)
    if error:
        return f"[invalid arguments] {error}\n[command skipped]"

    try:
        preflight = await sandbox.exec(preflight_command, timeout_s=preflight_timeout_seconds)
    except asyncio.CancelledError:
        _record(["[preflight cancelled: outcome unknown]", "[command skipped]"], None)
        raise
    except Exception as exc:
        message = f"[preflight execution error] {type(exc).__name__}: {exc}"
        _record([_truncate(message, _EVIDENCE_STREAM_LIMIT), "[command skipped]"], None)
        return _truncate(message, _DISPLAY_STREAM_LIMIT) + "\n[command skipped]"

    recorded = [_render_stage("preflight", preflight, stream_limit=_EVIDENCE_STREAM_LIMIT)]
    displayed = [_render_stage("preflight", preflight, stream_limit=_DISPLAY_STREAM_LIMIT)]
    _record(recorded, preflight.exit_code)
    if preflight.exit_code != 0:
        recorded.append("[command skipped: preflight did not succeed]")
        displayed.append(recorded[-1])
        _record(recorded, preflight.exit_code)
        return "\n".join(displayed)

    try:
        result = await sandbox.exec(command, timeout_s=timeout_seconds)
    except asyncio.CancelledError:
        _record([*recorded, "[command cancelled: outcome unknown]"], None)
        raise
    except Exception as exc:
        message = f"[command execution error] {type(exc).__name__}: {exc}"
        recorded.append(_truncate(message, _EVIDENCE_STREAM_LIMIT))
        displayed.append(_truncate(message, _DISPLAY_STREAM_LIMIT))
        _record(recorded, None)
        return "\n".join(displayed)

    recorded.append(_render_stage("command", result, stream_limit=_EVIDENCE_STREAM_LIMIT))
    displayed.append(_render_stage("command", result, stream_limit=_DISPLAY_STREAM_LIMIT))
    _record(recorded, result.exit_code)
    return "\n".join(displayed)
