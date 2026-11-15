from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest

from backend.solver_mcp import AnalysisFile, ChallengeAnalysis, McpConnection, SolverMcpGateway


class Result:
    def __init__(self, data: dict, *, error: bool = False) -> None:
        self.structured_content = data
        self.content = []
        self.is_error = error


def gateway_with_files(tmp_path: Path) -> tuple[SolverMcpGateway, dict[str, AnalysisFile]]:
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"runtime_dir": str(tmp_path / "runtime")}), encoding="utf-8")
    gateway = SolverMcpGateway(config)
    tools = {
        name: {"name": name, "input_schema": {"type": "object", "properties": {
            "document": {"type": "string"}, "path": {"type": "string"},
        }, "required": ["path"]}}
        for name in ("open_binary", "close_binary", "analyze_function", "inspect_android_package")
    }
    gateway.connections["rea"] = McpConnection("rea", {}, tools=tools, state="ready", generation=1)
    files = {}
    for challenge, kind in (("first", "binary"), ("second", "binary"), ("android", "apk")):
        path = tmp_path / f"{challenge}.bin"
        path.write_bytes(challenge.encode())
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        item = AnalysisFile(f"{digest[:16]}:{challenge}", path.name, path, digest, kind)
        files[challenge] = item
        gateway._challenges[challenge] = ChallengeAnalysis(challenge, tmp_path, tmp_path, files={item.file_id: item})
    return gateway, files


def test_rea_rejects_shared_http_server(tmp_path: Path) -> None:
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"servers": {"rea": {"url": "http://localhost/mcp"}}}), encoding="utf-8")
    with pytest.raises(ValueError, match="private stdio"):
        SolverMcpGateway(config)


@pytest.mark.asyncio
async def test_rea_serializes_targets_and_rejects_foreign_files(tmp_path: Path) -> None:
    gateway, files = gateway_with_files(tmp_path)
    active = None
    calls = []

    async def raw(server: str, tool: str, args: dict):
        nonlocal active
        calls.append((tool, dict(args)))
        if tool == "open_binary":
            active = args["path"]
            return Result({"result": {"sha256": hashlib.sha256(Path(active).read_bytes()).hexdigest()}})
        if tool == "close_binary":
            active = None
            return Result({"result": None})
        await asyncio.sleep(0)
        return Result({"path": active, "args": args})

    gateway._call_raw = raw
    first, second = await asyncio.gather(*[
        gateway.call_analysis_tool(ch, "rea", "analyze_function",
                                   {"procedure": "main", "document": "foreign"}, files[ch].file_id)
        for ch in ("first", "second")
    ])
    assert first["result"]["path"] == str(files["first"].path)
    assert second["result"]["path"] == str(files["second"].path)
    assert "document" not in first["result"]["args"]
    assert [name for name, _ in calls] == ["open_binary", "analyze_function", "close_binary", "open_binary", "analyze_function"]
    rejected = await gateway.call_analysis_tool("first", "rea", "analyze_function", {}, files["second"].file_id)
    assert not rejected["ok"]
    await gateway.release_challenge("second")
    assert calls[-1][0] == "close_binary"
    assert gateway._rea_active is None


