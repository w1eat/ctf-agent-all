from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from backend.android_runtime import AndroidRuntime, _WindowsJob
from backend.android_runtime_mcp import create_server
from backend.solver_mcp import AnalysisFile, ChallengeAnalysis, SolverMcpGateway


class FakeProcess:
    def __init__(self) -> None:
        self.pid = 1234
        self.returncode = None

    def terminate(self) -> None:
        self.returncode = -1

    def kill(self) -> None:
        self.returncode = -1

    async def wait(self) -> int:
        return self.returncode or 0


def runtime_config(tmp_path: Path) -> dict:
    for name in ("emulator", "adb", "server", "node"):
        (tmp_path / name).write_bytes(b"test")
    package = tmp_path / "package.json"
    package.write_text('{"version":"17.23.2"}', encoding="utf-8")
    (tmp_path / "test-avd.ini").write_text("", encoding="utf-8")
    (tmp_path / "test-avd.avd").mkdir()
    return {"emulator": str(tmp_path / "emulator"), "sdk_root": str(tmp_path),
            "avd_home": str(tmp_path), "avd_name": "test-avd", "adb": str(tmp_path / "adb"),
            "frida_server": str(tmp_path / "server"), "frida_client_package": str(package),
            "frida_client_module": str(tmp_path), "node": str(tmp_path / "node"), "port": 5564}


@pytest.mark.asyncio
async def test_runtime_start_checks_readiness_and_enforces_ownership(tmp_path, monkeypatch):
    runtime = AndroidRuntime(runtime_config(tmp_path))
    process = FakeProcess()
    calls = []

    async def launch(*args, **kwargs):
        calls.append((args, kwargs))
        return process

    async def command(*args, **kwargs):
        calls.append((args, kwargs))
        if "get-state" in args:
            return "device"
        if "sys.boot_completed" in args:
            return "1"
        if "id" in args and "-u" in args:
            return "0"
        if "ro.product.cpu.abi" in args:
            return "x86_64"
        if "--version" in args:
            return "17.23.2"
        if "pidof" in args:
            return "4321"
        return "ok"

    class FakeJob:
        def __init__(self, pid):
            assert pid == process.pid

        def close(self):
            process.terminate()

    monkeypatch.setattr("backend.android_runtime.asyncio.create_subprocess_exec", launch)
    monkeypatch.setattr("backend.android_runtime._WindowsJob", FakeJob)
    monkeypatch.setattr(runtime, "_port_free", lambda port: True)
    monkeypatch.setattr(runtime, "_command", command)
    result = await runtime.start("first")
    assert result["serial"] == "emulator-5564" and result["frida_connected"]
    assert "-read-only" in calls[0][0]
    assert any("ip6tables" in args and "-C" in args for args, _ in calls)
    assert (await runtime.start("first"))["already_running"]
    with pytest.raises(RuntimeError, match="another challenge"):
        await runtime.stop("second")
    assert process.returncode is None
    assert (await runtime.stop("first"))["stopped"]
    assert process.returncode is not None


@pytest.mark.asyncio
async def test_start_failure_cleans_up_owned_emulator(tmp_path, monkeypatch):
    runtime = AndroidRuntime(runtime_config(tmp_path))
    process = FakeProcess()

    async def launch(*args, **kwargs):
        return process

    async def command(*args, **kwargs):
        if "get-state" in args:
            return "device"
        if "sys.boot_completed" in args:
            return "1"
        if "id" in args:
            return "0"
        if "ip6tables" in args:
            raise RuntimeError("firewall unavailable")
        return "ok"

    class FakeJob:
        def __init__(self, pid):
            pass

        def close(self):
            process.terminate()

    monkeypatch.setattr("backend.android_runtime.asyncio.create_subprocess_exec", launch)
    monkeypatch.setattr("backend.android_runtime._WindowsJob", FakeJob)
    monkeypatch.setattr(runtime, "_port_free", lambda port: True)
    monkeypatch.setattr(runtime, "_command", command)
    with pytest.raises(RuntimeError, match="firewall unavailable"):
        await runtime.start("first")
    assert process.returncode is not None
    assert runtime._owner is None


