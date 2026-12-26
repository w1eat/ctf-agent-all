"""SQLite persistence for Web UI chat threads, settings, memories, and solve jobs."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

DEFAULT_WEB_DB_PATH = Path(".runtime/web_ui.sqlite3")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class WebUIStore:
    """Dedicated SQLite ledger for the CTF-Agent Web UI and conversational operator agent."""

    def __init__(self, path: str | Path = DEFAULT_WEB_DB_PATH) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _initialize(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS kv_settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chat_threads (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    challenge_name TEXT,
                    agent_id TEXT NOT NULL DEFAULT 'ctco',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS custom_agents (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    engine TEXT NOT NULL DEFAULT 'ctco',
                    is_builtin INTEGER NOT NULL DEFAULT 0,
                    can_coordinate INTEGER NOT NULL DEFAULT 1,
                    protocol_override TEXT NOT NULL DEFAULT '',
                    model_override TEXT NOT NULL DEFAULT '',
                    base_url_override TEXT NOT NULL DEFAULT '',
                    api_key_override TEXT NOT NULL DEFAULT '',
                    api_key_env_override TEXT NOT NULL DEFAULT '',
                    reasoning_effort TEXT NOT NULL DEFAULT '',
                    system_prompt TEXT NOT NULL DEFAULT '',
                    tool_groups_json TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chat_messages (
                    id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    thinking TEXT NOT NULL DEFAULT '',
                    tool_events_json TEXT NOT NULL DEFAULT '[]',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    FOREIGN KEY (thread_id) REFERENCES chat_threads(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_chat_messages_thread
                    ON chat_messages(thread_id, created_at);
                CREATE TABLE IF NOT EXISTS thread_llm_items (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    thread_id TEXT NOT NULL,
                    chat_message_id TEXT NOT NULL DEFAULT '',
                    role TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    FOREIGN KEY (thread_id) REFERENCES chat_threads(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_thread_llm_items_thread
                    ON thread_llm_items(thread_id, seq);
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    content TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'general',
                    source TEXT NOT NULL DEFAULT 'user_direct',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS solve_jobs (
                    run_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL DEFAULT '',
                    mode TEXT NOT NULL,
                    challenge TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT 'local',
                    models_json TEXT NOT NULL DEFAULT '[]',
                    command_json TEXT NOT NULL DEFAULT '[]',
                    msg_port INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'running',
                    pid INTEGER,
                    exit_code INTEGER,
                    log_path TEXT NOT NULL DEFAULT '',
                    summary_json TEXT NOT NULL DEFAULT '{}',
                    started_at REAL NOT NULL,
                    ended_at REAL
                );
                CREATE INDEX IF NOT EXISTS idx_solve_jobs_started
                    ON solve_jobs(started_at DESC);
                CREATE TABLE IF NOT EXISTS competition_board (
                    thread_id TEXT NOT NULL,
                    challenge_name TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'misc',
                    status TEXT NOT NULL DEFAULT 'queued',
                    endpoint TEXT NOT NULL DEFAULT '',
                    solver_run_id TEXT NOT NULL DEFAULT '',
                    candidate_flag TEXT NOT NULL DEFAULT '',
                    submitted INTEGER NOT NULL DEFAULT 0,
                    notes TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (thread_id, challenge_name),
                    FOREIGN KEY (thread_id) REFERENCES chat_threads(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_competition_board_thread
                    ON competition_board(thread_id, updated_at DESC);
                """
            )
            # Safe schema migration for existing databases
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(chat_threads)").fetchall()}
            if "agent_id" not in cols:
                conn.execute(
                    "ALTER TABLE chat_threads ADD COLUMN agent_id TEXT NOT NULL DEFAULT 'ctco'"
                )
            acols = {r["name"] for r in conn.execute("PRAGMA table_info(custom_agents)").fetchall()}
            for col_name in ("protocol_override", "api_key_override", "api_key_env_override"):
                if col_name not in acols:
                    conn.execute(
                        f"ALTER TABLE custom_agents ADD COLUMN {col_name} TEXT NOT NULL DEFAULT ''"
                    )
            jcols = {r["name"] for r in conn.execute("PRAGMA table_info(solve_jobs)").fetchall()}
            if "thread_id" not in jcols:
                conn.execute(
                    "ALTER TABLE solve_jobs ADD COLUMN thread_id TEXT NOT NULL DEFAULT ''"
                )

    # --- KV Settings ---
    def get_setting(self, key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value_json FROM kv_settings WHERE key = ?",
                (key,),
            ).fetchone()
        if not row:
            return None
        try:
            parsed = json.loads(row["value_json"])
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None

    def set_setting(self, key: str, value: dict[str, Any]) -> None:
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kv_settings (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (key, json.dumps(value, ensure_ascii=False), now),
            )

    # --- Chat Threads ---
    def list_chat_threads(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, title, challenge_name, agent_id, created_at, updated_at
                FROM chat_threads
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def create_chat_thread(
        self,
        *,
        thread_id: str,
        title: str = "新 CTCO 协调对话",
        challenge_name: str | None = None,
        agent_id: str = "ctco",
    ) -> dict[str, Any]:
        now = time.time()
        clean_title = title.strip() or "新 CTCO 协调对话"
        aid = (agent_id or "ctco").strip()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO chat_threads (id, title, challenge_name, agent_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (thread_id, clean_title, challenge_name, aid, now, now),
            )
        return {
            "id": thread_id,
            "title": clean_title,
            "challenge_name": challenge_name,
            "agent_id": aid,
            "created_at": now,
            "updated_at": now,
        }

    def get_chat_thread(self, thread_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, title, challenge_name, agent_id, created_at, updated_at FROM chat_threads WHERE id = ?",
                (thread_id,),
            ).fetchone()
        return dict(row) if row else None

    def update_chat_thread(
        self,
        thread_id: str,
        *,
        title: str | None = None,
        challenge_name: str | None = None,
        update_challenge: bool = False,
        agent_id: str | None = None,
    ) -> dict[str, Any] | None:
        existing = self.get_chat_thread(thread_id)
        if not existing:
            return None
        new_title = title.strip() if isinstance(title, str) and title.strip() else existing["title"]
        new_ch = challenge_name if (update_challenge or challenge_name is not None) else existing["challenge_name"]
        new_agent = agent_id.strip() if isinstance(agent_id, str) and agent_id.strip() else existing.get("agent_id", "ctco")
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE chat_threads
                SET title = ?, challenge_name = ?, agent_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_title, new_ch, new_agent, now, thread_id),
            )
        return self.get_chat_thread(thread_id)

    def delete_chat_thread(self, thread_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM chat_threads WHERE id = ?", (thread_id,))
        return cur.rowcount > 0

    def _row_to_message(self, row: sqlite3.Row) -> dict[str, Any]:
        try:
            tool_events = json.loads(row["tool_events_json"])
        except json.JSONDecodeError:
            tool_events = []
        try:
            metadata = json.loads(row["metadata_json"])
        except json.JSONDecodeError:
            metadata = {}
        return {
            "id": row["id"],
            "thread_id": row["thread_id"],
            "role": row["role"],
            "content": row["content"],
            "thinking": row["thinking"],
            "tool_events": tool_events if isinstance(tool_events, list) else [],
            "metadata": metadata if isinstance(metadata, dict) else {},
            "created_at": row["created_at"],
        }

    def list_chat_messages(self, thread_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, thread_id, role, content, thinking, tool_events_json, metadata_json, created_at
                FROM chat_messages
                WHERE thread_id = ?
                ORDER BY created_at ASC, rowid ASC
                """,
                (thread_id,),
            ).fetchall()
        return [self._row_to_message(r) for r in rows]

    def append_chat_message(
        self,
        *,
        msg_id: str,
        thread_id: str,
        role: str,
        content: str,
        thinking: str = "",
        tool_events: list[dict[str, Any]] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        te = tool_events or []
        meta = metadata or {}
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO chat_messages (
                    id, thread_id, role, content, thinking, tool_events_json, metadata_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    msg_id,
                    thread_id,
                    role,
                    content,
                    thinking,
                    json.dumps(te, ensure_ascii=False),
                    json.dumps(meta, ensure_ascii=False),
                    now,
                ),
            )
            conn.execute(
                "UPDATE chat_threads SET updated_at = ? WHERE id = ?",
                (now, thread_id),
            )
        return {
            "id": msg_id,
            "thread_id": thread_id,
            "role": role,
            "content": content,
            "thinking": thinking,
            "tool_events": te,
            "metadata": meta,
            "created_at": now,
        }

    # --- Structured LLM Transcript Ledger (Claude Code / Codex / solver.py pattern) ---
    def append_llm_items(
        self,
        thread_id: str,
        items: list[dict[str, Any]],
        *,
        chat_message_id: str = "",
    ) -> None:
        if not items:
            return
        now = time.time()
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO thread_llm_items (thread_id, chat_message_id, role, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (
                        thread_id,
                        chat_message_id,
                        str(it.get("role") or "user"),
                        json.dumps(it, ensure_ascii=False),
                        now,
                    )
                    for it in items
                ],
            )

    def list_llm_items(
        self,
        thread_id: str,
        *,
        after_last_compaction: bool = True,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            start_seq = 0
            if after_last_compaction:
                row = conn.execute(
                    """
                    SELECT seq FROM thread_llm_items
                    WHERE thread_id = ? AND role = 'compaction'
                    ORDER BY seq DESC LIMIT 1
                    """,
                    (thread_id,),
                ).fetchone()
                if row:
                    start_seq = int(row["seq"])
            rows = conn.execute(
                """
                SELECT seq, chat_message_id, role, payload_json, created_at
                FROM thread_llm_items
                WHERE thread_id = ? AND seq >= ?
                ORDER BY seq ASC
                """,
                (thread_id, start_seq),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                payload = json.loads(r["payload_json"])
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                out.append(payload)
        return out

    def append_llm_compaction(
        self,
        thread_id: str,
        *,
        summary_text: str,
        keep_tail: list[dict[str, Any]],
        chat_message_id: str = "",
    ) -> None:
        """Append a compaction boundary + verbatim tail items without deleting raw archive rows."""
        now = time.time()
        compaction_payload = {
            "role": "user",
            "content": f"【此前对话的结构化上下文压缩摘要】\n{summary_text}",
            "_is_compaction": True,
        }
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO thread_llm_items (thread_id, chat_message_id, role, payload_json, created_at)
                VALUES (?, ?, 'compaction', ?, ?)
                """,
                (thread_id, chat_message_id, json.dumps(compaction_payload, ensure_ascii=False), now),
            )
            if keep_tail:
                conn.executemany(
                    """
                    INSERT INTO thread_llm_items (thread_id, chat_message_id, role, payload_json, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            thread_id,
                            chat_message_id,
                            str(it.get("role") or "user"),
                            json.dumps(it, ensure_ascii=False),
                            now,
                        )
                        for it in keep_tail
                    ],
                )

    def update_chat_tool_review(
        self,
        *,
        thread_id: str,
        call_id: str,
        review_status: str,
        review_note: str = "",
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, tool_events_json
                FROM chat_messages
                WHERE thread_id = ? AND role = 'assistant'
                ORDER BY created_at DESC
                """,
                (thread_id,),
            ).fetchall()
            for row in rows:
                try:
                    events = json.loads(row["tool_events_json"])
                except json.JSONDecodeError:
                    continue
                if not isinstance(events, list):
                    continue
                for ev in events:
                    if isinstance(ev, dict) and ev.get("call_id") == call_id:
                        ev["review_status"] = review_status
                        ev["review_note"] = review_note
                        conn.execute(
                            "UPDATE chat_messages SET tool_events_json = ? WHERE id = ?",
                            (json.dumps(events, ensure_ascii=False), row["id"]),
                        )
                        return ev
        return None

    def fork_chat_thread(
        self,
        *,
        source_thread_id: str,
        new_thread_id: str,
        up_to_message_id: str | None = None,
    ) -> dict[str, Any] | None:
        now = time.time()
        with self._connect() as conn:
            src_row = conn.execute(
                "SELECT id, title, challenge_name, agent_id FROM chat_threads WHERE id = ?",
                (source_thread_id,),
            ).fetchone()
            if not src_row:
                return None
            msg_rows = conn.execute(
                """
                SELECT id, role, content, thinking, tool_events_json, metadata_json, created_at
                FROM chat_messages
                WHERE thread_id = ?
                ORDER BY created_at ASC, rowid ASC
                """,
                (source_thread_id,),
            ).fetchall()
            copied_rows: list[sqlite3.Row] = []
            found_boundary = up_to_message_id is None
            for mr in msg_rows:
                copied_rows.append(mr)
                if up_to_message_id and mr["id"] == up_to_message_id:
                    found_boundary = True
                    break
            if up_to_message_id and not found_boundary:
                return None

            new_title = f"{src_row['title']} (分支)"
            conn.execute(
                """
                INSERT INTO chat_threads (id, title, challenge_name, agent_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    new_thread_id,
                    new_title,
                    src_row["challenge_name"],
                    str(src_row["agent_id"] or "ctco"),
                    now,
                    now,
                ),
            )
            old_to_new_id: dict[str, str] = {}
            for mr in copied_rows:
                nid = new_id("msg")
                old_to_new_id[str(mr["id"])] = nid
                conn.execute(
                    """
                    INSERT INTO chat_messages (
                        id, thread_id, role, content, thinking,
                        tool_events_json, metadata_json, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        nid,
                        new_thread_id,
                        mr["role"],
                        mr["content"],
                        mr["thinking"],
                        mr["tool_events_json"],
                        mr["metadata_json"],
                        mr["created_at"],
                    ),
                )
            src_items = conn.execute(
                """
                SELECT seq, chat_message_id, role, payload_json, created_at
                FROM thread_llm_items
                WHERE thread_id = ?
                ORDER BY seq ASC
                """,
                (source_thread_id,),
            ).fetchall()
            if src_items:
                allowed_msg_ids = set(old_to_new_id.keys())
                max_seq: int | None = None
                if up_to_message_id:
                    for row in src_items:
                        if row["chat_message_id"] in allowed_msg_ids:
                            max_seq = int(row["seq"])
                    # If no thread_llm_items match the copied boundary messages, copy none (never leak future items)
                    to_insert = (
                        [
                            (
                                new_thread_id,
                                old_to_new_id.get(row["chat_message_id"], ""),
                                row["role"],
                                row["payload_json"],
                                row["created_at"],
                            )
                            for row in src_items
                            if max_seq is not None and int(row["seq"]) <= max_seq
                        ]
                        if max_seq is not None
                        else []
                    )
                else:
                    to_insert = [
                        (
                            new_thread_id,
                            old_to_new_id.get(row["chat_message_id"], ""),
                            row["role"],
                            row["payload_json"],
                            row["created_at"],
                        )
                        for row in src_items
                    ]
                if to_insert:
                    conn.executemany(
                        """
                        INSERT INTO thread_llm_items (thread_id, chat_message_id, role, payload_json, created_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        to_insert,
                    )
            # Only copy competition_board for full-thread forks, and clear solver_run_id ownership so
            # deleting/stopping a forked branch never kills or deletes the parent thread's live solve jobs.
            if not up_to_message_id:
                board_rows = conn.execute(
                    """
                    SELECT challenge_name, category, status, endpoint,
                           candidate_flag, submitted, notes, updated_at
                    FROM competition_board
                    WHERE thread_id = ?
                    """,
                    (source_thread_id,),
                ).fetchall()
                if board_rows:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO competition_board (
                            thread_id, challenge_name, category, status, endpoint,
                            solver_run_id, candidate_flag, submitted, notes, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                new_thread_id,
                                r["challenge_name"],
                                r["category"],
                                r["status"],
                                r["endpoint"],
                                "",
                                r["candidate_flag"],
                                r["submitted"],
                                r["notes"],
                                r["updated_at"],
                            )
                            for r in board_rows
                        ],
                    )
        return self.get_chat_thread(new_thread_id)

    def rewind_chat_thread(
        self,
        *,
        thread_id: str,
        from_message_id: str,
    ) -> dict[str, Any] | None:
        msgs = self.list_chat_messages(thread_id)
        idx = next((i for i, m in enumerate(msgs) if m["id"] == from_message_id), -1)
        if idx < 0:
            return None
        removed = msgs[idx:]
        ids = [m["id"] for m in removed]
        with self._connect() as conn:
            placeholders = ",".join("?" for _ in ids)
            seq_row = conn.execute(
                f"SELECT MIN(seq) AS min_seq FROM thread_llm_items WHERE thread_id = ? AND chat_message_id IN ({placeholders})",
                [thread_id, *ids],
            ).fetchone()
            if seq_row and seq_row["min_seq"] is not None:
                conn.execute(
                    "DELETE FROM thread_llm_items WHERE thread_id = ? AND seq >= ?",
                    (thread_id, int(seq_row["min_seq"])),
                )
            conn.execute(
                f"DELETE FROM chat_messages WHERE thread_id = ? AND id IN ({placeholders})",
                [thread_id, *ids],
            )
            conn.execute(
                "UPDATE chat_threads SET updated_at = ? WHERE id = ?",
                (time.time(), thread_id),
            )
        return {
            "ok": True,
            "removed_count": len(removed),
            "target_message": removed[0],
        }

    # --- Long-Term Operator Memories ---
    def list_memories(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, content, category, source, metadata_json, created_at
                FROM memories
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                meta = json.loads(r["metadata_json"])
            except json.JSONDecodeError:
                meta = {}
            out.append(
                {
                    "id": r["id"],
                    "content": r["content"],
                    "category": r["category"],
                    "source": r["source"],
                    "metadata": meta,
                    "created_at": r["created_at"],
                }
            )
        return out

    def save_memory(
        self,
        *,
        memory_id: str,
        content: str,
        category: str = "general",
        source: str = "user_direct",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        meta = metadata or {}
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO memories (id, content, category, source, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (memory_id, content.strip(), category, source, json.dumps(meta, ensure_ascii=False), now),
            )
        return {
            "id": memory_id,
            "content": content.strip(),
            "category": category,
            "source": source,
            "metadata": meta,
            "created_at": now,
        }

    def delete_memory(self, memory_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
        return cur.rowcount > 0

    def clear_memories(self) -> int:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM memories")
        return cur.rowcount

    # --- Structured Competition Task Board ---
    def list_board_items(self, thread_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT thread_id, challenge_name, category, status, endpoint,
                       solver_run_id, candidate_flag, submitted, notes, updated_at
                FROM competition_board
                WHERE thread_id = ?
                ORDER BY updated_at DESC, challenge_name ASC
                """,
                (thread_id,),
            ).fetchall()
        return [
            {
                "thread_id": r["thread_id"],
                "challenge_name": r["challenge_name"],
                "category": r["category"],
                "status": r["status"],
                "endpoint": r["endpoint"],
                "solver_run_id": r["solver_run_id"],
                "candidate_flag": r["candidate_flag"],
                "submitted": bool(r["submitted"]),
                "notes": r["notes"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    def upsert_board_item(
        self,
        *,
        thread_id: str,
        challenge_name: str,
        category: str | None = None,
        status: str | None = None,
        endpoint: str | None = None,
        solver_run_id: str | None = None,
        candidate_flag: str | None = None,
        submitted: bool | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        name = challenge_name.strip()
        if not name:
            raise ValueError("challenge_name 不能为空")
        valid_statuses = {"queued", "recon", "solving", "candidate", "solved", "blocked", "skipped"}
        existing = next(
            (x for x in self.list_board_items(thread_id) if x["challenge_name"] == name),
            None,
        )
        final_cat = (category if category is not None else (existing["category"] if existing else "misc")).strip() or "misc"
        raw_st = (status if status is not None else (existing["status"] if existing else "queued")).strip().lower()
        final_st = raw_st if raw_st in valid_statuses else "queued"
        final_ep = endpoint.strip() if endpoint is not None else (existing["endpoint"] if existing else "")
        final_run = solver_run_id.strip() if solver_run_id is not None else (existing["solver_run_id"] if existing else "")
        final_flag = candidate_flag.strip() if candidate_flag is not None else (existing["candidate_flag"] if existing else "")
        final_sub = bool(submitted) if submitted is not None else (bool(existing["submitted"]) if existing else False)
        final_notes = notes.strip() if notes is not None else (existing["notes"] if existing else "")
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO competition_board (
                    thread_id, challenge_name, category, status, endpoint,
                    solver_run_id, candidate_flag, submitted, notes, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(thread_id, challenge_name) DO UPDATE SET
                    category = excluded.category,
                    status = excluded.status,
                    endpoint = excluded.endpoint,
                    solver_run_id = excluded.solver_run_id,
                    candidate_flag = excluded.candidate_flag,
                    submitted = excluded.submitted,
                    notes = excluded.notes,
                    updated_at = excluded.updated_at
                """,
                (
                    thread_id,
                    name,
                    final_cat,
                    final_st,
                    final_ep,
                    final_run,
                    final_flag,
                    1 if final_sub else 0,
                    final_notes,
                    now,
                ),
            )
        return {
            "thread_id": thread_id,
            "challenge_name": name,
            "category": final_cat,
            "status": final_st,
            "endpoint": final_ep,
            "solver_run_id": final_run,
            "candidate_flag": final_flag,
            "submitted": final_sub,
            "notes": final_notes,
            "updated_at": now,
        }

    def delete_board_item(self, thread_id: str, challenge_name: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM competition_board WHERE thread_id = ? AND challenge_name = ?",
                (thread_id, challenge_name),
            )
        return cur.rowcount > 0

    def sync_board_for_solver_run(
        self,
        *,
        solver_run_id: str,
        job_status: str,
        flags_detected: list[str] | None = None,
        error_hint: str = "",
    ) -> list[str]:
        """Automatically reconcile board items linked to a finished/flagged solver run_id."""
        rid = (solver_run_id or "").strip()
        if not rid:
            return []
        flags = [str(f).strip() for f in (flags_detected or []) if str(f).strip()]
        now = time.time()
        affected_threads: list[str] = []
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT thread_id, challenge_name, status, candidate_flag, submitted, notes
                FROM competition_board
                WHERE solver_run_id = ?
                """,
                (rid,),
            ).fetchall()
            for r in rows:
                cur_status = str(r["status"] or "")
                cur_flag = str(r["candidate_flag"] or "")
                cur_notes = str(r["notes"] or "")
                new_status = cur_status
                new_flag = cur_flag
                new_notes = cur_notes

                if flags:
                    if cur_status != "solved" and not bool(r["submitted"]):
                        new_status = "candidate"
                        new_flag = flags[-1][:160]
                        cleaned_notes = cur_notes.replace("求解器运行中", "").strip(" ,，;；")
                        tag = "求解器检测到候选 Flag"
                        new_notes = f"{cleaned_notes} · {tag}" if cleaned_notes and tag not in cleaned_notes else (cleaned_notes or tag)
                    elif not new_flag:
                        new_flag = flags[-1][:160]
                elif job_status in {"failed", "stopped", "interrupted"} and cur_status == "solving":
                    new_status = "blocked"
                    cleaned_notes = cur_notes.replace("求解器运行中", "").strip(" ,，;；")
                    reason = error_hint[:100] if error_hint else job_status
                    tag = f"求解器已结束({reason})"
                    new_notes = f"{cleaned_notes} · {tag}" if cleaned_notes and tag not in cleaned_notes else (cleaned_notes or tag)
                elif job_status == "completed" and cur_status == "solving":
                    new_status = "blocked"
                    cleaned_notes = cur_notes.replace("求解器运行中", "").strip(" ,，;；")
                    tag = "求解器已结束（未找到 Flag）"
                    new_notes = f"{cleaned_notes} · {tag}" if cleaned_notes and tag not in cleaned_notes else (cleaned_notes or tag)

                if (new_status, new_flag, new_notes) != (cur_status, cur_flag, cur_notes):
                    conn.execute(
                        """
                        UPDATE competition_board
                        SET status = ?, candidate_flag = ?, notes = ?, updated_at = ?
                        WHERE thread_id = ? AND challenge_name = ?
                        """,
                        (new_status, new_flag, new_notes, now, r["thread_id"], r["challenge_name"]),
                    )
                    if r["thread_id"] not in affected_threads:
                        affected_threads.append(str(r["thread_id"]))
        return affected_threads

    # --- Solve Jobs ---
    def upsert_solve_job(self, job: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO solve_jobs (
                    run_id, thread_id, mode, challenge, platform, models_json, command_json,
                    msg_port, status, pid, exit_code, log_path, summary_json,
                    started_at, ended_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    thread_id = CASE WHEN excluded.thread_id != '' THEN excluded.thread_id ELSE solve_jobs.thread_id END,
                    status = excluded.status,
                    pid = excluded.pid,
                    exit_code = excluded.exit_code,
                    log_path = excluded.log_path,
                    summary_json = excluded.summary_json,
                    ended_at = excluded.ended_at
                """,
                (
                    str(job["run_id"]),
                    str(job.get("thread_id", "")),
                    str(job.get("mode", "single")),
                    str(job.get("challenge", "")),
                    str(job.get("platform", "local")),
                    json.dumps(job.get("models", []), ensure_ascii=False),
                    json.dumps(job.get("command", []), ensure_ascii=False),
                    int(job.get("msg_port", 0) or 0),
                    str(job.get("status", "running")),
                    job.get("pid"),
                    job.get("exit_code"),
                    str(job.get("log_path", "")),
                    json.dumps(job.get("summary", {}), ensure_ascii=False),
                    float(job.get("started_at", time.time())),
                    job.get("ended_at"),
                ),
            )

    def _row_to_job(self, row: sqlite3.Row) -> dict[str, Any]:
        row_d = dict(row)
        return {
            "run_id": row["run_id"],
            "thread_id": str(row_d.get("thread_id") or ""),
            "mode": row["mode"],
            "challenge": row["challenge"],
            "platform": row["platform"],
            "models": json.loads(row["models_json"] or "[]"),
            "command": json.loads(row["command_json"] or "[]"),
            "msg_port": row["msg_port"],
            "status": row["status"],
            "pid": row["pid"],
            "exit_code": row["exit_code"],
            "log_path": row["log_path"],
            "summary": json.loads(row["summary_json"] or "{}"),
            "started_at": row["started_at"],
            "ended_at": row["ended_at"],
        }

    def list_solve_jobs(self, limit: int = 50, thread_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if thread_id:
                rows = conn.execute(
                    "SELECT * FROM solve_jobs WHERE thread_id = ? ORDER BY started_at DESC LIMIT ?",
                    (thread_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM solve_jobs ORDER BY started_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [self._row_to_job(r) for r in rows]

    def get_solve_job(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM solve_jobs WHERE run_id = ?", (run_id,)).fetchone()
        return self._row_to_job(row) if row else None

    def delete_solve_job(self, run_id: str) -> dict[str, Any] | None:
        existing = self.get_solve_job(run_id)
        if not existing:
            return None
        with self._connect() as conn:
            conn.execute("DELETE FROM solve_jobs WHERE run_id = ?", (run_id,))
        return existing

    def list_thread_linked_run_ids(self, thread_id: str) -> list[str]:
        """Collect solve job run_ids owned by this thread (excluding jobs owned by a different thread, e.g. fork parent)."""
        run_ids: set[str] = set()
        candidate_ids: set[str] = set()
        with self._connect() as conn:
            for r in conn.execute(
                "SELECT run_id FROM solve_jobs WHERE thread_id = ?",
                (thread_id,),
            ).fetchall():
                if r["run_id"]:
                    run_ids.add(str(r["run_id"]))
            for r in conn.execute(
                "SELECT solver_run_id FROM competition_board WHERE thread_id = ? AND solver_run_id != ''",
                (thread_id,),
            ).fetchall():
                if r["solver_run_id"]:
                    candidate_ids.add(str(r["solver_run_id"]))
            for r in conn.execute(
                "SELECT tool_events_json FROM chat_messages WHERE thread_id = ? AND tool_events_json != '[]'",
                (thread_id,),
            ).fetchall():
                try:
                    evs = json.loads(r["tool_events_json"])
                except json.JSONDecodeError:
                    continue
                for ev in evs if isinstance(evs, list) else []:
                    if not isinstance(ev, dict) or ev.get("name") != "start_solve_job":
                        continue
                    res = ev.get("result")
                    if isinstance(res, dict) and res.get("run_id"):
                        candidate_ids.add(str(res["run_id"]))
            # Only adopt legacy/unowned candidate run_ids (solve_jobs.thread_id == '' or == thread_id)
            extra = candidate_ids - run_ids
            if extra:
                placeholders = ",".join("?" for _ in extra)
                owners = {
                    str(r["run_id"]): str(r["thread_id"] or "")
                    for r in conn.execute(
                        f"SELECT run_id, thread_id FROM solve_jobs WHERE run_id IN ({placeholders})",
                        list(extra),
                    ).fetchall()
                }
                for cid in extra:
                    owner = owners.get(cid, "")
                    if owner in {"", thread_id}:
                        run_ids.add(cid)
        return sorted(run_ids)

    # --- Custom Agents & Coordinators ---
    def _row_to_agent(self, row: sqlite3.Row) -> dict[str, Any]:
        try:
            groups = json.loads(row["tool_groups_json"] or "[]")
        except json.JSONDecodeError:
            groups = []
        return {
            "id": row["id"],
            "name": row["name"],
            "description": row["description"],
            "engine": row["engine"],
            "is_builtin": bool(row["is_builtin"]),
            "can_coordinate": bool(row["can_coordinate"]),
            "protocol_override": row["protocol_override"],
            "model_override": row["model_override"],
            "base_url_override": row["base_url_override"],
            "api_key_override": row["api_key_override"],
            "api_key_env_override": row["api_key_env_override"],
            "reasoning_effort": row["reasoning_effort"],
            "system_prompt": row["system_prompt"],
            "tool_groups": groups if isinstance(groups, list) else [],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_agents(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM custom_agents
                ORDER BY is_builtin DESC, created_at ASC
                """
            ).fetchall()
        return [self._row_to_agent(r) for r in rows]

    def get_agent(self, agent_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM custom_agents WHERE id = ?", (agent_id,)).fetchone()
        return self._row_to_agent(row) if row else None

    def upsert_agent(self, agent: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        existing = self.get_agent(str(agent["id"]))
        created_at = existing["created_at"] if existing else now
        is_builtin = 1 if (existing["is_builtin"] if existing else bool(agent.get("is_builtin"))) else 0
        # Preserve existing api_key_override unless explicitly overwritten (non-masked) or cleared
        prev_key = str(existing.get("api_key_override") or "") if existing else ""
        raw_ov = str(agent.get("api_key_override") or "").strip() if agent.get("api_key_override") is not None else ""
        if agent.get("clear_api_key_override"):
            new_key = ""
        elif raw_ov and "••••" not in raw_ov:
            new_key = raw_ov
        else:
            new_key = prev_key
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO custom_agents (
                    id, name, description, engine, is_builtin, can_coordinate,
                    protocol_override, model_override, base_url_override,
                    api_key_override, api_key_env_override, reasoning_effort,
                    system_prompt, tool_groups_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    description = excluded.description,
                    engine = excluded.engine,
                    can_coordinate = excluded.can_coordinate,
                    protocol_override = excluded.protocol_override,
                    model_override = excluded.model_override,
                    base_url_override = excluded.base_url_override,
                    api_key_override = excluded.api_key_override,
                    api_key_env_override = excluded.api_key_env_override,
                    reasoning_effort = excluded.reasoning_effort,
                    system_prompt = excluded.system_prompt,
                    tool_groups_json = excluded.tool_groups_json,
                    updated_at = excluded.updated_at
                """,
                (
                    str(agent["id"]),
                    str(agent.get("name") or agent["id"]),
                    str(agent.get("description") or ""),
                    str(agent.get("engine") or "ctco"),
                    is_builtin,
                    1 if agent.get("can_coordinate", True) else 0,
                    str(agent.get("protocol_override") or ""),
                    str(agent.get("model_override") or ""),
                    str(agent.get("base_url_override") or ""),
                    new_key,
                    str(agent.get("api_key_env_override") or ""),
                    str(agent.get("reasoning_effort") or ""),
                    str(agent.get("system_prompt") or ""),
                    json.dumps(agent.get("tool_groups") or [], ensure_ascii=False),
                    created_at,
                    now,
                ),
            )
        saved = self.get_agent(str(agent["id"]))
        assert saved is not None
        return saved

    def delete_agent(self, agent_id: str) -> bool:
        existing = self.get_agent(agent_id)
        if not existing or existing.get("is_builtin"):
            return False
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM custom_agents WHERE id = ? AND is_builtin = 0", (agent_id,))
        return cur.rowcount > 0