@pytest.mark.asyncio
async def test_rea_apk_path_is_bound_and_unsafe_tools_are_hidden(tmp_path: Path) -> None:
    gateway, files = gateway_with_files(tmp_path)
    seen = []

    async def raw(server: str, tool: str, args: dict):
        seen.append((tool, dict(args)))
        return Result({"args": args})

    gateway._call_raw = raw
    listed = await gateway.list_analysis_tools("android")
    assert [tool["name"] for tool in listed["tools"]] == ["inspect_android_package"]
    assert "path" not in listed["tools"][0]["input_schema"]["properties"]
    result = await gateway.call_analysis_tool("android", "rea", "inspect_android_package", {
        "path": "foreign.apk", "detail": "summary"
    }, files["android"].file_id)
    assert result["ok"] and seen[0][1] == {"path": str(files["android"].path), "detail": "summary"}
    assert not (await gateway.call_analysis_tool("android", "rea", "open_binary", {}, files["android"].file_id))["ok"]
    files["android"].path.write_bytes(b"changed")
    assert not (await gateway.call_analysis_tool("android", "rea", "inspect_android_package", {}, files["android"].file_id))["ok"]
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_rea_refuses_mismatched_opened_digest(tmp_path: Path) -> None:
    gateway, files = gateway_with_files(tmp_path)
    calls = []

    async def raw(server: str, tool: str, args: dict):
        calls.append(tool)
        return Result({"result": {"sha256": "wrong"}})

    gateway._call_raw = raw
    result = await gateway.call_analysis_tool("first", "rea", "analyze_function", {}, files["first"].file_id)
    assert not result["ok"] and "digest" in result["error"]
    assert calls == ["open_binary"]
    assert gateway._rea_active is None


@pytest.mark.asyncio
async def test_rea_cancellation_retires_uncertain_session(tmp_path: Path) -> None:
    gateway, files = gateway_with_files(tmp_path)
    entered = asyncio.Event()

    async def raw(server: str, tool: str, args: dict):
        if tool == "open_binary":
            return Result({"result": {"sha256": files["first"].sha256}})
        entered.set()
        await asyncio.Event().wait()
        return Result({})

    gateway._call_raw = raw
    task = asyncio.create_task(gateway.call_analysis_tool(
        "first", "rea", "analyze_function", {}, files["first"].file_id
    ))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert gateway._rea_active is None
    assert gateway.connections["rea"].state == "stopped"


@pytest.mark.asyncio
async def test_frida_binds_installed_apk_and_session_to_challenge(tmp_path: Path) -> None:
    gateway, files = gateway_with_files(tmp_path)
    connection = gateway.connections["rea"]
    for name in ("start_frida_session", "load_frida_script", "close_frida_session"):
        connection.tools[name] = {"name": name, "input_schema": {"type": "object", "properties": {}}}
    calls = []

    async def adb(device, *args):
        assert device == "emulator-5554"
        if args[:3] == ("shell", "pm", "path"):
            return "package:/data/app/~~abc/com.example.test-def/base.apk"
        if args[:2] == ("shell", "sha256sum"):
            return f"{files['android'].sha256}  /data/app/base.apk"
        if args[:2] == ("shell", "pidof"):
            return "1234"
        raise AssertionError(args)

    async def raw(server, tool, args):
        calls.append((tool, dict(args)))
        return Result({"session_id": "s1"} if tool == "start_frida_session" else {"ok": True})

    gateway._adb = adb
    gateway._call_raw = raw
    start = await gateway.call_analysis_tool("android", "rea", "start_frida_session", {
        "device_id": "emulator-5554", "program": "com.example.test", "mode": "attach", "pid": 9999,
    }, files["android"].file_id)
    assert start["ok"]
    assert calls[-1][1] == {"device_id": "emulator-5554", "mode": "attach", "pid": 1234}
    gateway._challenges["foreign"] = ChallengeAnalysis("foreign", tmp_path, tmp_path, files={files["android"].file_id: files["android"]})
    foreign = await gateway.call_analysis_tool("foreign", "rea", "load_frida_script", {
        "session_id": "s1", "source_kind": "inline", "source": "send(1)",
    }, files["android"].file_id)
    assert not foreign["ok"] and "foreign" in foreign["error"]
    file_script = await gateway.call_analysis_tool("android", "rea", "load_frida_script", {
        "session_id": "s1", "source_kind": "file", "path": "foreign.js",
    }, files["android"].file_id)
    assert not file_script["ok"]
    await gateway.release_challenge("android")
    assert calls[-1] == ("close_frida_session", {"session_id": "s1"})
    assert not gateway._frida_sessions


