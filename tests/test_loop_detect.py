from types import SimpleNamespace

import pytest

from backend.agents.codex_solver import CodexSolver
from backend.agents.solver import TracingToolset
from backend.loop_detect import LoopDetector


def test_warns_after_unchanged_completed_results_without_blocking_polling():
    detector = LoopDetector()
    statuses = [detector.observe("bash", {"command": "check job"}, "still running") for _ in range(8)]
    assert statuses[:3] == [None, None, "warn"]
    assert statuses[3:] == [None] * 5
    assert "break" not in statuses


def test_repeated_command_with_changing_results_is_not_stagnation():
    detector = LoopDetector()
    for progress in range(20):
        assert detector.observe("bash", {"command": "check job"}, f"progress={progress}") is None


def test_changed_result_resets_count_even_with_other_calls_interleaved():
    detector = LoopDetector()
    assert detector.observe("bash", {"command": "poll"}, "pending") is None
    assert detector.observe("read_file", {"path": "x"}, "value") is None
    assert detector.observe("bash", {"command": "poll"}, "pending") is None
    assert detector.observe("bash", {"command": "poll"}, "done") is None
    assert detector.observe("bash", {"command": "poll"}, "done") is None
    assert detector.observe("bash", {"command": "poll"}, "done") == "warn"


def test_full_arguments_and_unusual_results_are_fingerprinted_safely():
    detector = LoopDetector()
    common = "x" * 600
    for index in range(10):
        assert detector.observe("bash", {"command": common + str(index)}, {1: "a", "x": "\ud800"}) is None
    assert detector.last_sig.startswith("bash:")
    detector.reset()
    assert detector.last_sig == ""


@pytest.mark.asyncio
async def test_pydantic_solver_does_not_block_a_later_changed_poll_result():
    calls = []

    async def call_tool(*_args):
        calls.append(1)
        return "ready" if len(calls) == 6 else "pending"

    tracer = SimpleNamespace(tool_call=lambda *_a, **_k: None, tool_result=lambda *_a, **_k: None,
                             event=lambda *_a, **_k: None)
    toolset = TracingToolset(wrapped=SimpleNamespace(call_tool=call_tool), tracer=tracer,
                             loop_detector=LoopDetector(), step_counter=[0])
    ctx = SimpleNamespace(deps=SimpleNamespace(confirmed_flag=None, message_bus=None))
    responses = [await toolset.call_tool("bash", {"command": "poll"}, ctx, None) for _ in range(6)]
    assert len(calls) == 6 and responses[-1] == "ready"
    assert "same result repeatedly" in responses[2]


@pytest.mark.asyncio
async def test_codex_solver_does_not_block_a_later_changed_poll_result():
    calls = []
    replies = []

    async def execute(_name, _args):
        calls.append(1)
        return "ready" if len(calls) == 6 else "pending"

    async def respond(_request_id, payload):
        replies.append(payload)

    solver = CodexSolver.__new__(CodexSolver)
    solver.settings = SimpleNamespace(solver_max_tool_steps_per_attempt=0)
    solver._step_count = 0
    solver._attempt_step_start = 0
    solver._exec_tool = execute
    solver._respond_to_request = respond
    solver.loop_detector = LoopDetector()
    solver.tracer = SimpleNamespace(tool_call=lambda *_a, **_k: None, tool_result=lambda *_a, **_k: None,
                                    event=lambda *_a, **_k: None)
    solver.message_bus = None
    for index in range(6):
        await solver._handle_tool_call(index, {"tool": "bash", "arguments": {"command": "poll"}})
    assert len(calls) == 6 and replies[-1]["contentItems"][0]["text"] == "ready"
    assert "same result repeatedly" in replies[2]["contentItems"][0]["text"]
