"""Detached per-thread background chat execution with seamless SSE re-attach."""

from __future__ import annotations

import asyncio
import copy
from collections.abc import AsyncIterator, Callable
from typing import Any

from backend.web.chat_agent import ApprovalBroker
from backend.web.store import new_id


class BackgroundChatRun:
    """Detached asyncio task so browser refresh or tab switching never stops an Agent turn."""

    def __init__(self, *, thread_id: str, approval_broker: ApprovalBroker) -> None:
        self.run_id = new_id("crun")
        self.thread_id = thread_id
        self.cancel_event = asyncio.Event()
        self.steer_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.steer_notify_event = asyncio.Event()
        self.approval_broker = approval_broker
        self.events: list[tuple[int, str, dict[str, Any]]] = []
        self.subscribers: set[asyncio.Queue[tuple[int, str, dict[str, Any]] | None]] = set()
        self.seq = 0
        self.done = False
        self.task: asyncio.Task[None] | None = None
        self.snapshot: dict[str, Any] = {
            "run_id": self.run_id,
            "thread_id": thread_id,
            "running": True,
            "seq": 0,
            "status": "启动 CTCO 协调智能体...",
            "thinking": "",
            "stream_thinking": "",
            "content": "",
            "tools": [],
            "notes": [],
            "pending_approval": None,
            "usage": None,
        }

    def enqueue_steer(self, item: dict[str, Any]) -> None:
        self.steer_queue.put_nowait(item)
        self.steer_notify_event.set()

    def _apply_event(self, ev_name: str, ev_data: dict[str, Any]) -> None:
        snap = self.snapshot
        snap["seq"] = self.seq
        if ev_name == "status":
            snap["status"] = ev_data.get("message", "")
        elif ev_name == "team_role":
            snap["status"] = f"切换协同角色 → {ev_data.get('title', '')}..."
        elif ev_name == "user_steered":
            snap["status"] = f"⚡ 已接收追加指令：{str(ev_data.get('content', ''))[:40]}"
        elif ev_name == "thinking_delta":
            snap["stream_thinking"] += str(ev_data.get("delta") or "")
        elif ev_name == "thinking":
            t = str(ev_data.get("thinking") or "")
            snap["thinking"] = f"{snap['thinking']}\n\n---\n\n{t}" if snap["thinking"] else t
            snap["stream_thinking"] = ""
        elif ev_name == "content_delta":
            snap["content"] += str(ev_data.get("delta") or "")
        elif ev_name == "assistant_note":
            if not any(n.get("id") == ev_data.get("id") for n in snap["notes"]):
                snap["notes"].append(ev_data)
            snap["content"] = ""
        elif ev_name == "content_reset":
            snap["content"] = ""
        elif ev_name == "usage_update":
            snap["usage"] = ev_data
        elif ev_name == "approval_required":
            snap["status"] = f"⏳ 等待人工审批：{ev_data.get('label', '')}"
            snap["pending_approval"] = ev_data
        elif ev_name == "approval_resolved":
            snap["pending_approval"] = None
        elif ev_name == "tool_start":
            snap["tools"].append({**ev_data, "running": True})
        elif ev_name == "tool_end":
            replaced = False
            for i, it in enumerate(snap["tools"]):
                if it.get("call_id") == ev_data.get("call_id"):
                    snap["tools"][i] = {**ev_data, "running": False}
                    replaced = True
                    break
            if not replaced:
                snap["tools"].append({**ev_data, "running": False})
        elif ev_name in {"assistant_message", "done"}:
            snap["running"] = False
            snap["pending_approval"] = None

    def publish(self, ev_name: str, ev_data: dict[str, Any]) -> None:
        self.seq += 1
        self._apply_event(ev_name, ev_data)
        rec = (self.seq, ev_name, ev_data)
        self.events.append(rec)
        if len(self.events) > 8000:
            self.events = self.events[-4000:]
        for q in list(self.subscribers):
            q.put_nowait(rec)

    def finish(self) -> None:
        self.done = True
        self.snapshot["running"] = False
        self.snapshot["pending_approval"] = None
        for q in list(self.subscribers):
            q.put_nowait(None)

    def get_snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(self.snapshot)

    async def subscribe_stream(
        self,
        *,
        from_seq: int = 0,
        send_snapshot_first: bool = False,
        keepalive_sec: float = 15.0,
    ) -> AsyncIterator[tuple[int, str, dict[str, Any]] | None]:
        q: asyncio.Queue[tuple[int, str, dict[str, Any]] | None] = asyncio.Queue()

        if send_snapshot_first:
            snap = self.get_snapshot()
            last_seq = int(snap.get("seq") or 0)
            if not self.done:
                self.subscribers.add(q)
            try:
                yield (last_seq, "state_sync", snap)
                if self.done:
                    for seq, ev_name, ev_data in self.events:
                        if ev_name in {"assistant_message", "error", "done"}:
                            yield (seq, ev_name, ev_data)
                    return
                while True:
                    try:
                        item = await asyncio.wait_for(q.get(), timeout=keepalive_sec)
                    except TimeoutError:
                        yield None
                        continue
                    if item is None:
                        break
                    if item[0] > last_seq:
                        last_seq = item[0]
                        yield item
            finally:
                self.subscribers.discard(q)
            return

        backlog = [e for e in self.events if e[0] > from_seq]
        last_seq = from_seq
        if not self.done:
            self.subscribers.add(q)
        try:
            for item in backlog:
                last_seq = item[0]
                yield item
            # Drain any events enqueued while backlog was yielding (even if self.done flipped True!)
            while True:
                if self.done:
                    try:
                        item = q.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    if item is None:
                        break
                    if item[0] > last_seq:
                        last_seq = item[0]
                        yield item
                    continue
                try:
                    item = await asyncio.wait_for(q.get(), timeout=keepalive_sec)
                except TimeoutError:
                    yield None
                    continue
                if item is None:
                    break
                if item[0] > last_seq:
                    last_seq = item[0]
                    yield item
        finally:
            self.subscribers.discard(q)


