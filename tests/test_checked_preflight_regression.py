from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace

import pytest

from backend.tools.checked import do_checked_bash

_MT_SELFTEST = r"""
import random
import sys

reference = random.Random(20261114)
state = list(reference.getstate()[1][:-1])
actual_words = []
expected_words = []
for round_number in range(3):
    original_first = state[0]
    for i in range(624):
        following = state[(i + 1) % 624]
        if sys.argv[1] == "faulty" and i == 623:
            following = original_first
        y = (state[i] & 0x80000000) | (following & 0x7fffffff)
        state[i] = state[(i + 397) % 624] ^ (y >> 1) ^ (0x9908b0df if y & 1 else 0)
    for i, value in enumerate(state):
        value ^= value >> 11
        value ^= (value << 7) & 0x9d2c5680
        value ^= (value << 15) & 0xefc60000
        value ^= value >> 18
        expected = reference.getrandbits(32)
        actual_words.append(value)
        expected_words.append(expected)
        if value != expected:
            print(f"reference mismatch at state word {i} in round {round_number}", file=sys.stderr)
            raise SystemExit(1)
assert actual_words[::17] == expected_words[::17]
print("1872 words and sampled outputs match the standard-library reference")
"""


class LocalSyntheticSandbox:
    def __init__(self, mode):
        self.mode = mode
        self.calls = []

    async def exec(self, command, timeout_s):
        self.calls.append(command)
        if command == "selftest":
            completed = subprocess.run(
                [sys.executable, "-c", _MT_SELFTEST, self.mode], capture_output=True,
                text=True, timeout=timeout_s, check=False,
            )
            return SimpleNamespace(stdout=completed.stdout, stderr=completed.stderr, exit_code=completed.returncode)
        assert command == "expensive-solve"
        return SimpleNamespace(stdout="synthetic computation ran", stderr="", exit_code=0)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["correct", "faulty"])
async def test_reference_boundary_check_gates_expensive_work(mode):
    sandbox = LocalSyntheticSandbox(mode)
    output = await do_checked_bash(sandbox, "selftest", "expensive-solve")
    if mode == "faulty":
        assert "reference mismatch at state word 623" in output
        assert "command skipped" in output
        assert sandbox.calls == ["selftest"]
    else:
        assert "1872 words and sampled outputs match the standard-library reference" in output
        assert "synthetic computation ran" in output
        assert sandbox.calls == ["selftest", "expensive-solve"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scale_correct", [True, False])
async def test_image_translation_scale_check_gates_expensive_stitch(scale_correct):
    class ImageSandbox:
        def __init__(self):
            self.calls = []

        async def exec(self, command, timeout_s):
            self.calls.append(command)
            if command == "check-known-landmarks":
                half_resolution_translation = (3, -2)
                scale = 2 if scale_correct else 1
                full_resolution_translation = tuple(scale * x for x in half_resolution_translation)
                matches_reference = full_resolution_translation == (6, -4)
                return SimpleNamespace(stdout="", stderr="" if matches_reference else "coordinate scale mismatch",
                                       exit_code=0 if matches_reference else 1)
            return SimpleNamespace(stdout="stitched", stderr="", exit_code=0)

    sandbox = ImageSandbox()
    output = await do_checked_bash(sandbox, "check-known-landmarks", "expensive-stitch")
    assert ("expensive-stitch" in sandbox.calls) is scale_correct
    assert ("coordinate scale mismatch" in output) is not scale_correct
