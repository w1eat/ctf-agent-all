"""Shared JSON-RPC 2.0 stdio transport helpers for Codex solver & coordinator."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

_rpc_counter = itertools.count(1)
MAX_JSONRPC_LINE_BYTES = 16 * 1024 * 1024


def next_rpc_id() -> int:
    return next(_rpc_counter)


class CodexRpcMixin:
    """Reusable non-blocking JSON-RPC stdio transport over `codex app-server`."""

    _proc: asyncio.subprocess.Process | None
    _thread_id: str | None
    _pending_responses: dict[int, asyncio.Future[dict[str, Any]]]
    _reader_task: asyncio.Task[Any] | None
    _bg_tasks: set[asyncio.Task[Any]]
    _write_lock: asyncio.Lock

    def _init_rpc_transport(self) -> None:
        self._proc = None
        self._thread_id = None
        self._pending_responses = {}
        self._reader_task = None
        self._bg_tasks = set()
        self._write_lock = asyncio.Lock()

    async def _write_json_line(self, payload: dict[str, Any]) -> None:
        assert self._proc and self._proc.stdin
        async with self._write_lock:
            if not self._proc or not self._proc.stdin:
                raise ConnectionError("Codex app-server stdin is closed")
            self._proc.stdin.write((json.dumps(payload) + "\n").encode())
            await self._proc.stdin.drain()

    def _spawn_bg_task(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _fail_pending(self, exc: Exception) -> None:
        for future in list(self._pending_responses.values()):
            if not future.done():
                future.set_exception(exc)
        self._pending_responses.clear()

    async def _shutdown_rpc_transport(self, reason: str = "Codex transport stopped") -> None:
        tasks = [task for task in list(self._bg_tasks) if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._bg_tasks.clear()
        if self._reader_task:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
            self._reader_task = None
        self._fail_pending(ConnectionError(reason))
        if self._proc:
            try:
                self._proc.terminate()
                await asyncio.wait_for(self._proc.wait(), timeout=5)
            except Exception:
                try:
                    self._proc.kill()
                    await asyncio.wait_for(self._proc.wait(), timeout=5)
                except Exception:
                    pass
            self._proc = None
        self._thread_id = None

    async def _rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        assert self._proc and self._proc.stdin
        msg_id = next_rpc_id()
        msg: dict[str, Any] = {"id": msg_id, "method": method}
        if params:
            msg["params"] = params

        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending_responses[msg_id] = future

        await self._write_json_line(msg)
        try:
            return await asyncio.wait_for(future, timeout=300)
        finally:
            self._pending_responses.pop(msg_id, None)

    async def _respond_to_request(self, request_id: int, result: Any) -> None:
        await self._write_json_line({"id": request_id, "result": result})

    async def _respond_error(self, request_id: int, code: int, message: str) -> None:
        await self._write_json_line({"id": request_id, "error": {"code": code, "message": message}})

    async def _send_notification(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"method": method}
        if params:
            msg["params"] = params
        await self._write_json_line(msg)