class ChatRunManager:
    """Manages detached per-thread background Agent runs."""

    def __init__(self) -> None:
        self._runs: dict[str, BackgroundChatRun] = {}
        self._brokers: dict[str, ApprovalBroker] = {}

    def get_broker(self, thread_id: str) -> ApprovalBroker:
        return self._brokers.setdefault(thread_id, ApprovalBroker())

    def get_active_run(self, thread_id: str) -> BackgroundChatRun | None:
        run = self._runs.get(thread_id)
        if run and not run.done:
            return run
        return None

    def running_thread_ids(self) -> set[str]:
        return {tid for tid, r in self._runs.items() if not r.done}

    def start_run(
        self,
        *,
        thread_id: str,
        stream_factory: Callable[[BackgroundChatRun], AsyncIterator[dict[str, Any]]],
    ) -> BackgroundChatRun:
        # Cancel any previous active run on this thread and isolate its ApprovalBroker to prevent deadlocks
        prev = self._runs.get(thread_id)
        if prev and not prev.done:
            prev.cancel_event.set()
            prev.steer_notify_event.set()
            prev.approval_broker.pending.clear()
        broker = ApprovalBroker()
        if thread_id in self._brokers:
            # Preserve session-level "allow_tool" permissions without sharing an active lock
            broker.approved_tools = set(self._brokers[thread_id].approved_tools)
        self._brokers[thread_id] = broker
        run = BackgroundChatRun(thread_id=thread_id, approval_broker=broker)
        self._runs[thread_id] = run

        async def _runner() -> None:
            try:
                async for item in stream_factory(run):
                    run.publish(item["event"], item["data"])
            except asyncio.CancelledError:
                run.publish("error", {"message": "后台任务被中断"})
            except Exception as exc:
                run.publish("error", {"message": f"后台智能体运行异常: {exc}"})
            finally:
                run.finish()

        run.task = asyncio.create_task(_runner(), name=f"ctf_agent_chat_{thread_id}")
        return run

    def stop_run(self, thread_id: str) -> bool:
        run = self.get_active_run(thread_id)
        if not run:
            return False
        run.cancel_event.set()
        run.steer_notify_event.set()
        return True

    async def stop_and_discard_thread(self, thread_id: str, *, timeout: float = 2.0) -> bool:
        """Stop any running task for a thread, await clean exit briefly, and release memory maps."""
        run = self._runs.pop(thread_id, None)
        self._brokers.pop(thread_id, None)
        if not run or run.done:
            return False
        run.cancel_event.set()
        run.steer_notify_event.set()
        if run.task and not run.task.done():
            try:
                await asyncio.wait_for(asyncio.shield(run.task), timeout=timeout)
            except BaseException:
                run.task.cancel()
                try:
                    await asyncio.wait_for(run.task, timeout=0.5)
                except BaseException:
                    pass
        return True
