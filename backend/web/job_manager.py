"""Managed background ctf-solve & sandbox build subprocesses with live SSE logs, stdin login confirm, and operator messaging."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import json
import os
import re
import shutil
import socket
import sqlite3
import sys
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx

from backend.config import Settings
from backend.web.agent_registry import ensure_builtin_agents
from backend.web.env_config import build_subprocess_env, load_solver_env_config
from backend.web.runtime_settings import normalize_solver_model_spec
from backend.web.store import WebUIStore

_SOLVER_FLAG_RE = re.compile(
    r"\b[A-Za-z][A-Za-z0-9_-]{1,24}\{[^}\r\n]{4,160}\}",
)
_GENERIC_FLAG_NOISE_PREFIXES = frozenset({
    "json",
    "dict",
    "list",
    "http",
    "https",
    "error",
    "info",
    "warn",
    "warning",
    "debug",
    "trace",
    "step",
    "status",
    "result",
    "data",
    "body",
    "style",
    "color",
    "font",
    "class",
    "func",
    "def",
    "return",
    "import",
    "from",
    "print",
    "echo",
    "bash",
    "curl",
    "nmap",
    "true",
    "false",
    "null",
    "none",
})


def _allocate_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class LiveSolveJob:
    """In-memory handle for a running or recently finished ctf-solve / sandbox-build subprocess."""

    def __init__(
        self,
        meta: dict[str, Any],
        max_lines: int = 3000,
        on_flag: Callable[[LiveSolveJob, str], None] | None = None,
        on_alert: Callable[[LiveSolveJob, dict[str, Any]], None] | None = None,
    ) -> None:
        self.meta = meta
        self.run_id: str = str(meta["run_id"])
        self._on_flag = on_flag
        self._on_alert = on_alert
        self.process: asyncio.subprocess.Process | None = None
        self.task: asyncio.Task[None] | None = None
        self.lines: deque[dict[str, Any]] = deque(maxlen=max_lines)
        self.solver_events: deque[dict[str, Any]] = deque(maxlen=400)
        self.subscribers: set[asyncio.Queue[dict[str, Any] | None]] = set()
        self.seq = 0
        self.done = False
        self.deleted = False
        self.stop_requested = False
        self.waiting_for_login = False
        self.flags_detected: list[str] = []
        self.latest_flag_challenge: str = str(meta.get("challenge") or "")
        self.notified_flag_keys: set[str] = set()
        self.alerts_sent: list[dict[str, Any]] = []
        self.fatal_error: str = ""

    def _record_flag(self, flag_line: str, *, exact_flag: str = "") -> None:
        extracted: list[str] = []
        if exact_flag.strip():
            extracted.append(exact_flag.strip()[:160])
        else:
            cleaned = flag_line.strip()[:240]
            if not cleaned:
                return
            for m in _SOLVER_FLAG_RE.finditer(cleaned):
                cand = m.group(0).strip()
                prefix = cand.split("{", 1)[0].lower()
                if prefix in _GENERIC_FLAG_NOISE_PREFIXES:
                    continue
                extracted.append(cand)
        if not extracted:
            # Skip bare header lines (e.g. Rich-wrapped "FLAG LOCALLY VERIFIED:") so they never trigger empty duplicate pushes
            return
        newly_notified: list[str] = []
        for flag_val in extracted:
            key = flag_val.lower()
            if key in self.notified_flag_keys:
                continue
            self.notified_flag_keys.add(key)
            if flag_val not in self.flags_detected:
                self.flags_detected.append(flag_val)
            newly_notified.append(flag_val)
        if newly_notified and self._on_flag is not None:
            with contextlib.suppress(Exception):
                self._on_flag(self, newly_notified[0])

    def emit(self, event: str, payload: dict[str, Any]) -> None:
        self.seq += 1
        rec = {
            "seq": self.seq,
            "ts": time.time(),
            "event": event,
            "data": payload,
        }
        follow_up: tuple[str, dict[str, Any]] | None = None
        if event == "solver_event":
            self.solver_events.append(rec)
            ev_kind = str(payload.get("event") or "")
            raw_ev = payload.get("data")
            ev_data: dict[str, Any] = dict(raw_ev) if isinstance(raw_ev, dict) else {}
            ev_challenge = str(
                ev_data.get("challenge") or payload.get("challenge") or self.meta.get("challenge") or ""
            )
            if ev_challenge and "challenge" not in ev_data:
                ev_data["challenge"] = ev_challenge
            if payload.get("agent") and "agent" not in ev_data:
                ev_data["agent"] = str(payload["agent"])
            if payload.get("model") and "model" not in ev_data:
                ev_data["model"] = str(payload["model"])
            if ev_kind in {"flag_confirmed", "solver_finish"} and ev_data.get("flag"):
                if ev_challenge:
                    self.latest_flag_challenge = ev_challenge
                self._record_flag("", exact_flag=str(ev_data["flag"]))
            elif ev_kind == "solver_alert":
                self.alerts_sent.append(ev_data)
                if self._on_alert is not None:
                    with contextlib.suppress(Exception):
                        self._on_alert(self, ev_data)
        elif event == "log":
            self.lines.append(rec)
            line = str(payload.get("line") or "")
            if not self.fatal_error and (
                " Fatal:" in line
                or line.startswith("ImportError:")
                or line.startswith("ModuleNotFoundError:")
                or "ChallengeNotReadyError:" in line
            ):
                self.fatal_error = line.strip()[:240]
            if any(
                k in line
                for k in (
                    "FLAG FOUND",
                    "FLAG LOCALLY VERIFIED",
                    "FLAG INDEPENDENTLY VERIFIED",
                    "Flag found by ",
                )
            ):
                self._record_flag(line)
            if (
                "Complete platform login" in line
                or "press Enter here" in line
            ) and not self.waiting_for_login:
                self.waiting_for_login = True
                self.meta["waiting_for_login"] = True
                follow_up = (
                    "login_required",
                    {
                        "run_id": self.run_id,
                        "message": "Playwright 浏览器已打开，请在浏览器中完成登录，然后点击「我已完成登录，继续求解」。",
                    },
                )
        for q in list(self.subscribers):
            q.put_nowait(rec)
        if follow_up is not None:
            self.emit(follow_up[0], follow_up[1])

    def finish(self, status: str, exit_code: int | None) -> None:
        self.done = True
        self.waiting_for_login = False
        self.meta["waiting_for_login"] = False
        self.meta["status"] = status
        self.meta["exit_code"] = exit_code
        self.meta["ended_at"] = time.time()
        self.meta["summary"] = {
            **(self.meta.get("summary") or {}),
            "flags_detected": list(self.flags_detected),
            "log_lines": len(self.lines),
            "fatal_error": self.fatal_error,
        }
        self.emit(
            "job_finished",
            {
                "run_id": self.run_id,
                "status": status,
                "exit_code": exit_code,
                "fatal_error": self.fatal_error,
            },
        )
        for q in list(self.subscribers):
            q.put_nowait(None)

    async def subscribe(self, keepalive_sec: float = 15.0) -> AsyncIterator[dict[str, Any] | None]:
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        backlog = sorted(
            [*list(self.lines), *list(self.solver_events)],
            key=lambda x: int(x.get("seq") or 0),
        )
        last_seq = 0
        if not self.done:
            self.subscribers.add(q)
        try:
            yield {
                "seq": 0,
                "ts": time.time(),
                "event": "job_snapshot",
                "data": {
                    **self.meta,
                    "running": not self.done,
                    "waiting_for_login": self.waiting_for_login,
                    "flags_detected": list(self.flags_detected),
                },
            }
            for item in backlog:
                last_seq = item["seq"]
                yield item
            # Drain any events pushed while backlog was yielding before checking self.done
            while True:
                if self.done:
                    try:
                        item = q.get_nowait()
                    except asyncio.QueueEmpty:
                        yield {
                            "seq": self.seq,
                            "ts": time.time(),
                            "event": "job_finished",
                            "data": {
                                "run_id": self.run_id,
                                "status": self.meta.get("status", "completed"),
                                "exit_code": self.meta.get("exit_code"),
                            },
                        }
                        return
                    if item is None:
                        return
                    if item["seq"] > last_seq:
                        last_seq = item["seq"]
                        yield item
                    continue
                try:
                    item = await asyncio.wait_for(q.get(), timeout=keepalive_sec)
                except TimeoutError:
                    yield None
                    continue
                if item is None:
                    break
                if item["seq"] > last_seq:
                    last_seq = item["seq"]
                    yield item
        finally:
            self.subscribers.discard(q)


class SolveJobManager:
    """Launch, monitor, confirm login, message, and stop `ctf-solve` & sandbox-build jobs from the Web UI."""

    def __init__(self, store: WebUIStore, repo_root: Path | None = None) -> None:
        self.store = store
        self.repo_root = (repo_root or Path.cwd()).resolve()
        self._jobs: dict[str, LiveSolveJob] = {}
        self._job_event_cb: Callable[[str, dict[str, Any]], None] | None = None
        self._thread_waiters: dict[str, set[asyncio.Event]] = {}
        self._global_waiters: set[asyncio.Event] = set()
        self._reconcile_stale_jobs()

    def set_job_event_callback(self, cb: Callable[[str, dict[str, Any]], None] | None) -> None:
        """Register a listener invoked on `flag_detected` and `finished` job lifecycle events."""
        self._job_event_cb = cb

    def _wake_waiters(self, thread_id: str = "", affected_threads: list[str] | None = None) -> None:
        tids: set[str] = set()
        if thread_id:
            tids.add(thread_id)
        for t in affected_threads or []:
            if t:
                tids.add(str(t))
        for t in tids:
            for ev in list(self._thread_waiters.get(t, ())):
                ev.set()
        for ev in list(self._global_waiters):
            ev.set()

    def _notify_job_event(self, kind: str, payload: dict[str, Any]) -> None:
        self._wake_waiters(
            thread_id=str(payload.get("thread_id") or ""),
            affected_threads=list(payload.get("affected_threads") or []),
        )
        if self._job_event_cb is not None:
            with contextlib.suppress(Exception):
                self._job_event_cb(kind, payload)

    async def wait_for_jobs(
        self,
        *,
        thread_id: str = "",
        timeout_sec: float = 60.0,
        cancel_event: asyncio.Event | None = None,
        steer_event: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        """Event-driven reactive wait that wakes immediately when any solver flags, finishes, or receives steer/stop."""
        t0 = time.monotonic()
        wait_limit = max(3.0, min(float(timeout_sec or 60.0), 180.0))

        def _snapshot() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
            if thread_id:
                linked = set(self.store.list_thread_linked_run_ids(thread_id))
                for rid, lj in list(self._jobs.items()):
                    if str(lj.meta.get("thread_id") or "") == thread_id:
                        linked.add(rid)
                jobs_pool = list(self.list_jobs(limit=200, thread_id=thread_id))
                seen_rids = {j["run_id"] for j in jobs_pool}
                for rid in linked - seen_rids:
                    j = self.get_job(rid)
                    if j:
                        jobs_pool.append(j)
            else:
                jobs_pool = self.list_jobs(limit=50)
            running_list = [
                {
                    "run_id": j["run_id"],
                    "challenge": j.get("challenge"),
                    "status": j.get("status"),
                    "log_lines": j.get("log_lines", 0),
                    "flags_detected": j.get("flags_detected", []),
                }
                for j in jobs_pool
                if j.get("running")
            ]
            finished_list = [
                {
                    "run_id": j["run_id"],
                    "challenge": j.get("challenge"),
                    "status": j.get("status"),
                    "flags_detected": j.get("flags_detected", []),
                }
                for j in jobs_pool
                if not j.get("running")
            ][:10]
            flagged_list = [j for j in jobs_pool if j.get("flags_detected")]
            return running_list, finished_list, flagged_list

        running_now, finished_now, flagged_now = _snapshot()
        if not running_now:
            return {
                "woken_by": "no_running_jobs",
                "elapsed_sec": 0.0,
                "running_jobs": [],
                "finished_jobs": finished_now,
                "flagged_jobs": [
                    {"run_id": j["run_id"], "challenge": j.get("challenge"), "flags": j.get("flags_detected", [])}
                    for j in flagged_now
                ],
            }

        wake_ev = asyncio.Event()
        if thread_id:
            self._thread_waiters.setdefault(thread_id, set()).add(wake_ev)
        else:
            self._global_waiters.add(wake_ev)
        woken_by = "timeout"
        wait_tasks: dict[str, asyncio.Task[Any]] = {}
        try:
            wait_tasks = {"job_event": asyncio.create_task(wake_ev.wait())}
            if cancel_event is not None:
                wait_tasks["cancelled"] = asyncio.create_task(cancel_event.wait())
            if steer_event is not None:
                wait_tasks["steered"] = asyncio.create_task(steer_event.wait())
            done, pending = await asyncio.wait(
                set(wait_tasks.values()),
                timeout=wait_limit,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if done:
                for label, task in wait_tasks.items():
                    if task in done:
                        woken_by = label
                        break
        finally:
            for t in wait_tasks.values():
                if not t.done():
                    t.cancel()
                    with contextlib.suppress(BaseException):
                        await t
            if thread_id and thread_id in self._thread_waiters:
                self._thread_waiters[thread_id].discard(wake_ev)
                if not self._thread_waiters[thread_id]:
                    self._thread_waiters.pop(thread_id, None)
            self._global_waiters.discard(wake_ev)

        running_after, finished_after, flagged_after = _snapshot()
        return {
            "woken_by": woken_by,
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "running_jobs": running_after,
            "finished_jobs": finished_after,
            "flagged_jobs": [
                {"run_id": j["run_id"], "challenge": j.get("challenge"), "flags": j.get("flags_detected", [])}
                for j in flagged_after
            ],
        }

    def _reconcile_stale_jobs(self) -> None:
        """Mark any leftover status='running' jobs from previous server runs as interrupted and sync board."""
        now = time.time()
        for row in self.store.list_solve_jobs(limit=100):
            if row.get("status") == "running" and row.get("run_id") not in self._jobs:
                row["status"] = "interrupted"
                row["ended_at"] = row.get("ended_at") or now
                self.store.upsert_solve_job(row)
                self.store.sync_board_for_solver_run(
                    solver_run_id=str(row["run_id"]),
                    job_status="interrupted",
                )

    def _evict_old_finished_jobs(self, max_finished: int = 24) -> None:
        finished = [
            (rid, float(j.meta.get("ended_at") or j.meta.get("started_at") or 0.0))
            for rid, j in self._jobs.items()
            if j.done
        ]
        if len(finished) <= max_finished:
            return
        finished.sort(key=lambda kv: kv[1])
        for rid, _ in finished[: len(finished) - max_finished]:
            self._jobs.pop(rid, None)

    async def _cleanup_docker_containers_for_run(self, run_id: str) -> int:
        """Force-remove any Docker sandbox containers labeled with `io.ctf-agent.project.run=<run_id>`."""
        if not run_id or not shutil.which("docker"):
            return 0
        try:
            ps = await asyncio.create_subprocess_exec(
                "docker",
                "ps",
                "-aq",
                "--filter",
                f"label=io.ctf-agent.project.run={run_id}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out_b, _ = await asyncio.wait_for(ps.communicate(), timeout=5.0)
            cids = [ln.strip() for ln in out_b.decode("utf-8", errors="replace").splitlines() if ln.strip()]
            if not cids:
                return 0
            rm = await asyncio.create_subprocess_exec(
                "docker",
                "rm",
                "-f",
                *cids,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(rm.wait(), timeout=8.0)
            return len(cids)
        except Exception:
            return 0

    async def cleanup_orphan_sandboxes(self) -> None:
        """Best-effort cleanup of orphaned ctf-agent containers left behind by crashed/killed solvers."""
        try:
            from backend.sandbox import cleanup_orphan_containers

            await cleanup_orphan_containers()
        except Exception:
            pass

    def _build_command(
        self,
        *,
        run_id: str,
        mode: str,
        challenge: str,
        challenges_dir: str,
        platform: str,
        platform_url: str,
        ctfd_token: str,
        browser_profile: str,
        image: str,
        models: list[str],
        coordinator: str,
        initial_hypotheses: list[str] | None = None,
        coordinator_model: str,
        coordinator_full_access: bool | None,
        writeup_model: str,
        challenge_types: list[str],
        solver_mcp_config: str,
        max_challenges: int | None,
        max_preparations: int | None,
        allow_submit: bool,
        login: bool,
        resume_run: str,
        msg_port: int,
        verbose: bool,
    ) -> list[str]:
        cmd = [sys.executable, "-m", "backend.cli"]
        if image.strip():
            cmd.extend(["--image", image.strip()])
        if writeup_model.strip():
            cmd.extend(["--writeup-model", writeup_model.strip()])

        if mode == "single":
            ch_path = Path(challenge)
            norm_ch = str(challenge).replace("\\", "/").lstrip("./")
            norm_dir = str(challenges_dir or "challenges").replace("\\", "/").strip("./").rstrip("/")
            if not ch_path.is_absolute() and not (self.repo_root / ch_path).is_dir() and not norm_ch.startswith(
                f"{norm_dir}/"
            ):
                ch_path = Path(challenges_dir) / challenge
            cmd.extend(["--challenge", str(ch_path)])
            cmd.extend(["--run-id", run_id])
            if allow_submit or (platform and platform != "local"):
                cmd.extend(["--platform", platform or "local"])
                if platform_url.strip():
                    if platform == "ctfd":
                        cmd.extend(["--ctfd-url", platform_url.strip()])
                    else:
                        cmd.extend(["--platform-url", platform_url.strip()])
                if ctfd_token.strip():
                    cmd.extend(["--ctfd-token", ctfd_token.strip()])
                if browser_profile.strip():
                    cmd.extend(["--browser-profile", browser_profile.strip()])
                if login:
                    cmd.append("--login")
            cmd.append("--submit" if allow_submit else "--no-submit")
        else:
            cmd.extend(["--platform", platform or "local"])
            cmd.extend(["--challenges-dir", challenges_dir or "challenges"])
            if platform_url.strip():
                if platform == "ctfd":
                    cmd.extend(["--ctfd-url", platform_url.strip()])
                else:
                    cmd.extend(["--platform-url", platform_url.strip()])
            if ctfd_token.strip():
                cmd.extend(["--ctfd-token", ctfd_token.strip()])
            if browser_profile.strip():
                cmd.extend(["--browser-profile", browser_profile.strip()])
            cmd.extend(["--coordinator", coordinator or "claude"])
            if coordinator_model.strip():
                cmd.extend(["--coordinator-model", coordinator_model.strip()])
            if coordinator_full_access is True:
                cmd.append("--coordinator-full-access")
            elif coordinator_full_access is False:
                cmd.append("--no-coordinator-full-access")
            if max_challenges:
                cmd.extend(["--max-challenges", str(max_challenges)])
            if max_preparations:
                cmd.extend(["--max-preparations", str(max_preparations)])
            if msg_port > 0:
                cmd.extend(["--msg-port", str(msg_port)])
            if login:
                cmd.append("--login")
            cmd.append("--submit" if allow_submit else "--no-submit")
            cmd.extend(["--resume-run", resume_run or run_id])

        for m in models:
            if m.strip():
                cmd.extend(["--models", m.strip()])
        for hyp in initial_hypotheses or []:
            if str(hyp).strip():
                cmd.extend(["--hypothesis", str(hyp).strip()])
        for ct in challenge_types:
            if ct.strip():
                cmd.extend(["--challenge-type", ct.strip()])
        if solver_mcp_config and Path(solver_mcp_config).is_file():
            cmd.extend(["--solver-mcp-config", str(Path(solver_mcp_config).resolve())])
        if verbose:
            cmd.append("-v")
        return cmd

    def _spawn_process_job(
        self,
        *,
        run_id: str,
        meta: dict[str, Any],
        cmd: list[str],
        log_path: Path,
        env: dict[str, str],
    ) -> dict[str, Any]:
        # Redact any --ctfd-token argument before persisting display command
        safe_cmd: list[str] = []
        skip_next = False
        for tok in cmd:
            if skip_next:
                safe_cmd.append("••••")
                skip_next = False
                continue
            safe_cmd.append(tok)
            if tok == "--ctfd-token":
                skip_next = True
        meta["command"] = safe_cmd

        def _on_live_flag(live_job: LiveSolveJob, flag_line: str) -> None:
            affected = self.store.sync_board_for_solver_run(
                solver_run_id=live_job.run_id,
                job_status="running",
                flags_detected=live_job.flags_detected,
            )
            self._notify_job_event(
                "flag_detected",
                {
                    "run_id": live_job.run_id,
                    "thread_id": str(live_job.meta.get("thread_id") or ""),
                    "affected_threads": affected,
                    "challenge": str(live_job.latest_flag_challenge or live_job.meta.get("challenge") or ""),
                    "status": "running",
                    "flags_detected": list(live_job.flags_detected),
                    "latest_flag": flag_line,
                },
            )

        def _on_live_alert(live_job: LiveSolveJob, alert_data: dict[str, Any]) -> None:
            alert_challenge = str(
                alert_data.get("challenge") or live_job.meta.get("challenge") or ""
            )
            self._notify_job_event(
                "solver_alert",
                {
                    "run_id": live_job.run_id,
                    "thread_id": str(live_job.meta.get("thread_id") or ""),
                    "challenge": alert_challenge,
                    "status": "running",
                    "alert": alert_data,
                },
            )

        self._evict_old_finished_jobs()
        job = LiveSolveJob(meta, on_flag=_on_live_flag, on_alert=_on_live_alert)
        self._jobs[run_id] = job
        self.store.upsert_solve_job(meta)

        async def _runner() -> None:
            try:
                popen_kwargs: dict[str, Any] = {
                    "cwd": str(self.repo_root),
                    "stdin": asyncio.subprocess.PIPE,
                    "stdout": asyncio.subprocess.PIPE,
                    "stderr": asyncio.subprocess.STDOUT,
                    "env": env,
                }
                if os.name != "nt":
                    popen_kwargs["start_new_session"] = True
                proc = await asyncio.create_subprocess_exec(*cmd, **popen_kwargs)
                job.process = proc
                job.meta["pid"] = proc.pid
                if job.stop_requested or job.deleted:
                    await self._force_kill_tree(proc)
                elif not job.deleted:
                    self.store.upsert_solve_job(job.meta)
                job.emit("log", {"line": f"[UI] 已启动进程 PID={proc.pid}: {' '.join(safe_cmd)}"})

                ev_path = self.repo_root / ".runtime" / "solver_events" / f"{run_id}.jsonl"
                stop_tail = asyncio.Event()
                ev_byte_offset = 0
                ev_partial_buf = ""

                def _read_new_ev_chunk() -> list[dict[str, Any]]:
                    nonlocal ev_byte_offset, ev_partial_buf
                    if not ev_path.is_file():
                        return []
                    parsed_items: list[dict[str, Any]] = []
                    try:
                        with ev_path.open("rb") as ef:
                            ef.seek(ev_byte_offset)
                            raw_b = ef.read()
                            if not raw_b:
                                return []
                            ev_byte_offset += len(raw_b)
                        text_chunk = ev_partial_buf + raw_b.decode("utf-8", errors="replace")
                        lines_split = text_chunk.split("\n")
                        ev_partial_buf = lines_split.pop()
                        for ln in lines_split:
                            ln_s = ln.strip()
                            if not ln_s:
                                continue
                            try:
                                parsed = json.loads(ln_s)
                                if isinstance(parsed, dict):
                                    parsed_items.append(parsed)
                            except json.JSONDecodeError:
                                pass
                    except OSError:
                        pass
                    return parsed_items

                async def _tail_structured_events() -> None:
                    while not stop_tail.is_set():
                        items = await asyncio.to_thread(_read_new_ev_chunk)
                        for parsed in items:
                            job.emit("solver_event", parsed)
                        await asyncio.sleep(0.8)

                tail_task = asyncio.create_task(_tail_structured_events())
                utf8_dec = codecs.getincrementaldecoder("utf-8")("replace")
                try:
                    with log_path.open("w", encoding="utf-8", errors="replace") as lf:
                        lf.write(f"[UI] CMD: {' '.join(safe_cmd)}\n")
                        lf.flush()
                        assert proc.stdout is not None
                        buf = ""
                        while True:
                            chunk = await proc.stdout.read(2048)
                            if not chunk:
                                break
                            text = utf8_dec.decode(chunk, final=False)
                            buf += text
                            # Flush both complete lines AND prompt lines without trailing newline (like `--login` input())
                            while "\n" in buf:
                                line, buf = buf.split("\n", 1)
                                clean = line.rstrip("\r")
                                lf.write(clean + "\n")
                                lf.flush()
                                job.emit("log", {"line": clean})
                            if buf and ("Complete platform login" in buf or "press Enter here" in buf):
                                clean = buf.rstrip("\r")
                                lf.write(clean + "\n")
                                lf.flush()
                                job.emit("log", {"line": clean})
                                buf = ""
                        buf += utf8_dec.decode(b"", final=True)
                        if buf.strip():
                            clean = buf.rstrip("\r")
                            lf.write(clean + "\n")
                            lf.flush()
                            job.emit("log", {"line": clean})
                finally:
                    stop_tail.set()
                    tail_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await tail_task
                    # Final synchronous drain so trailing solver_finish / flag_confirmed events are never dropped
                    for parsed in await asyncio.to_thread(_read_new_ev_chunk):
                        job.emit("solver_event", parsed)

                code = await proc.wait()
                if job.stop_requested or job.meta.get("status") == "stopping":
                    final_status = "stopped"
                    # Always reap any Docker sandbox containers belonging to this stopped run
                    await self._cleanup_docker_containers_for_run(run_id)
                elif code != 0 or (job.fatal_error and not job.flags_detected):
                    final_status = "failed"
                    await self._cleanup_docker_containers_for_run(run_id)
                else:
                    final_status = "completed"
                job.finish(final_status, code)
                if job.deleted:
                    # Do NOT resurrect deleted job in SQLite or notify listeners
                    return
                self.store.upsert_solve_job(job.meta)
                affected = self.store.sync_board_for_solver_run(
                    solver_run_id=run_id,
                    job_status=final_status,
                    flags_detected=job.flags_detected,
                    error_hint=job.fatal_error,
                )
                self._notify_job_event(
                    "finished",
                    {
                        "run_id": run_id,
                        "thread_id": str(job.meta.get("thread_id") or ""),
                        "affected_threads": affected,
                        "challenge": str(job.meta.get("challenge") or ""),
                        "status": final_status,
                        "flags_detected": list(job.flags_detected),
                        "already_notified_flags": bool(job.notified_flag_keys),
                        "fatal_error": job.fatal_error,
                    },
                )
            except Exception as exc:
                job.fatal_error = str(exc)[:240]
                job.emit("log", {"line": f"[UI ERROR] 启动或监控进程失败: {exc}"})
                job.finish("failed", -1)
                await self._cleanup_docker_containers_for_run(run_id)
                if job.deleted:
                    return
                self.store.upsert_solve_job(job.meta)
                affected = self.store.sync_board_for_solver_run(
                    solver_run_id=run_id,
                    job_status="failed",
                    error_hint=str(exc)[:160],
                )
                self._notify_job_event(
                    "finished",
                    {
                        "run_id": run_id,
                        "thread_id": str(job.meta.get("thread_id") or ""),
                        "affected_threads": affected,
                        "challenge": str(job.meta.get("challenge") or ""),
                        "status": "failed",
                        "flags_detected": list(job.flags_detected),
                        "fatal_error": job.fatal_error,
                    },
                )

        job.task = asyncio.create_task(_runner(), name=f"ctf_job_{run_id}")
        return {**meta, "running": True, "waiting_for_login": False}

    async def start_job(
        self,
        *,
        mode: str = "single",
        thread_id: str = "",
        challenge: str = "",
        challenges_dir: str = "challenges",
        platform: str = "local",
        platform_url: str = "",
        ctfd_token: str = "",
        browser_profile: str = "",
        image: str = "",
        models: list[str] | None = None,
        initial_hypotheses: list[str] | None = None,
        coordinator: str = "claude",
        coordinator_model: str = "",
        coordinator_full_access: bool | None = None,
        writeup_model: str = "",
        challenge_types: list[str] | None = None,
        solver_mcp_config: str = "",
        max_challenges: int | None = None,
        max_preparations: int | None = None,
        allow_submit: bool = False,
        login: bool = False,
        resume_run: str = "",
        verbose: bool = False,
    ) -> dict[str, Any]:
        if mode == "single":
            if not challenge.strip():
                raise ValueError("单题求解模式必须指定 challenge 目录名或路径")
            ch_candidate = Path(challenge)
            if not ch_candidate.is_absolute():
                rel = (
                    Path(challenges_dir) / challenge
                    if not (self.repo_root / challenge).is_dir()
                    else Path(challenge)
                )
                ch_candidate = (self.repo_root / rel).resolve()
            if not ch_candidate.is_relative_to(self.repo_root):
                raise ValueError("题目路径必须位于当前工作区内")
            if not (ch_candidate / "metadata.yml").is_file():
                raise ValueError(f"未在 {ch_candidate} 找到 metadata.yml")
            challenge = str(ch_candidate.relative_to(self.repo_root)).replace("\\", "/")

        env_cfg = load_solver_env_config(self.store)
        try:
            base_settings = Settings()
        except Exception:
            base_settings = None
        # Normalize solver model specs so bare or openai/deepseek* specs never crash when BASE_URL is unset
        effective_settings = base_settings
        if effective_settings is not None:
            if env_cfg.base_url:
                effective_settings.base_url = env_cfg.base_url
            if env_cfg.deepseek_api_key:
                effective_settings.deepseek_api_key = env_cfg.deepseek_api_key
        normalized_models = [
            normalize_solver_model_spec(m, effective_settings)
            for m in (models or [])
            if m.strip()
        ]
        # Resolve custom coordinator agents to their underlying backend engine + model override
        resolved_coord = coordinator or "ctco"
        resolved_coord_model = coordinator_model or env_cfg.coordinator_model
        if resolved_coord not in {"ctco", "claude", "codex"}:
            ensure_builtin_agents(self.store)
            custom = self.store.get_agent(resolved_coord)
            if custom:
                resolved_coord = str(custom.get("engine") or "ctco")
                if not resolved_coord_model and custom.get("model_override"):
                    resolved_coord_model = str(custom["model_override"])
            else:
                resolved_coord = "ctco"

        run_id = resume_run.strip() if resume_run.strip() else uuid.uuid4().hex[:16]
        # Avoid clobbering an already active run with the same run_id on resume
        existing_live = self._jobs.get(run_id)
        if existing_live and not existing_live.done:
            await self.stop_job(run_id, wait_exit=True)
        msg_port = _allocate_loopback_port() if mode != "single" else 0
        cmd = self._build_command(
            run_id=run_id,
            mode=mode,
            challenge=challenge,
            challenges_dir=challenges_dir,
            platform=platform,
            platform_url=platform_url,
            ctfd_token=ctfd_token,
            browser_profile=browser_profile,
            image=image or env_cfg.sandbox_image,
            models=normalized_models,
            coordinator=resolved_coord,
            initial_hypotheses=[str(h).strip() for h in (initial_hypotheses or []) if str(h).strip()],
            coordinator_model=resolved_coord_model,
            coordinator_full_access=coordinator_full_access,
            writeup_model=writeup_model or env_cfg.writeup_model_spec,
            challenge_types=challenge_types or [],
            solver_mcp_config=solver_mcp_config,
            max_challenges=max_challenges,
            max_preparations=max_preparations,
            allow_submit=allow_submit,
            login=login,
            resume_run=resume_run,
            msg_port=msg_port,
            verbose=verbose,
        )
        log_dir = self.repo_root / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"ui-job-{run_id}.log"

        meta: dict[str, Any] = {
            "run_id": run_id,
            "thread_id": thread_id,
            "mode": mode,
            "challenge": challenge,
            "platform": (platform or "local") if (mode != "single" or allow_submit or platform != "local") else "local",
            "models": list(normalized_models),
            "command": [],
            "msg_port": msg_port,
            "status": "running",
            "waiting_for_login": False,
            "pid": None,
            "exit_code": None,
            "log_path": str(log_path.relative_to(self.repo_root)).replace("\\", "/"),
            "summary": {
                "allow_submit": allow_submit,
                "login": login,
                "coordinator": coordinator if mode != "single" else "",
                "initial_hypotheses": [str(h).strip() for h in (initial_hypotheses or []) if str(h).strip()],
            },
            "started_at": time.time(),
            "ended_at": None,
        }
        env = build_subprocess_env(self.store)
        return self._spawn_process_job(
            run_id=run_id, meta=meta, cmd=cmd, log_path=log_path, env=env
        )

    async def start_sandbox_build(
        self,
        *,
        image: str = "",
        skip_build: bool = False,
        min_free_gib: int = 30,
    ) -> dict[str, Any]:
        """Run tools/build_sandbox.py as a live-streamed UI job."""
        env_cfg = load_solver_env_config(self.store)
        img = (image or env_cfg.sandbox_image or "ctf-sandbox").strip()
        run_id = f"sandbox_{uuid.uuid4().hex[:8]}"
        cmd = [
            sys.executable,
            "tools/build_sandbox.py",
            "--image",
            img,
            "--min-free-gib",
            str(max(1, int(min_free_gib))),
        ]
        if skip_build:
            cmd.append("--skip-build")
        log_dir = self.repo_root / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"ui-job-{run_id}.log"
        meta: dict[str, Any] = {
            "run_id": run_id,
            "mode": "sandbox_verify" if skip_build else "sandbox_build",
            "challenge": img,
            "platform": "docker",
            "models": [],
            "command": [],
            "msg_port": 0,
            "status": "running",
            "waiting_for_login": False,
            "pid": None,
            "exit_code": None,
            "log_path": str(log_path.relative_to(self.repo_root)).replace("\\", "/"),
            "summary": {"image": img, "skip_build": skip_build},
            "started_at": time.time(),
            "ended_at": None,
        }
        env = build_subprocess_env(self.store)
        return self._spawn_process_job(
            run_id=run_id, meta=meta, cmd=cmd, log_path=log_path, env=env
        )

    async def confirm_login(self, run_id: str) -> dict[str, Any]:
        """Send Enter to a `--login` subprocess waiting for manual Playwright browser login."""
        live = self._jobs.get(run_id)
        if not live or live.done or live.process is None or live.process.stdin is None:
            return {"ok": False, "message": "该任务当前未在运行或不支持交互式登录确认"}
        try:
            live.process.stdin.write(b"\n")
            await live.process.stdin.drain()
            live.waiting_for_login = False
            live.meta["waiting_for_login"] = False
            live.emit("log", {"line": "[UI] 已发送确认信号 (Enter)，继续执行平台抓取与求解..."})
            return {"ok": True, "run_id": run_id, "message": "已通知浏览器平台流程继续执行"}
        except Exception as exc:
            return {"ok": False, "message": f"发送登录确认信号失败: {exc}"}

    def list_jobs(self, limit: int = 50, thread_id: str | None = None) -> list[dict[str, Any]]:
        rows = self.store.list_solve_jobs(limit=limit, thread_id=thread_id)
        out: list[dict[str, Any]] = []
        for row in rows:
            live = self._jobs.get(row["run_id"])
            if live:
                row["running"] = not live.done
                row["status"] = str(live.meta.get("status") or ("running" if not live.done else "completed"))
                row["summary"] = dict(live.meta.get("summary") or row.get("summary") or {})
                row["waiting_for_login"] = live.waiting_for_login
                row["flags_detected"] = list(live.flags_detected)
                row["log_lines"] = len(live.lines)
            else:
                if row["status"] == "running":
                    row["status"] = "interrupted"
                row["running"] = False
                row["waiting_for_login"] = False
                row["flags_detected"] = (row.get("summary") or {}).get("flags_detected", [])
            out.append(row)
        return out

    def _remove_job_files(self, run_id: str, log_path: str = "") -> None:
        if log_path:
            lp = (self.repo_root / log_path).resolve()
            if lp.is_relative_to(self.repo_root) and lp.is_file():
                with contextlib.suppress(OSError):
                    lp.unlink()
        ev_path = self.repo_root / ".runtime" / "solver_events" / f"{run_id}.jsonl"
        if ev_path.is_file():
            with contextlib.suppress(OSError):
                ev_path.unlink()
        gd_path = self.repo_root / ".runtime" / "solver_guidance" / f"{run_id}.jsonl"
        if gd_path.is_file():
            with contextlib.suppress(OSError):
                gd_path.unlink()

    async def delete_job(self, run_id: str) -> dict[str, Any]:
        """Stop (if active), await runner teardown so log files unlock, delete DB record & files."""
        live = self._jobs.get(run_id)
        if live:
            live.deleted = True
            if not live.done:
                await self.stop_job(run_id, wait_exit=True)
            if live.task and not live.task.done():
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(asyncio.shield(live.task), timeout=2.5)
        self._jobs.pop(run_id, None)
        removed = self.store.delete_solve_job(run_id)
        log_path = str((removed or {}).get("log_path") or (live.meta.get("log_path") if live else "") or "")
        self._remove_job_files(run_id, log_path)
        await self._cleanup_docker_containers_for_run(run_id)
        if not removed and not live:
            return {"ok": False, "run_id": run_id, "message": "未找到该求解任务记录"}
        return {"ok": True, "deleted": run_id}

    async def stop_thread_jobs(self, thread_id: str, *, wait_exit: bool = False) -> list[str]:
        """Stop all currently running solve jobs associated with a chat thread concurrently."""
        run_ids = set(self.store.list_thread_linked_run_ids(thread_id))
        for rid, live in list(self._jobs.items()):
            if str(live.meta.get("thread_id") or "") == thread_id:
                run_ids.add(rid)
        targets = [
            rid
            for rid in sorted(run_ids)
            if (live := self._jobs.get(rid)) is not None and not live.done
        ]
        if not targets:
            return []
        results = await asyncio.gather(
            *(self.stop_job(rid, wait_exit=wait_exit) for rid in targets),
            return_exceptions=True,
        )
        return [
            rid
            for rid, res in zip(targets, results, strict=False)
            if isinstance(res, dict) and res.get("ok")
        ]

    async def cleanup_thread_jobs(self, thread_id: str) -> list[str]:
        """Stop and delete all solve jobs + log/event files owned by a deleted chat thread."""
        run_ids = self.store.list_thread_linked_run_ids(thread_id)
        # Also catch any in-memory live job tagged with this thread_id
        for rid, live in list(self._jobs.items()):
            if str(live.meta.get("thread_id") or "") == thread_id and rid not in run_ids:
                run_ids.append(rid)
        cleaned: list[str] = []
        for rid in run_ids:
            res = await self.delete_job(rid)
            if res.get("ok"):
                cleaned.append(rid)
        return cleaned

    async def prune_finished_jobs(self, thread_id: str | None = None) -> dict[str, Any]:
        """Delete all non-running solve jobs (completed/failed/stopped/interrupted) and their log files."""
        jobs = self.list_jobs(limit=200, thread_id=thread_id)
        removed_ids: list[str] = []
        for j in jobs:
            if j.get("running"):
                continue
            res = await self.delete_job(str(j["run_id"]))
            if res.get("ok"):
                removed_ids.append(str(j["run_id"]))
        return {"ok": True, "deleted_count": len(removed_ids), "deleted_run_ids": removed_ids}

    def get_job(self, run_id: str) -> dict[str, Any] | None:
        live = self._jobs.get(run_id)
        if live:
            return {
                **live.meta,
                "running": not live.done,
                "waiting_for_login": live.waiting_for_login,
                "flags_detected": list(live.flags_detected),
                "recent_logs": [item["data"]["line"] for item in list(live.lines)[-200:]],
            }
        row = self.store.get_solve_job(run_id)
        if not row:
            return None
        if row["status"] == "running":
            row["status"] = "interrupted"
        row["running"] = False
        row["waiting_for_login"] = False
        row["flags_detected"] = list((row.get("summary") or {}).get("flags_detected") or [])
        row["recent_logs"] = self.read_job_log_tail(row.get("log_path", ""), max_lines=200)
        return row

    def get_live_job(self, run_id: str) -> LiveSolveJob | None:
        return self._jobs.get(run_id)

    def read_structured_solver_events(self, run_id: str, limit: int = 120) -> list[dict[str, Any]]:
        """Read structured UnifiedSolver telemetry events for a run_id."""
        live = self._jobs.get(run_id)
        if live and live.solver_events:
            return [item["data"] for item in list(live.solver_events)[-limit:]]
        ev_path = self.repo_root / ".runtime" / "solver_events" / f"{run_id}.jsonl"
        if not ev_path.is_file():
            return []
        out: list[dict[str, Any]] = []
        try:
            for ln in ev_path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]:
                if not ln.strip():
                    continue
                try:
                    parsed = json.loads(ln)
                    if isinstance(parsed, dict):
                        out.append(parsed)
                except json.JSONDecodeError:
                    continue
        except OSError:
            return []
        return out

    def read_job_log_tail(self, log_path: str, max_lines: int = 120) -> list[str]:
        if not log_path:
            return []
        p = (self.repo_root / log_path).resolve()
        if not p.is_relative_to(self.repo_root) or not p.is_file():
            return []
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            return lines[-max_lines:]
        except OSError:
            return []

    def read_trace_progress(
        self,
        *,
        challenge: str = "",
        run_id: str = "",
        limit_steps: int = 12,
    ) -> dict[str, Any]:
        """Read structured recent tool steps, flags, and cost from matching logs/trace-*.jsonl."""
        logs_dir = self.repo_root / "logs"
        if not logs_dir.is_dir():
            return {}
        ch_slug = Path(challenge).name.lower() if challenge else ""
        candidates = sorted(
            logs_dir.glob("trace-*.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        matched: Path | None = None
        fallback_slug: Path | None = None
        for fp in candidates[:30]:
            fname = fp.name.lower()
            if run_id:
                if run_id.lower() in fname:
                    matched = fp
                    break
                # Peek first 3 lines for exact JSON run_id match (SolverTracer embeds run_id inside start event)
                try:
                    with fp.open(encoding="utf-8", errors="replace") as f:
                        for _ in range(3):
                            ln = f.readline()
                            if not ln:
                                break
                            if run_id in ln:
                                matched = fp
                                break
                    if matched is not None:
                        break
                except OSError:
                    pass
            if fallback_slug is None and ch_slug and ch_slug in fname:
                fallback_slug = fp
        if matched is None:
            matched = fallback_slug
        if matched is None:
            return {}
        steps: list[dict[str, Any]] = []
        status = ""
        flag = ""
        cost_usd = 0.0
        total_events = 0
        try:
            with matched.open(encoding="utf-8", errors="replace") as f:
                for line in f:
                    total_events += 1
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    et = ev.get("type")
                    if et == "tool_call":
                        steps.append(
                            {
                                "step": ev.get("step"),
                                "tool": ev.get("tool"),
                                "args": str(ev.get("args") or "")[:180],
                                "result": "",
                            }
                        )
                    elif et == "tool_result" and steps:
                        steps[-1]["result"] = str(ev.get("result") or "")[:240]
                    elif et == "finish":
                        status = str(ev.get("status") or status)
                        flag = str(ev.get("flag") or flag)
                        if ev.get("cost_usd") is not None:
                            cost_usd = float(ev.get("cost_usd") or 0.0)
        except OSError:
            return {}
        return {
            "trace_file": matched.name,
            "total_events": total_events,
            "status": status,
            "flag": flag,
            "cost_usd": round(cost_usd, 6),
            "recent_steps": steps[-limit_steps:],
        }

    async def _force_kill_tree(self, proc: asyncio.subprocess.Process) -> None:
        pid = proc.pid
        if os.name == "nt" and pid:
            # Walk and kill the entire Windows child process tree before killing parent PID.
            try:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/F",
                    "/T",
                    "/PID",
                    str(pid),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(killer.wait(), timeout=3.0)
            except Exception:
                pass
        elif os.name != "nt" and pid:
            import signal as _sig

            with contextlib.suppress(ProcessLookupError, PermissionError, Exception):
                os.killpg(pid, _sig.SIGKILL)
        with contextlib.suppress(ProcessLookupError, Exception):
            proc.kill()

    async def stop_job(self, run_id: str, *, wait_exit: bool = True) -> dict[str, Any]:
        live = self._jobs.get(run_id)
        if not live or live.done:
            return {"ok": False, "run_id": run_id, "message": "该任务当前未在运行中"}
        live.stop_requested = True
        live.meta["status"] = "stopping"
        live.waiting_for_login = False
        live.emit("log", {"line": "[UI] 收到停止请求，正在立即终止进程并回收沙箱容器..."})
        self._wake_waiters(thread_id=str(live.meta.get("thread_id") or ""))
        proc = live.process

        async def _finish_terminate() -> None:
            if proc is not None:
                if os.name == "nt":
                    await self._force_kill_tree(proc)
                    with contextlib.suppress(TimeoutError, ProcessLookupError):
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                else:
                    with contextlib.suppress(ProcessLookupError):
                        proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=1.5)
                    except TimeoutError:
                        await self._force_kill_tree(proc)
                    except ProcessLookupError:
                        pass
            await self._cleanup_docker_containers_for_run(run_id)

        if wait_exit:
            await _finish_terminate()
        else:
            asyncio.create_task(_finish_terminate(), name=f"ctf_kill_{run_id}")
        return {"ok": True, "run_id": run_id, "status": "stopping"}

    async def shutdown_all(self) -> None:
        """Gracefully terminate all running solve/sandbox child processes and orphan Docker containers on exit."""
        running = [rid for rid, j in list(self._jobs.items()) if not j.done]
        for rid in running:
            try:
                await self.stop_job(rid, wait_exit=True)
            except Exception:
                pass
        await self.cleanup_orphan_sandboxes()

    def send_solver_guidance(
        self,
        run_id: str,
        guidance: str,
        *,
        sender: str = "coordinator",
        challenge: str = "",
        target_agent: str = "",
    ) -> dict[str, Any]:
        """Deliver real-time mid-run corrective guidance into a running UnifiedSolver's inbox."""
        clean_msg = guidance.strip()
        if not clean_msg:
            return {"ok": False, "message": "指导内容不能为空"}
        clean_challenge = challenge.strip()
        clean_agent = target_agent.strip()
        live = self._jobs.get(run_id)
        row = live.meta if live else self.store.get_solve_job(run_id)
        if not row:
            return {"ok": False, "message": f"未找到运行任务 {run_id}"}
        if not live or live.done:
            return {"ok": False, "message": f"任务 {run_id} 已结束（status={row.get('status')}），无法注入中途指导"}
        inbox_path = self.repo_root / ".runtime" / "solver_guidance" / f"{run_id}.jsonl"
        inbox_path.parent.mkdir(parents=True, exist_ok=True)
        rec: dict[str, Any] = {
            "id": uuid.uuid4().hex[:10],
            "ts": time.time(),
            "sender": sender,
            "message": clean_msg,
        }
        if clean_challenge:
            rec["challenge"] = clean_challenge
        if clean_agent:
            rec["target_agent"] = clean_agent
        with inbox_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        scope_parts = [p for p in (clean_challenge, clean_agent) if p]
        scope_tag = f" ({' / '.join(scope_parts)})" if scope_parts else ""
        live.emit(
            "log",
            {"line": f"[COORDINATOR → SOLVER 实时纠偏指导{scope_tag}] {clean_msg[:300]}"},
        )
        live.emit(
            "solver_event",
            {
                "ts": rec["ts"],
                "run_id": run_id,
                "challenge": clean_challenge or str(live.meta.get("challenge") or ""),
                "agent": clean_agent,
                "event": "coordinator_guidance",
                "data": {
                    "sender": sender,
                    "message": clean_msg,
                    "challenge": clean_challenge,
                    "target_agent": clean_agent,
                },
            },
        )
        return {
            "ok": True,
            "run_id": run_id,
            "guidance_id": rec["id"],
            "challenge": clean_challenge,
            "target_agent": clean_agent,
            "delivered": True,
        }

    async def send_operator_message(self, run_id: str, message: str) -> dict[str, Any]:
        live = self._jobs.get(run_id)
        row = live.meta if live else self.store.get_solve_job(run_id)
        if not row:
            return {"ok": False, "message": f"未找到运行任务 {run_id}"}
        port = int(row.get("msg_port") or 0)
        if port <= 0:
            return {"ok": False, "message": "仅 Coordinator 协调者模式支持实时注入 Operator 指令。"}
        try:
            async with httpx.AsyncClient(timeout=8.0, trust_env=False) as client:
                resp = await client.post(
                    f"http://127.0.0.1:{port}/message",
                    json={"message": message},
                )
            if resp.status_code >= 400:
                return {"ok": False, "status_code": resp.status_code, "message": resp.text[:300]}
            if live:
                live.emit("log", {"line": f"[OPERATOR → COORDINATOR] {message}"})
            return {"ok": True, "run_id": run_id, "port": port, "response": resp.json()}
        except Exception as exc:
            return {"ok": False, "message": f"向 Coordinator (127.0.0.1:{port}) 发送消息失败: {exc}"}

    def list_historical_state_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        try:
            db_path = (self.repo_root / Settings().challenge_state_db_path).resolve()
        except Exception:
            db_path = (self.repo_root / ".runtime/challenge_state.sqlite3").resolve()
        if not db_path.is_file():
            return []
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
            conn.row_factory = sqlite3.Row
            with contextlib.closing(conn):
                runs = conn.execute(
                    """
                    SELECT r.run_id, r.platform, r.origin, r.status, r.created_at, r.updated_at,
                           COUNT(c.native_id) AS challenge_count,
                           SUM(CASE WHEN c.state = 'solved' THEN 1 ELSE 0 END) AS solved_count
                    FROM runs r
                    LEFT JOIN challenges c ON c.run_id = r.run_id
                    GROUP BY r.run_id
                    ORDER BY r.updated_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
                return [
                    {
                        "run_id": r["run_id"],
                        "platform": r["platform"],
                        "origin": r["origin"],
                        "status": r["status"],
                        "challenge_count": int(r["challenge_count"] or 0),
                        "solved_count": int(r["solved_count"] or 0),
                        "created_at": r["created_at"],
                        "updated_at": r["updated_at"],
                    }
                    for r in runs
                ]
        except sqlite3.Error:
            return []
