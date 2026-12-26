"""Probe stdio MCP servers from the Codex config before wiring them into a DSH bundle.

Usage: python -B dsh-plugins/probe-mcp.py [server ...]
Reads nothing from the network; each server is started, initialized, and asked
for its tool list, then stopped. JSON-RPC is spoken directly over stdio so the
probe does not depend on any MCP SDK version.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time

REA_ENV = {
    "GHIDRA_INSTALL_DIR": r"E:\华为杯\AGENT\Rea\tools\ghidra_12.1.4_PUBLIC",
    "REA_ADB_PATH": r"E:\华为杯\AGENT\Rea\tools\platform-tools\adb.exe",
    "REA_APKTOOL_COMMAND": r"E:\华为杯\AGENT\Rea\tools\apktool\apktool.cmd",
    "REA_TSHARK_COMMAND": r"E:\华为杯\AGENT\Rea\tools\wireshark\tshark.exe",
    "REA_CAPINFOS_COMMAND": r"E:\华为杯\AGENT\Rea\tools\wireshark\capinfos.exe",
    "REA_WABT_BIN_DIRECTORY": r"E:\华为杯\AGENT\Rea\tools\wabt-1.0.42\bin",
    "JAVA_HOME": r"E:\code\java\jdk-21.0.7",
    "REA_ANALYSIS_PROVIDER": "ida",
    "REA_IDA_MCP_CONFIG": r"E:\华为杯\AGENT\Rea\ida-mcp.json",
    "REA_JADX_MCP_JAR": r"E:\华为杯\AGENT\Rea\tools\jadx\jadx-headless-mcp-0.7.1-all.jar",
}

SPECS = {
    "rea": {
        "cmd": [r"E:\code\nodejs\node.exe", r"C:\Users\15528\AppData\Roaming\npm\node_modules\rea-agents\scripts\rea.mjs", "mcp"],
        "env": REA_ENV,
        "timeout": 90,
    },
    "rea-linux": {
        "cmd": [r"C:\Windows\System32\wsl.exe", "-d", "REA-Linux", "-u", "root", "--exec", "/opt/rea-linux-mcp"],
        "timeout": 150,
    },
    "ida": {
        "cmd": [r"E:\华为杯\AGENT\Rea\tools\ida-venv\Scripts\idalib-mcp.exe", "--stdio", "--max-workers", "2"],
        "env": {"IDADIR": r"E:\CTF\ctf\reverse\IDA Professional 9.3"},
        "timeout": 150,
    },
    "jadx": {
        "cmd": [r"E:\code\python311\Scripts\uv.exe", "--directory", r"E:\CTF\AI_MCP_CTF\jadx\jadx-mcp-server", "run", "jadx_mcp_server.py", "--jadx-port", "8650"],
        "timeout": 240,
    },
    "kali": {
        "cmd": [r"E:\code\python311\python.exe", r"E:\CTF\AI_MCP_CTF\MCP-Kali-Server\client.py", "--server", "http://192.168.218.128:5000"],
        "timeout": 90,
    },
}


def send(proc: subprocess.Popen, payload: dict) -> None:
    assert proc.stdin is not None
    proc.stdin.write(json.dumps(payload) + "\n")
    proc.stdin.flush()


def probe(name: str, spec: dict) -> dict:
    env = dict(os.environ)
    env.update(spec.get("env") or {})
    started = time.time()
    proc = subprocess.Popen(
        spec["cmd"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=spec.get("cwd"),
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    lines: queue.Queue[str] = queue.Queue()
    errs: list[str] = []

    def pump(stream, sink) -> None:
        try:
            for line in stream:
                sink(line.rstrip("\n"))
        except Exception:
            pass

    threading.Thread(target=lambda: pump(proc.stdout, lines.put), daemon=True).start()
    threading.Thread(target=lambda: pump(proc.stderr, errs.append), daemon=True).start()

    def wait_for(msg_id: int, deadline: float) -> dict | None:
        while time.time() < deadline:
            remaining = max(0.1, deadline - time.time())
            try:
                raw = lines.get(timeout=min(1.0, remaining))
            except queue.Empty:
                if proc.poll() is not None:
                    return None
                continue
            if not raw.strip():
                continue
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if msg.get("id") == msg_id:
                return msg
        return None

    result: dict = {"server": name, "ok": False, "tools": [], "serverInfo": None, "error": None, "seconds": None}
    try:
        send(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "dsh-probe", "version": "1.0.0"}}})
        init = wait_for(1, time.time() + spec["timeout"])
        if init is None:
            result["error"] = "no initialize response; exit=" + str(proc.poll())
            return result
        if "error" in init:
            result["error"] = "initialize error: " + json.dumps(init["error"])[:400]
            return result
        result["serverInfo"] = init.get("result", {}).get("serverInfo")
        result["protocol"] = init.get("result", {}).get("protocolVersion")
        send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        send(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tools = wait_for(2, time.time() + 60)
        if tools is None:
            result["error"] = "no tools/list response"
            return result
        if "error" in tools:
            result["error"] = "tools/list error: " + json.dumps(tools["error"])[:400]
            return result
        tool_list = tools.get("result", {}).get("tools", [])
        result["tools"] = [t.get("name") for t in tool_list]
        result["tool_count"] = len(tool_list)
        result["schema_bytes"] = len(json.dumps(tool_list, ensure_ascii=False).encode("utf-8"))
        model_bytes = 0
        biggest = ("", 0)
        for tool in tool_list:
            size = len(json.dumps(tool.get("inputSchema") or {}, ensure_ascii=False)) + len(tool.get("description") or "")
            model_bytes += size
            if size > biggest[1]:
                biggest = (tool.get("name", "?"), size)
        result["model_bytes"] = model_bytes
        result["biggest_tool"] = biggest
        result["ok"] = True
        return result
    finally:
        result["seconds"] = round(time.time() - started, 1)
        result["stderr_tail"] = errs[-6:]
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def main() -> int:
    names = sys.argv[1:] or list(SPECS)
    for name in names:
        try:
            info = probe(name, SPECS[name])
        except Exception as exc:  # noqa: BLE001 - diagnostic probe
            info = {"server": name, "ok": False, "error": f"{type(exc).__name__}: {exc}"}
        print(json.dumps(info, ensure_ascii=False))
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