@pytest.mark.asyncio
async def test_frida_rejects_wrong_installed_apk_and_non_emulator(tmp_path: Path) -> None:
    gateway, files = gateway_with_files(tmp_path)
    gateway.connections["rea"].tools["start_frida_session"] = {"name": "start_frida_session"}

    async def adb(device, *args):
        if args[:3] == ("shell", "pm", "path"):
            return "package:/data/app/~~abc/com.example.test-def/base.apk"
        return "0" * 64 + "  /data/app/base.apk"

    gateway._adb = adb
    args = {"device_id": "emulator-5554", "program": "com.example.test", "mode": "spawn"}
    result = await gateway.call_analysis_tool("android", "rea", "start_frida_session", args, files["android"].file_id)
    assert not result["ok"] and "digest" in result["error"]
    args["device_id"] = "local"
    result = await gateway.call_analysis_tool("android", "rea", "start_frida_session", args, files["android"].file_id)
    assert not result["ok"] and "emulator" in result["error"]


@pytest.mark.asyncio
async def test_evidence_views_remain_bound_to_source_file(tmp_path: Path) -> None:
    gateway, files = gateway_with_files(tmp_path)
    gateway.connections["rea"].tools["inspect_analysis_view"] = {"name": "inspect_analysis_view"}

    async def raw(server, tool, args):
        if tool == "open_binary":
            return Result({"result": {"sha256": files["first"].sha256}})
        if tool == "analyze_function":
            return Result({"evidence_id": "ev-owned"})
        return Result({"evidence_id": "ev-view", "args": args})

    gateway._call_raw = raw
    assert (await gateway.call_analysis_tool("first", "rea", "analyze_function", {}, files["first"].file_id))["ok"]
    args = {"source": {"kind": "retained-evidence", "evidence_id": "ev-owned"}, "view": {"kind": "summary"}}
    assert (await gateway.call_analysis_tool("first", "rea", "inspect_analysis_view", args, files["first"].file_id))["ok"]
    assert not (await gateway.call_analysis_tool("second", "rea", "inspect_analysis_view", args, files["second"].file_id))["ok"]
    args["source"] = {"kind": "inline", "evidence": {}}
    assert not (await gateway.call_analysis_tool("first", "rea", "inspect_analysis_view", args, files["first"].file_id))["ok"]


@pytest.mark.asyncio
async def test_screenshot_can_be_transferred_in_owned_chunks(tmp_path: Path) -> None:
    import base64

    gateway, files = gateway_with_files(tmp_path)
    gateway.connections["rea"].tools["capture_adb_screen"] = {"name": "capture_adb_screen"}

    async def adb(device, *args):
        if args[:3] == ("shell", "pm", "path"):
            return "package:/data/app/~~abc/com.example.test-def/base.apk"
        return files["android"].sha256 + "  /data/app/base.apk"

    async def raw(server, tool, args):
        image = Path(args["output_directory"]) / "capture.png"
        image.write_bytes(b"png-bytes")
        return Result({"normalized_result": {"local_path": str(image), "width": 1, "height": 1}})

    gateway._adb, gateway._call_raw = adb, raw
    capture = await gateway.call_analysis_tool("android", "rea", "capture_adb_screen", {
        "serial": "emulator-5554", "package": "com.example.test"}, files["android"].file_id)
    assert capture["ok"]
    args = {"capture_id": capture["result"]["capture_id"]}
    chunk = await gateway.call_analysis_tool("android", "rea", "read_capture_chunk", args, files["android"].file_id)
    assert base64.b64decode(chunk["result"]["data_base64"]) == b"png-bytes"
    gateway._challenges["foreign"] = ChallengeAnalysis("foreign", tmp_path, tmp_path, files={files["android"].file_id: files["android"]})
    assert not (await gateway.call_analysis_tool("foreign", "rea", "read_capture_chunk", args, files["android"].file_id))["ok"]


