from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from backend.agents.coordinator_core import do_coordinator_shell


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="PowerShell host behavior is Windows-specific")
async def test_windows_shell_preserves_unicode_and_native_exit_code(tmp_path):
    deps = SimpleNamespace(settings=SimpleNamespace(coordinator_full_access=True), tracer=None)
    message = "\u6d4b\u8bd5 $MFT"
    result = await do_coordinator_shell(deps, f"Write-Output '{message}'", cwd=str(tmp_path))
    assert "exit_code: 0" in result
    assert message in result

    failure = await do_coordinator_shell(deps, "cmd.exe /d /c 'exit 7'", cwd=str(tmp_path))
    assert "exit_code: 7" in failure


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="PowerShell host behavior is Windows-specific")
async def test_windows_shell_reports_powershell_errors(tmp_path):
    deps = SimpleNamespace(settings=SimpleNamespace(coordinator_full_access=True), tracer=None)
    result = await do_coordinator_shell(
        deps, "Get-Item -LiteralPath '__ctf_file_that_does_not_exist__'", cwd=str(tmp_path),
    )
    assert "exit_code: 1" in result
