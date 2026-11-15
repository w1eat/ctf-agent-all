"""MCP entry point for on-demand Android runtime management."""

from __future__ import annotations

import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from backend.android_runtime import AndroidRuntime


def create_server(config_path: str | Path) -> MCPServer:
    config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    runtime = AndroidRuntime(config.get("android_runtime"))

    @asynccontextmanager
    async def lifespan(_server: MCPServer):
        try:
            yield None
        finally:
            await runtime.close()

    server = MCPServer("ctf-android-runtime", lifespan=lifespan)

    @server.tool()
    async def start_android_runtime() -> dict[str, Any]:
        """Start the configured isolated Android emulator and Frida server on demand."""
        try:
            return {"ok": True, "result": await runtime.start("plugin")}
        except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    @server.tool()
    async def stop_android_runtime() -> dict[str, Any]:
        """Stop the Android emulator started by this MCP server."""
        try:
            return {"ok": True, "result": await runtime.stop("plugin")}
        except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    return server


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python -m backend.android_runtime_mcp <solver-mcp.json>")
    create_server(sys.argv[1]).run(transport="stdio")