@pytest.mark.asyncio
async def test_adb_install_uses_owned_apk_without_replace(tmp_path: Path) -> None:
    gateway, files = gateway_with_files(tmp_path)
    gateway.connections["rea"].tools["install_adb_package"] = {"name": "install_adb_package"}
    calls = []

    async def raw(server, tool, args):
        calls.append(args)
        return Result({"normalized_result": {"replace_requested": False}})

    gateway._call_raw = raw
    result = await gateway.call_analysis_tool("android", "rea", "install_adb_package", {
        "serial": "emulator-5554", "apk_path": "foreign.apk", "replace": True,
    }, files["android"].file_id)
    assert result["ok"]
    assert calls == [{"serial": "emulator-5554", "apk_path": str(files["android"].path), "replace": False}]


@pytest.mark.asyncio
async def test_full_rea_maps_paths_and_preserves_large_results(tmp_path: Path) -> None:
    gateway, files = gateway_with_files(tmp_path)
    workspace = tmp_path / "solver-workspace"
    workspace.mkdir()
    seen = []

    class Session:
        async def call_tool(self, name, args):
            seen.append((name, args))
            return Result({"evidence_id": "ev-large", "data": "x" * 60000})

    connection = McpConnection("rea_full", {}, session=Session(), state="ready", tools={"test_tool": {"name": "test_tool"}})

    async def connect(challenge, workdir, server):
        return connection

    gateway._full_rea_connect = connect
    result = await gateway.call_analysis_tool("android", "rea_full", "test_tool", {
        "input_path": "/challenge/workspace/test.apk",
    }, files["android"].file_id, workspace_dir=str(workspace))
    assert result["ok"]
    assert Path(seen[0][1]["input_path"]).resolve() == workspace / "test.apk"
    assert result["result"]["evidence_id"] == "ev-large"
    artifact = workspace / ".rea-results" / Path(result["result"]["result_artifact"]).name
    assert json.loads(artifact.read_text(encoding="utf-8"))["data"] == "x" * 60000
    rejected = await gateway.call_analysis_tool("android", "rea_full", "test_tool", {
        "input_path": "/challenge/workspace/../foreign",
    }, workspace_dir=str(workspace))
    assert not rejected["ok"]


def test_full_rea_maps_windows_and_linux_paths() -> None:
    roots = [("/challenge/workspace", "/mnt/e/ctf/work")]
    translated = SolverMcpGateway._full_rea_path_map({"path": "/challenge/workspace/app/file.js"}, roots, to_backend=True)
    assert translated["path"] == "/mnt/e/ctf/work/app/file.js"
    assert SolverMcpGateway._full_rea_path_map(translated, roots, to_backend=False)["path"] == "/challenge/workspace/app/file.js"


@pytest.mark.asyncio
async def test_full_rea_catalog_exposes_names_and_schema(tmp_path: Path) -> None:
    gateway, _ = gateway_with_files(tmp_path)
    gateway._full_rea_specs = {"rea_full": {}}
    connection = McpConnection("rea_full", {}, session=object(), state="ready", tools={
        "binary_session": {"name": "binary_session", "description": "Session status", "input_schema": {"type": "object"}},
        "start_gdb_session": {"name": "start_gdb_session", "description": "Start GDB", "input_schema": {"type": "object"}},
    })

    async def connect(challenge, workdir, server):
        return connection

    gateway._full_rea_connect = connect
    listing = await gateway.list_analysis_tools("android", workspace_dir=str(tmp_path))
    catalog = listing["full_rea_servers"]["rea_full"]
    assert catalog["tool_count"] == 2
    assert catalog["tool_names"] == ["binary_session", "start_gdb_session"]
    schema = await gateway.call_analysis_tool("android", "rea_full", "describe_tool", {"name": "start_gdb_session"}, workspace_dir=str(tmp_path))
    assert schema["ok"] and schema["result"]["input_schema"] == {"type": "object"}
