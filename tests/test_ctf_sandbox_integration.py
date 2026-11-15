from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.agents.coordinator_core import do_coordinator_shell
from backend.sandbox import DockerSandbox

IMAGE = os.environ.get("CTF_SANDBOX_TEST_IMAGE")
HELPER = Path(__file__).resolve().parents[1] / "tools" / "ctf_sandbox.py"
pytestmark = pytest.mark.skipif(not IMAGE, reason="set CTF_SANDBOX_TEST_IMAGE for Docker integration")


def _helper(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(HELPER), *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=150, check=False,
    )


def test_helper_mounts_paths_runs_tools_and_checks_container_ownership(tmp_path):
    run_id = "ctf-test-" + uuid.uuid4().hex
    name = run_id + "-solver"
    distfiles = tmp_path / "\u9898\u76ee, $MFT's files"
    workspace = tmp_path / "work space, $MFT"
    distfiles.mkdir()
    workspace.mkdir()
    filename = "input $MFT,\u6d4b\u8bd5.txt"
    (distfiles / filename).write_text("attachment", encoding="utf-8")
    started = _helper(
        "start", "--run-id", run_id, "--name", name, "--image", IMAGE,
        "--distfiles", str(distfiles), "--workspace", str(workspace), "--network", "none",
    )
    assert started.returncode == 0, started.stderr
    try:
        value = "\u6d4b\u8bd5, $MFT's value"
        result = _helper(
            "exec", "--run-id", run_id, "--name", name,
            "--command", 'cat -- "$1"; ! touch /challenge/distfiles/should-not-exist; '
                         'printf "%s" "$2" > /challenge/workspace/result.txt',
            "--arg", f"/challenge/distfiles/{filename}", "--arg", value,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout == "attachment"
        assert (workspace / "result.txt").read_text(encoding="utf-8") == value
        assert not (distfiles / "should-not-exist").exists()

        failed_pipeline = _helper(
            "exec", "--run-id", run_id, "--name", name,
            "--command", "ctf-command-that-does-not-exist | head -n 1",
        )
        assert failed_pipeline.returncode == 127

        wrong_owner = _helper("exec", "--run-id", "other-run", "--name", name, "--command", "true")
        assert wrong_owner.returncode != 0
        assert "does not belong" in wrong_owner.stderr

        script = workspace / "script $MFT.sh"
        script.write_text('printf "%s" "$1"\n', encoding="utf-8")
        scripted = _helper(
            "exec", "--run-id", run_id, "--name", name,
            "--script", str(script), "--arg", value,
        )
        assert scripted.returncode == 0, scripted.stderr
        assert scripted.stdout == value

        tool_test = _helper(
            "exec", "--run-id", run_id, "--name", name,
            "--command", "printf '%s\\n' '(module (func (export \"answer\") (result i32) i32.const 42))' "
                         "> /challenge/workspace/test.wat; "
                         "wat2wasm /challenge/workspace/test.wat -o /challenge/workspace/test.wasm && "
                         "wasm2wat /challenge/workspace/test.wasm | rg 'answer'",
        )
        assert tool_test.returncode == 0, tool_test.stderr
        assert 'export "answer"' in tool_test.stdout
    finally:
        stopped = _helper("stop", "--run-id", run_id, "--name", name)
        assert stopped.returncode == 0, stopped.stderr


@pytest.mark.asyncio
async def test_project_sandbox_mounts_and_pipefail(tmp_path):
    challenge = tmp_path / "\u9898\u76ee, $MFT's files"
    distfiles = challenge / "distfiles"
    distfiles.mkdir(parents=True)
    (distfiles / "input.txt").write_text("attachment", encoding="utf-8")
    sandbox = DockerSandbox(image=IMAGE, challenge_dir=str(challenge))
    await sandbox.start()
    try:
        result = await sandbox.exec(
            "cat /challenge/distfiles/input.txt; ! touch /challenge/distfiles/should-not-exist; "
            "printf workspace > /challenge/workspace/result.txt"
        )
        assert result.exit_code == 0, result.stderr
        assert result.stdout == "attachment"
        assert (Path(sandbox.workspace_dir) / "result.txt").read_text(encoding="utf-8") == "workspace"
        assert not (distfiles / "should-not-exist").exists()
        failed_pipeline = await sandbox.exec("ctf-command-that-does-not-exist | head -n 1")
        assert failed_pipeline.exit_code == 127
    finally:
        await sandbox.stop()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="PowerShell host behavior is Windows-specific")
async def test_powershell_host_passes_literal_paths_to_helper(tmp_path):
    run_id = "ctf-test-" + uuid.uuid4().hex
    name = run_id + "-solver"
    distfiles = tmp_path / "\u9898\u76ee, $MFT's files"
    workspace = tmp_path / "work space, $MFT"
    distfiles.mkdir()
    workspace.mkdir()
    (distfiles / "input.txt").write_text("attachment", encoding="utf-8")
    deps = SimpleNamespace(settings=SimpleNamespace(coordinator_full_access=True), tracer=None)

    def quote(value: object) -> str:
        return "'" + str(value).replace("'", "''") + "'"

    prefix = f"& {quote(sys.executable)} {quote(HELPER)}"
    command = (
        f"{prefix} start --run-id {quote(run_id)} --name {quote(name)} --image {quote(IMAGE)} "
        f"--distfiles {quote(distfiles)} --workspace {quote(workspace)} --network none"
    )
    started = await do_coordinator_shell(deps, command, cwd=str(tmp_path))
    assert "exit_code: 0" in started, started
    try:
        command = (
            f"{prefix} exec --run-id {quote(run_id)} --name {quote(name)} "
            f"--command {quote('cat -- "$1"')} --arg {quote('/challenge/distfiles/input.txt')}"
        )
        result = await do_coordinator_shell(deps, command, cwd=str(tmp_path))
        assert "exit_code: 0" in result, result
        assert "attachment" in result
    finally:
        stopped = _helper("stop", "--run-id", run_id, "--name", name)
        assert stopped.returncode == 0, stopped.stderr
