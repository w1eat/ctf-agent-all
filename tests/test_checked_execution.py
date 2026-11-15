from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from backend.tools.checked import do_checked_bash
from backend.writeup_evidence import EvidenceRecorder, evidence_context, load_command_evidence


class FakeSandbox:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    async def exec(self, command, timeout_s):
        self.calls.append((command, timeout_s))
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


def result(exit_code=0, stdout="", stderr=""):
    return SimpleNamespace(exit_code=exit_code, stdout=stdout, stderr=stderr)


@pytest.mark.asyncio
async def test_success_runs_in_order_with_independent_timeouts_and_records_both_stages(tmp_path):
    sandbox = FakeSandbox(result(stdout="preflight-ok"), result(stdout="main-ok", stderr="main-warning"))
    recorder = EvidenceRecorder(tmp_path, "model", "run")
    args = {"preflight_command": "python selftest.py", "command": "python solve.py"}
    recorder.call("bash_checked", args, 1)
    with evidence_context(recorder, "bash_checked", 1):
        output = await do_checked_bash(sandbox, **args, timeout_seconds=22, preflight_timeout_seconds=7)
    recorder.result("bash_checked", output, 1)

    assert sandbox.calls == [("python selftest.py", 7), ("python solve.py", 22)]
    assert "[preflight exit 0]" in output and "preflight-ok" in output
    assert "[command exit 0]" in output and "main-ok" in output and "main-warning" in output
    rows = load_command_evidence(tmp_path, [recorder.relative_path], run_id="run")
    assert len(rows) == 1 and rows[0]["exit_code"] == 0
    assert "preflight-ok" in rows[0]["output"] and "main-ok" in rows[0]["output"]


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [1, 124, -1, None])
async def test_failed_or_unknown_preflight_never_runs_main(code):
    sandbox = FakeSandbox(result(code, stderr="bad preflight"))

    output = await do_checked_bash(sandbox, "selftest", "expensive")

    assert sandbox.calls == [("selftest", 15)]
    assert f"[preflight exit {code}]" in output
    assert "bad preflight" in output and "command skipped" in output


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["preflight", "command"])
async def test_execution_error_reports_stage_without_inventing_exit_code(where):
    sandbox = (FakeSandbox(TimeoutError("unavailable")) if where == "preflight" else
               FakeSandbox(result(stdout="passed"), TimeoutError("unavailable")))

    output = await do_checked_bash(sandbox, "selftest", "main")

    assert f"[{where} execution error] TimeoutError: unavailable" in output
    assert len(sandbox.calls) == (1 if where == "preflight" else 2)
    if where == "preflight":
        assert "command skipped" in output and "[preflight exit" not in output
    else:
        assert "[preflight exit 0]" in output and "[command exit" not in output


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("preflight", "command", "timeout", "preflight_timeout"),
    [
        ("", "run", 60, 15), ("  ", "run", 60, 15), (None, "run", 60, 15),
        ("check", "", 60, 15), ("check", "run\0x", 60, 15),
        ("check", "run", 0, 15), ("check", "run", -1, 15),
        ("check", "run", True, 15), ("check", "run", 1.5, 15),
        ("check", "run", 60, "15"), ("check", "run", 60, False),
    ],
)
async def test_invalid_arguments_execute_nothing(preflight, command, timeout, preflight_timeout):
    sandbox = FakeSandbox()

    output = await do_checked_bash(sandbox, preflight, command, timeout, preflight_timeout)

    assert sandbox.calls == []
    assert "[invalid arguments]" in output and "[command skipped]" in output


@pytest.mark.asyncio
async def test_main_failure_and_bounded_output_preserve_both_exit_codes():
    sandbox = FakeSandbox(result(stdout="a" * 50_000), result(7, stdout="b" * 50_000, stderr="err"))

    output = await do_checked_bash(sandbox, "test", "run")

    assert "[preflight exit 0]" in output and "[command exit 7]" in output
    assert "[truncated" in output and "err" in output and len(output) < 24_000


@pytest.mark.asyncio
async def test_large_preflight_does_not_hide_main_execution_in_evidence(tmp_path):
    sandbox = FakeSandbox(
        result(stdout="a" * 100_000, stderr="b" * 100_000),
        result(3, stdout="main-result", stderr="main-error"),
    )
    recorder = EvidenceRecorder(tmp_path, "model", "run")
    recorder.call("bash_checked", {"preflight_command": "test", "command": "run"}, 1)
    with evidence_context(recorder, "bash_checked", 1):
        output = await do_checked_bash(sandbox, "test", "run")
    recorder.result("bash_checked", output, 1)

    rows = load_command_evidence(tmp_path, [recorder.relative_path], run_id="run")
    assert len(rows) == 1 and rows[0]["exit_code"] == 3
    assert "[preflight exit 0]" in rows[0]["output"]
    assert "[command exit 3]" in rows[0]["output"]
    assert "main-result" in rows[0]["output"] and "main-error" in rows[0]["output"]


@pytest.mark.asyncio
async def test_exception_evidence_preserves_unknown_exit_code(tmp_path):
    sandbox = FakeSandbox(result(stdout="selftest passed"), TimeoutError("unavailable"))
    recorder = EvidenceRecorder(tmp_path, "model", "run")
    recorder.call("bash_checked", {"preflight_command": "test", "command": "run"}, 1)
    with evidence_context(recorder, "bash_checked", 1):
        output = await do_checked_bash(sandbox, "test", "run")
    recorder.result("bash_checked", output, 1)

    row = load_command_evidence(tmp_path, [recorder.relative_path], run_id="run")[0]
    assert row["exit_code"] is None
    assert "selftest passed" in row["output"] and "TimeoutError: unavailable" in row["output"]


@pytest.mark.asyncio
async def test_cancellation_propagates_and_does_not_start_main():
    sandbox = FakeSandbox(asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await do_checked_bash(sandbox, "test", "run")

    assert sandbox.calls == [("test", 15)]


@pytest.mark.asyncio
async def test_command_cancellation_keeps_preflight_and_unknown_outcome(tmp_path):
    sandbox = FakeSandbox(result(stdout="selftest passed"), asyncio.CancelledError())
    recorder = EvidenceRecorder(tmp_path, "model", "run")
    recorder.call("bash_checked", {"preflight_command": "test", "command": "run"}, 1)
    with evidence_context(recorder, "bash_checked", 1), pytest.raises(asyncio.CancelledError):
        await do_checked_bash(sandbox, "test", "run")
    recorder.result("bash_checked", "cancelled", 1)

    row = load_command_evidence(tmp_path, [recorder.relative_path], run_id="run")[0]
    assert row["exit_code"] is None
    assert "selftest passed" in row["output"] and "command cancelled" in row["output"]