@pytest.mark.asyncio
async def test_gateway_exposes_bound_runtime_and_closes_on_exit(tmp_path, monkeypatch):
    config = tmp_path / "gateway.json"
    config.write_text(json.dumps({"android_runtime": {"configured": True}}), encoding="utf-8")
    gateway = SolverMcpGateway(config)
    apk = tmp_path / "test.apk"
    apk.write_bytes(b"apk")
    digest = hashlib.sha256(apk.read_bytes()).hexdigest()
    item = AnalysisFile("id", apk.name, apk, digest, "apk")
    gateway._challenges["test"] = ChallengeAnalysis("test", tmp_path, tmp_path, files={"id": item})
    called = []

    async def start(owner):
        called.append(("start", owner))
        return {"serial": "emulator-5564"}

    async def close():
        called.append(("close",))

    monkeypatch.setattr(gateway._android_runtime, "start", start)
    monkeypatch.setattr(gateway._android_runtime, "close", close)
    listing = await gateway.list_analysis_tools("test")
    assert {t["name"] for t in listing["tools"]} >= {"start_android_runtime", "stop_android_runtime"}
    assert not (await gateway.call_analysis_tool("test", "android_runtime", "start_android_runtime", {}, "wrong"))["ok"]
    assert (await gateway.call_analysis_tool("test", "android_runtime", "start_android_runtime", {}, "id"))["ok"]
    apk.write_bytes(b"changed")
    assert not (await gateway.call_analysis_tool("test", "android_runtime", "start_android_runtime", {}, "id"))["ok"]
    await gateway.close()
    assert called == [("start", "test"), ("close",)]


@pytest.mark.asyncio
async def test_gateway_blocks_foreign_workspace_and_active_frida_stop(tmp_path):
    config = tmp_path / "gateway.json"
    config.write_text(json.dumps({"android_runtime": {"configured": True}}), encoding="utf-8")
    gateway = SolverMcpGateway(config)
    apk = tmp_path / "test.apk"
    apk.write_bytes(b"apk")
    item = AnalysisFile("id", apk.name, apk, hashlib.sha256(b"apk").hexdigest(), "apk")
    gateway._challenges["test"] = ChallengeAnalysis("test", tmp_path, tmp_path, files={"id": item})
    process = FakeProcess()
    gateway._android_runtime._owner = "test\0solver-a"
    gateway._android_runtime._process = process
    foreign = await gateway.call_analysis_tool("test", "android_runtime", "stop_android_runtime", {}, "id",
                                               workspace_dir="solver-b")
    assert not foreign["ok"] and process.returncode is None
    gateway._frida_sessions["s"] = ("test", "id", 1)
    busy = await gateway.call_analysis_tool("test", "android_runtime", "stop_android_runtime", {}, "id",
                                            workspace_dir="solver-a")
    assert not busy["ok"] and "active Frida" in busy["error"] and process.returncode is None
    gateway._frida_sessions.clear()
    stopped = await gateway.call_analysis_tool("test", "android_runtime", "stop_android_runtime", {}, "id",
                                               workspace_dir="solver-a")
    assert stopped["ok"] and process.returncode is not None


@pytest.mark.asyncio
async def test_plugin_server_registers_start_and_stop(tmp_path):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"android_runtime": {}}), encoding="utf-8")
    tools = await create_server(config).list_tools()
    assert {tool.name for tool in tools} == {"start_android_runtime", "stop_android_runtime"}


@pytest.mark.asyncio
async def test_plugin_mcp_stdio_discovers_and_calls_tools(tmp_path):
    from mcp.client.stdio import StdioServerParameters, stdio_client

    from mcp import ClientSession

    config = tmp_path / "config.json"
    config.write_text(json.dumps({"android_runtime": {}}), encoding="utf-8")
    params = StdioServerParameters(command=sys.executable,
                                   args=["-m", "backend.android_runtime_mcp", str(config)],
                                   cwd=str(Path(__file__).resolve().parent.parent))
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = await session.list_tools()
        assert {tool.name for tool in tools.tools} == {"start_android_runtime", "stop_android_runtime"}
        result = await session.call_tool("stop_android_runtime", {})
        assert not result.is_error


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Objects are Windows-specific")
def test_windows_job_closes_owned_process():
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                               creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        job = _WindowsJob(process.pid)
        job.close()
        process.wait(timeout=10)
        assert process.returncode is not None
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Objects are Windows-specific")
def test_windows_job_terminates_child_when_owner_abruptly_exits():
    import ctypes
    from ctypes import wintypes

    code = (
        "import os,subprocess,sys; from backend.android_runtime import _WindowsJob; "
        "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],"
        "creationflags=subprocess.CREATE_NO_WINDOW); "
        "job=_WindowsJob(p.pid); print(p.pid,flush=True); os._exit(0)"
    )
    owner = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                             creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        pid = int(owner.stdout.readline().strip())
        owner.wait(timeout=10)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x100001, False, pid)
        if handle:
            try:
                result = kernel.WaitForSingleObject(handle, 10000)
                if result != 0:
                    kernel.TerminateProcess(handle, 1)
                assert result == 0
            finally:
                kernel.CloseHandle(handle)
    finally:
        if owner.poll() is None:
            owner.terminate()
            owner.wait(timeout=10)
        if owner.stdout:
            owner.stdout.close()
