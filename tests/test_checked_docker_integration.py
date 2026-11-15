from __future__ import annotations

import os

import pytest

from backend.sandbox import DockerSandbox
from backend.tools.checked import do_checked_bash

IMAGE = os.environ.get("CTF_SANDBOX_TEST_IMAGE")
pytestmark = pytest.mark.skipif(not IMAGE, reason="set CTF_SANDBOX_TEST_IMAGE for Docker integration")


@pytest.mark.asyncio
async def test_real_sandbox_preflight_controls_main_command(tmp_path):
    distfiles = tmp_path / "distfiles"
    distfiles.mkdir()
    (distfiles / "input.txt").write_text("synthetic fixture", encoding="utf-8")
    sandbox = DockerSandbox(image=IMAGE, challenge_dir=str(tmp_path), memory_limit="512m")
    await sandbox.start()
    try:
        blocked = await do_checked_bash(
            sandbox, "printf 'boundary failed\\n'; exit 3", "touch /challenge/workspace/must-not-exist",
            timeout_seconds=10, preflight_timeout_seconds=10,
        )
        assert "[preflight exit 3]" in blocked and "command skipped" in blocked
        assert (await sandbox.exec("test ! -e /challenge/workspace/must-not-exist", timeout_s=10)).exit_code == 0

        passed = await do_checked_bash(
            sandbox, "printf 'boundary passed\\n'", "printf 'synthetic solve ran\\n'",
            timeout_seconds=10, preflight_timeout_seconds=10,
        )
        assert "[preflight exit 0]" in passed and "[command exit 0]" in passed
        assert "boundary passed" in passed and "synthetic solve ran" in passed
    finally:
        await sandbox.stop()
