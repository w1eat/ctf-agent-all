"""Unit and integration tests for the CTF-Agent Web UI API and conversational operator agent."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import yaml
from starlette.testclient import TestClient

from backend.web.app import create_app
from backend.web.store import WebUIStore


def _make_workspace(tmp_path: Path) -> Path:
    ch = tmp_path / "challenges" / "demo-pwn"
    ch.mkdir(parents=True)
    (ch / "metadata.yml").write_text(
        yaml.safe_dump(
            {
                "version": "beta2",
                "platform": "local",
                "name": "demo-pwn",
                "category": "pwn",
                "description": "Simple stack buffer overflow demo",
                "value": 200,
                "state": "ready",
                "connection_info": "nc 127.0.0.1 1337",
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    (ch / "writeup.md").write_text("# demo-pwn 中文题解\n\n测试内容\n", encoding="utf-8")
    (tmp_path / ".env").write_text("OPENAI_API_KEY=sk-top-secret-never-leak\n", encoding="utf-8")
    (tmp_path / "solver-mcp.local.json").write_text(
        json.dumps(
            {
                "servers": {
                    "ida": {
                        "url": "http://127.0.0.1:8744/mcp",
                        "env": {"API_TOKEN": "secret-token-value"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    return tmp_path


def test_health_brain_settings_and_memories(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    store = WebUIStore(ws / ".runtime" / "web_ui.sqlite3")
    app = create_app(store=store, repo_root=ws)
    client = TestClient(app)

    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["environment"]["challenges_total"] == 1
    assert body["environment"]["writeups_count"] == 1

    # Brain config saves key without ever echoing raw secret
    raw_secret = "sk-1234567890abcdef123456"
    r = client.put(
        "/api/brain",
        json={
            "provider": "deepseek",
            "protocol": "openai_compat",
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-chat",
            "api_key": raw_secret,
        },
    )
    assert r.status_code == 200
    cfg = r.json()["config"]
    assert cfg["configured"] is True
    assert cfg["has_api_key"] is True
    assert raw_secret not in json.dumps(cfg)
    assert "••••" in cfg["api_key_masked"]

    # Settings update (including new collaboration modes, step budgets & auto-compaction threshold) and reset
    r = client.put(
        "/api/settings",
        json={
            "agent_mode": "swarm_race",
            "reasoning_effort": "high",
            "max_steps_standard": 300,
            "max_steps_team_recon": 8,
            "max_steps_subagent": 60,
            "auto_compact_threshold_pct": 80,
        },
    )
    assert r.status_code == 200
    assert r.json()["settings"]["agent_mode"] == "swarm_race"
    assert r.json()["settings"]["reasoning_effort"] == "high"
    assert r.json()["settings"]["max_steps_standard"] == 300
    assert r.json()["settings"]["max_steps_team_recon"] == 8
    assert r.json()["settings"]["max_steps_subagent"] == 60
    assert r.json()["settings"]["auto_compact_threshold_pct"] == 80

    r = client.post("/api/settings/reset")
    assert r.status_code == 200
    assert r.json()["settings"]["agent_mode"] == "auto"

    # Memories CRUD
    r = client.post("/api/memories", json={"content": "优先用 deepseek 探测", "category": "strategy"})
    assert r.status_code == 200
    mem_id = r.json()["memory"]["id"]
    assert len(client.get("/api/memories").json()) == 1
    assert client.delete(f"/api/memories/{mem_id}").status_code == 200
    assert len(client.get("/api/memories").json()) == 0


def test_challenges_crud_and_path_traversal_blocked(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    store = WebUIStore(ws / ".runtime" / "web_ui.sqlite3")
    app = create_app(store=store, repo_root=ws)
    client = TestClient(app)

    r = client.get("/api/challenges")
    assert r.status_code == 200
    assert r.json()["total"] == 1
    assert r.json()["challenges"][0]["name"] == "demo-pwn"

    r = client.get("/api/challenges/demo-pwn")
    assert r.status_code == 200
    assert "demo-pwn 中文题解" in r.json()["writeup_markdown"]

    # Path traversal out of challenge directory MUST be rejected
    r = client.get("/api/challenges/demo-pwn/file", params={"path": "../../.env"})
    assert r.status_code == 400
    assert "sk-top-secret" not in r.text

    # Safe file read works
    r = client.get("/api/challenges/demo-pwn/file", params={"path": "writeup.md"})
    assert r.status_code == 200
    assert "测试内容" in r.json()["content"]

    # Create a new local challenge package
    r = client.post(
        "/api/challenges",
        json={
            "name": "web-sqli-01",
            "category": "web",
            "description": "Blind SQLi login",
            "connection_info": "http://127.0.0.1:8080",
            "value": 150,
        },
    )
    assert r.status_code == 200
    assert (ws / "challenges" / "web-sqli-01" / "metadata.yml").is_file()

    # MCP config never leaks env secret values
    r = client.get("/api/mcp/status")
    assert r.status_code == 200
    assert "secret-token-value" not in r.text
    assert "ida" in r.json()["mcp"]["servers"]


def test_conversational_agent_tool_calling_sse_and_thread_ops(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    store = WebUIStore(ws / ".runtime" / "web_ui.sqlite3")

    call_count = {"n": 0}

    def _mock_llm(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        if call_count["n"] == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": "先扫描本地 Pwn 题目列表，摸清现有题面与状态。",
                                "tool_calls": [
                                    {
                                        "id": "call_list_1",
                                        "type": "function",
                                        "function": {
                                            "name": "list_challenges",
                                            "arguments": json.dumps({"category": "pwn"}),
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 25, "total_tokens": 145},
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": "我已扫描本地题库，找到 1 道 Pwn 题目：`demo-pwn`（200 pts，已有中文题解）。",
                        },
                    }
                ],
                "usage": {"prompt_tokens": 220, "completion_tokens": 40, "total_tokens": 260},
            },
        )

    transport = httpx.MockTransport(_mock_llm)
    app = create_app(store=store, repo_root=ws, transport=transport)
    client = TestClient(app)

    # Configure mock brain + auto_safe policy
    client.put(
        "/api/brain",
        json={
            "provider": "openai",
            "protocol": "openai_compat",
            "base_url": "http://127.0.0.1:9999/v1",
            "model": "mock-gpt",
        },
    )
    client.put("/api/settings", json={"approval_policy": "auto_safe"})

    thr = client.post("/api/chat/threads", json={"title": "测试巡检"}).json()
    tid = thr["id"]

    # Stream one full multi-step ReAct turn
    resp = client.post(f"/api/chat/threads/{tid}/chat", json={"message": "帮我看看有哪些 pwn 题"})
    assert resp.status_code == 200
    sse_text = resp.text
    assert "event: user_message" in sse_text
    assert "event: assistant_note" in sse_text
    assert "先扫描本地 Pwn 题目列表" in sse_text
    assert "event: tool_start" in sse_text
    assert "event: tool_end" in sse_text
    assert "event: assistant_message" in sse_text
    assert "event: done" in sse_text
    assert "demo-pwn" in sse_text

    # Verify persistence, step_notes, tool review, fork, compact, export-md
    detail = client.get(f"/api/chat/threads/{tid}").json()
    assert len(detail["messages"]) == 2
    asst = detail["messages"][1]
    assert len(asst["tool_events"]) == 1
    assert asst["tool_events"][0]["name"] == "list_challenges"
    assert asst["tool_events"][0]["ok"] is True
    step_notes = asst["metadata"].get("step_notes") or []
    assert len(step_notes) == 1
    assert step_notes[0]["before_call_id"] == "call_list_1"
    assert "先扫描本地 Pwn 题目列表" in step_notes[0]["text"]

    rev = client.post(
        f"/api/chat/threads/{tid}/review",
        json={
            "call_id": "call_list_1",
            "review_status": "approved_flag",
            "review_note": "确认有效",
        },
    )
    assert rev.status_code == 200
    assert rev.json()["event"]["review_status"] == "approved_flag"

    exported = client.get(f"/api/chat/threads/{tid}/export-md").json()
    assert "demo-pwn" in exported["markdown"]
    assert "确认有效" in exported["markdown"]

    forked = client.post(f"/api/chat/threads/{tid}/fork", json={}).json()
    assert forked["id"] != tid
    assert len(client.get(f"/api/chat/threads/{forked['id']}").json()["messages"]) == 2

    compacted = client.post(f"/api/chat/threads/{tid}/compact").json()
    assert compacted["ok"] is True
    assert compacted["message"]["role"] == "system_summary"


def test_ui_env_config_injection_uploads_and_mcp_editor(tmp_path: Path) -> None:
    import base64

    from backend.web.env_config import build_subprocess_env

    ws = _make_workspace(tmp_path)
    store = WebUIStore(ws / ".runtime" / "web_ui.sqlite3")
    app = create_app(store=store, repo_root=ws)
    client = TestClient(app)

    # 1. Save Brain key and Solver Env Config through UI — verify masked API + subprocess env inheritance
    brain_secret = "sk-brain-998877665544"
    ctfd_secret = "ctfd_tok_abcdef123456"
    client.put(
        "/api/brain",
        json={
            "provider": "deepseek",
            "protocol": "openai_compat",
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-chat",
            "api_key": brain_secret,
        },
    )
    r = client.put(
        "/api/env-config",
        json={
            "inherit_brain_credentials": True,
            "ctfd_token": ctfd_secret,
            "solver_max_cost_usd": 22.5,
            "sandbox_image": "custom-ctf-sandbox",
        },
    )
    assert r.status_code == 200
    view = r.json()["config"]
    assert brain_secret not in json.dumps(view)
    assert ctfd_secret not in json.dumps(view)
    assert view["secrets"]["ctfd_token"]["source"] == "ui"
    assert view["solver_max_cost_usd"] == 22.5

    sub_env = build_subprocess_env(store)
    assert sub_env["DEEPSEEK_API_KEY"] == brain_secret
    assert sub_env["CTFD_TOKEN"] == ctfd_secret
    assert sub_env["SOLVER_MAX_COST_USD"] == "22.5"
    assert sub_env["SANDBOX_IMAGE"] == "custom-ctf-sandbox"

    # 2. Upload binary attachment into challenge distfiles/ and verify metadata.yml update
    payload_b64 = base64.b64encode(b"\x7fELFdemo-binary").decode("ascii")
    up = client.post(
        "/api/challenges/demo-pwn/upload",
        json={"filename": "vuln.bin", "content_base64": payload_b64},
    )
    assert up.status_code == 200
    assert up.json()["path"] == "distfiles/vuln.bin"
    assert (ws / "challenges" / "demo-pwn" / "distfiles" / "vuln.bin").read_bytes() == b"\x7fELFdemo-binary"
    meta = yaml.safe_load((ws / "challenges" / "demo-pwn" / "metadata.yml").read_text(encoding="utf-8"))
    assert "distfiles/vuln.bin" in meta["files"]

    # 3. Visual Solver MCP server upsert + delete
    r = client.put(
        "/api/mcp/servers/kali",
        json={"command": "python", "args": ["MCP/kali_server.py"]},
    )
    assert r.status_code == 200
    assert "kali" in r.json()["mcp"]["servers"]
    r = client.delete("/api/mcp/servers/kali")
    assert r.status_code == 200
    assert "kali" not in r.json()["mcp"]["servers"]

    # 4. Sandbox status endpoint responds cleanly
    sb = client.get("/api/sandbox/status")
    assert sb.status_code == 200
    assert sb.json()["image_name"] == "custom-ctf-sandbox"

    # 5. Delete challenge package cleanly
    dl = client.delete("/api/challenges/demo-pwn")
    assert dl.status_code == 200
    assert not (ws / "challenges" / "demo-pwn").exists()


def test_ctco_custom_agents_and_general_tools(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    store = WebUIStore(ws / ".runtime" / "web_ui.sqlite3")
    app = create_app(store=store, repo_root=ws)
    client = TestClient(app)

    # 1. Built-in coordinators include ctco, claude, codex
    r = client.get("/api/agents")
    assert r.status_code == 200
    ids = [a["id"] for a in r.json()["agents"]]
    assert {"ctco", "claude", "codex"}.issubset(set(ids))
    assert "http" in r.json()["tool_groups"]
    assert "shell" in r.json()["tool_groups"]

    # 2. Create, update, and delete a custom Agent
    created = client.post(
        "/api/agents",
        json={
            "id": "ctco-web-custom",
            "name": "自定义 Web 专家",
            "description": "专注 Web 与 API 漏洞",
            "engine": "ctco",
            "can_coordinate": True,
            "model_override": "deepseek-reasoner",
            "tool_groups": ["http", "shell", "files", "swarm"],
            "system_prompt": "优先探测 HTTP API 接口。",
        },
    )
    assert created.status_code == 200
    assert created.json()["agent"]["id"] == "ctco-web-custom"

    # Built-in ctco cannot be deleted
    assert client.delete("/api/agents/ctco").status_code == 400
    # Custom agent can be bound to a chat thread and later deleted
    thr = client.post("/api/chat/threads", json={"title": "CTCO Test", "agent_id": "ctco-web-custom"}).json()
    assert thr["agent_id"] == "ctco-web-custom"
    assert client.delete("/api/agents/ctco-web-custom").status_code == 200

    # 3. Verify general tools (write/read workspace file, .env protection, run_shell)
    import asyncio

    from backend.web.job_manager import SolveJobManager
    from backend.web.runtime_settings import AgentRuntimeSettings
    from backend.web.tools import CtfAgentToolRegistry

    reg = CtfAgentToolRegistry(store=store, job_manager=SolveJobManager(store=store, repo_root=ws), repo_root=ws)
    rt = AgentRuntimeSettings(approval_policy="auto_safe")

    wres = asyncio.run(
        reg.execute(name="write_workspace_file", arguments={"path": "notes/poc.txt", "content": "hello ctco"}, settings=rt)
    )
    assert wres["ok"] is True
    rres = asyncio.run(
        reg.execute(name="read_workspace_file", arguments={"path": "notes/poc.txt"}, settings=rt)
    )
    assert rres["ok"] is True
    assert rres["result"]["content"] == "hello ctco"

    # Reading .env must be blocked
    env_res = asyncio.run(
        reg.execute(name="read_workspace_file", arguments={"path": ".env"}, settings=rt)
    )
    assert env_res["ok"] is False

    # Running a simple shell command works cleanly
    sh_res = asyncio.run(
        reg.execute(name="run_shell", arguments={"command": "echo CTCO_SHELL_OK"}, settings=rt)
    )
    assert sh_res["ok"] is True
    assert sh_res["result"]["exit_code"] == 0
    assert "CTCO_SHELL_OK" in sh_res["result"]["stdout"]


def test_audit_fixes_model_normalization_custom_env_agent_overrides_and_security(tmp_path: Path) -> None:
    import asyncio

    from backend.agents.ctco_coordinator import _tool_schemas as ctco_tool_schemas
    from backend.web.chat_agent import CtfOperatorChatAgent
    from backend.web.env_config import SolverEnvConfig, build_subprocess_env
    from backend.web.job_manager import SolveJobManager
    from backend.web.runtime_settings import AgentRuntimeSettings, normalize_solver_model_spec
    from backend.web.tools import CtfAgentToolRegistry

    ws = _make_workspace(tmp_path)
    store = WebUIStore(ws / ".runtime" / "web_ui.sqlite3")
    app = create_app(store=store, repo_root=ws)
    client = TestClient(app)

    # 1. Solver model prefix normalization when BASE_URL is unset and DEEPSEEK_API_KEY is set
    cfg_ds = SolverEnvConfig(deepseek_api_key="sk-ds-test", base_url="")
    assert normalize_solver_model_spec("openai/deepseek-flash", cfg_ds) == "deepseek/deepseek-flash"
    assert normalize_solver_model_spec("deepseek-chat", cfg_ds) == "deepseek/deepseek-chat"
    cfg_relay = SolverEnvConfig(deepseek_api_key="sk-ds-test", base_url="https://relay.example/v1")
    assert normalize_solver_model_spec("openai/deepseek-flash", cfg_relay) == "openai/deepseek-flash"

    # 2. Generic custom environment variables (masked in API, injected into subprocess env, deletable)
    custom_secret = "tok-super-secret-value-9988"
    r = client.put(
        "/api/env-config",
        json={"custom_env_upsert": {"MY_BENCH_TOKEN": custom_secret, "MY_BENCH_URL": "https://bench.local"}},
    )
    assert r.status_code == 200
    assert custom_secret not in r.text
    env_items = {it["key"]: it for it in r.json()["config"]["custom_env_vars"]}
    assert "MY_BENCH_TOKEN" in env_items
    assert "••••" in env_items["MY_BENCH_TOKEN"]["masked"]

    # Invalid env var name must return 400
    bad = client.put("/api/env-config", json={"custom_env_upsert": {"1BAD-KEY": "x"}})
    assert bad.status_code == 400

    sub_env = build_subprocess_env(store)
    assert sub_env["MY_BENCH_TOKEN"] == custom_secret
    assert sub_env["MY_BENCH_URL"] == "https://bench.local"

    r_del = client.put("/api/env-config", json={"custom_env_delete": ["MY_BENCH_TOKEN"]})
    assert r_del.status_code == 200
    assert all(it["key"] != "MY_BENCH_TOKEN" for it in r_del.json()["config"]["custom_env_vars"])

    # 3. Per-agent protocol_override + masked api_key_override + resolution in _brain_for_agent
    agent_secret = "sk-ant-custom-secret-776655"
    created = client.post(
        "/api/agents",
        json={
            "id": "ctco-claude-alt",
            "name": "独立 Claude 专家",
            "engine": "ctco",
            "protocol_override": "anthropic",
            "model_override": "claude-sonnet-4-5",
            "base_url_override": "https://api.anthropic.com",
            "api_key_override": agent_secret,
        },
    )
    assert created.status_code == 200
    assert agent_secret not in created.text
    ag_view = created.json()["agent"]
    assert ag_view["has_api_key_override"] is True
    assert "••••" in ag_view["api_key_override_masked"]

    jm = SolveJobManager(store=store, repo_root=ws)
    op = CtfOperatorChatAgent(store=store, job_manager=jm, repo_root=ws)
    resolved_brain = op._brain_for_agent(op._resolve_agent_profile("ctco-claude-alt"))
    assert resolved_brain.protocol == "anthropic"
    assert resolved_brain.model == "claude-sonnet-4-5"
    assert resolved_brain.api_key == agent_secret

    # Clear key override
    cleared = client.put(
        "/api/agents/ctco-claude-alt",
        json={"name": "独立 Claude 专家", "clear_api_key_override": True},
    )
    assert cleared.status_code == 200
    assert cleared.json()["agent"]["has_api_key_override"] is False

    # 4. Non-loopback remote-exec security guard hides and blocks run_shell / write_workspace_file
    reg_guarded = CtfAgentToolRegistry(store=store, job_manager=jm, repo_root=ws, allow_local_exec=False)
    rt = AgentRuntimeSettings(approval_policy="auto_safe")
    schema_names = {s["name"] for s in reg_guarded.get_tool_schemas(settings=rt)}
    assert "run_shell" not in schema_names
    assert "write_workspace_file" not in schema_names
    blocked_sh = asyncio.run(reg_guarded.execute(name="run_shell", arguments={"command": "echo hi"}, settings=rt))
    assert blocked_sh["ok"] is False
    blocked_wr = asyncio.run(
        reg_guarded.execute(name="write_workspace_file", arguments={"path": "a.txt", "content": "x"}, settings=rt)
    )
    assert blocked_wr["ok"] is False

    # 5. CTCO native coordinator exposes browser tools when platform implements BrowserToolProvider
    class _FakeBrowserPlatform:
        async def call_browser_tool(self, name: str, arguments: dict) -> str:
            return "ok"

        def browser_tool_specs(self) -> list[dict]:
            return [{"name": "browser_snapshot", "description": "snap", "inputSchema": {"type": "object", "properties": {}}}]

    coord_schemas = ctco_tool_schemas(full_access=False, browser_provider=_FakeBrowserPlatform())
    coord_names = {s["name"] for s in coord_schemas}
    assert {"discover_challenges", "save_recipe", "browser_status", "browser_snapshot"}.issubset(coord_names)


def test_parallel_mode_concurrent_execution(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    store = WebUIStore(ws / ".runtime" / "web_ui.sqlite3")

    def _mock_parallel(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "子代理巡检完成：一切正常。"},
                    }
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 15, "total_tokens": 65},
            },
        )

    app = create_app(store=store, repo_root=ws, transport=httpx.MockTransport(_mock_parallel))
    client = TestClient(app)
    client.put(
        "/api/brain",
        json={
            "provider": "openai",
            "protocol": "openai_compat",
            "base_url": "http://127.0.0.1:9999/v1",
            "model": "mock-gpt",
        },
    )
    client.put("/api/settings", json={"agent_mode": "swarm_race", "approval_policy": "auto_safe"})

    thr = client.post("/api/chat/threads", json={"title": "Swarm Race Test"}).json()
    resp = client.post(f"/api/chat/threads/{thr['id']}/chat", json={"message": "启动多路攻坚"})
    assert resp.status_code == 200
    assert "event: assistant_message" in resp.text
    assert "event: done" in resp.text
    exported = client.get(f"/api/chat/threads/{thr['id']}/export-md").json()
    assert "# CTCO 协调作战与操作记录" in exported["markdown"]
    assert "CTCO 主协调器" in exported["markdown"]

    # Also verify Plan & Review mode enforces read-only tool schema boundary
    seen_tools_in_plan: list[list[str]] = []

    def _mock_plan(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_tools_in_plan.append([t["function"]["name"] for t in (body.get("tools") or [])])
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "规划方案就绪。"}}],
                "usage": {"prompt_tokens": 30, "completion_tokens": 10, "total_tokens": 40},
            },
        )

    app_plan = create_app(store=store, repo_root=ws, transport=httpx.MockTransport(_mock_plan))
    c_plan = TestClient(app_plan)
    c_plan.put("/api/settings", json={"agent_mode": "plan"})
    r_plan = c_plan.post(f"/api/chat/threads/{thr['id']}/chat", json={"message": "分析攻击面"})
    assert r_plan.status_code == 200
    assert seen_tools_in_plan and "start_solve_job" not in seen_tools_in_plan[0] and "run_shell" not in seen_tools_in_plan[0]
    assert "search_knowledge" in seen_tools_in_plan[0]


def test_delete_readonly_challenge_and_operator_reviewed_draft_approval(tmp_path: Path) -> None:
    import stat

    import pytest

    from backend.local_knowledge import LocalKnowledge, approve_draft

    ws = _make_workspace(tmp_path)
    # Put a read-only attachment file inside demo-pwn (reproduces Windows WinError 5 on rmtree)
    ro_file = ws / "challenges" / "demo-pwn" / "distfiles" / "readonly.zip"
    ro_file.parent.mkdir(parents=True, exist_ok=True)
    ro_file.write_bytes(b"PK\x03\x04readonly-test")
    ro_file.chmod(stat.S_IREAD)

    store = WebUIStore(ws / ".runtime" / "web_ui.sqlite3")
    app = create_app(store=store, repo_root=ws)
    client = TestClient(app)

    res = client.delete("/api/challenges/demo-pwn")
    assert res.status_code == 200
    assert not (ws / "challenges" / "demo-pwn").exists()

    # Pending draft rejected by default strict gate, accepted on explicit operator review, still rejects secrets
    inbox, source, idx_root = tmp_path / "inbox", tmp_path / "local", tmp_path / "index"
    inbox.mkdir()
    source.mkdir()
    pending_draft = inbox / "android-pending.md"
    pending_draft.write_text(
        "---\ntitle: \"Android VM Note\"\nsource_challenge: \"Vault\"\nverification_status: pending\n---\n\n# Android VM Note\n\nCustom VM note.\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="verification metadata"):
        approve_draft(pending_draft.name, inbox_dir=inbox, source_dir=source, index_root=idx_root)
    assert pending_draft.exists()

    approved = approve_draft(
        pending_draft.name,
        inbox_dir=inbox,
        source_dir=source,
        index_root=idx_root,
        allow_operator_review=True,
    )
    assert not pending_draft.exists()
    assert approved["snapshot_id"] == LocalKnowledge(idx_root).snapshot_id
    curated_txt = (source / pending_draft.name).read_text(encoding="utf-8")
    assert "verification_status: verified" in curated_txt
    assert "confirmation_source: operator_reviewed" in curated_txt

    # Even with allow_operator_review=True, sensitive content (flags/secrets) MUST still be blocked
    leaky = inbox / "leaky.md"
    leaky.write_text(
        "---\ntitle: \"Leaky\"\nverification_status: pending\n---\n\nFLAG{do_not_leak}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="contains a flag"):
        approve_draft(leaky.name, inbox_dir=inbox, source_dir=source, index_root=idx_root, allow_operator_review=True)
    assert leaky.exists()


def test_mid_turn_compaction_subagent_guards_and_distfiles_preservation(tmp_path: Path) -> None:
    import asyncio

    from backend.web.chat_agent import (
        ApprovalBroker,
        CtfOperatorChatAgent,
        _compact_working_messages,
    )
    from backend.web.job_manager import SolveJobManager
    from backend.web.tools import create_challenge_package

    # 1. Mid-turn sliding compaction folds old tool outputs & preserves tool_call adjacency
    msgs: list[dict] = [{"role": "user", "content": "Solve all challenges"}]
    for i in range(18):
        msgs.append(
            {
                "role": "assistant",
                "content": "",
                "reasoning_content": "R" * 4000,
                "tool_calls": [{"id": f"tc_{i}", "name": "run_shell", "arguments": {"command": f"echo {i}"}}],
            }
        )
        msgs.append(
            {
                "role": "tool",
                "tool_call_id": f"tc_{i}",
                "name": "run_shell",
                "content": ("OUTPUT_" * 1200) + str(i),
            }
        )
    assert _compact_working_messages(msgs, context_window=20_000, latest_prompt_tokens=19_000) is True
    assert msgs[0]["role"] == "user"
    # Verify no message with role=="tool" immediately follows a user message (valid tool pairing!)
    for prev, cur in zip(msgs, msgs[1:], strict=False):
        if cur.get("role") == "tool":
            assert prev.get("role") in {"assistant", "tool"}

    # 2. create_challenge_package preserves pre-downloaded distfiles & infers hybrid mode
    ws = _make_workspace(tmp_path)
    ch_root = ws / "challenges"
    pre_dist = ch_root / "hybrid-pwn" / "distfiles"
    pre_dist.mkdir(parents=True)
    (pre_dist / "vuln.elf").write_bytes(b"\x7fELFtest")
    pkg = create_challenge_package(
        ch_root,
        name="hybrid-pwn",
        category="pwn",
        description="Remote + binary",
        connection_info="nc 10.0.0.1 9999",
    )
    assert "distfiles/vuln.elf" in pkg["files"]
    meta = yaml.safe_load((ch_root / "hybrid-pwn" / "metadata.yml").read_text(encoding="utf-8"))
    assert meta["challenge_mode"] == "hybrid"
    assert "distfiles/vuln.elf" in meta["files"]

    # 3. Subagent respects allow_local_exec=False and ApprovalBroker carries an asyncio.Lock
    broker = ApprovalBroker()
    assert isinstance(broker.lock, asyncio.Lock)
    store = WebUIStore(ws / ".runtime" / "web_ui.sqlite3")
    jm = SolveJobManager(store=store, repo_root=ws)

    def _mock_sub_try_shell(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        tool_names = {t["function"]["name"] for t in body.get("tools") or []}
        assert "run_shell" not in tool_names
        assert "write_workspace_file" not in tool_names
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "已按受限权限完成分析"}}],
                "usage": {"prompt_tokens": 30, "completion_tokens": 10, "total_tokens": 40},
            },
        )

    op = CtfOperatorChatAgent(
        store=store,
        job_manager=jm,
        repo_root=ws,
        transport=httpx.MockTransport(_mock_sub_try_shell),
        allow_local_exec=False,
    )
    app = create_app(store=store, repo_root=ws)
    client = TestClient(app)
    client.put(
        "/api/brain",
        json={"provider": "openai", "protocol": "openai_compat", "base_url": "http://127.0.0.1:9999/v1", "model": "mock"},
    )
    sub_res = asyncio.run(op._delegate_to_subagent("ctco", "请分析题目"))
    assert sub_res["ok"] is True
    assert "受限权限" in sub_res["response"]


def test_empirical_fixes_compaction_patch_shell_zombie_and_cache_cost(tmp_path: Path) -> None:
    import asyncio

    from backend.web.chat_agent import (
        _build_stop_checkpoint_summary,
        _summarize_tool_events_rich,
    )
    from backend.web.job_manager import SolveJobManager
    from backend.web.llm_brain import estimate_cost_usd
    from backend.web.runtime_settings import AgentRuntimeSettings
    from backend.web.tools import CtfAgentToolRegistry

    # 1. Rich tool event summary retains late flags/jobs beyond index 10 (out of 120 events)
    events = [
        {"name": "run_shell", "ok": True, "summary": f"step {i}", "result": {"exit_code": 0}}
        for i in range(120)
    ]
    events[95] = {
        "name": "http_request",
        "ok": True,
        "summary": "HTTP 200 /challenges/submit",
        "result": {"json": {"flag": "flag{late_step_95_ok}", "status": "correct"}},
    }
    events[110] = {
        "name": "start_solve_job",
        "ok": True,
        "summary": "已启动 single 任务 run_id=job_late_110",
        "result": {"run_id": "job_late_110", "challenge": "challenges/c08"},
    }
    rich = _summarize_tool_events_rich(events)
    assert "flag{late_step_95_ok}" in rich
    assert "job_late_110" in rich
    stop_digest = _build_stop_checkpoint_summary(events)
    assert "job_late_110" in stop_digest

    # 2. Zombie status='running' solve job is automatically reconciled on startup + single mode passes --run-id
    ws = _make_workspace(tmp_path)
    store = WebUIStore(ws / ".runtime" / "web_ui.sqlite3")
    store.upsert_solve_job(
        {
            "run_id": "zombie_run_1",
            "mode": "single",
            "challenge": "challenges/demo-pwn",
            "platform": "local",
            "models": ["deepseek/deepseek-chat"],
            "command": [],
            "msg_port": 0,
            "status": "running",
            "pid": 999999,
            "exit_code": None,
            "log_path": "logs/ui-job-zombie.log",
            "summary": {},
            "started_at": 1000.0,
            "ended_at": None,
        }
    )
    jm = SolveJobManager(store=store, repo_root=ws)
    reconciled = store.get_solve_job("zombie_run_1")
    assert reconciled is not None
    assert reconciled["status"] == "interrupted"
    assert reconciled["ended_at"] is not None

    cmd = jm._build_command(
        run_id="unified_id_42",
        mode="single",
        challenge="challenges/demo-pwn",
        challenges_dir="challenges",
        platform="local",
        platform_url="",
        ctfd_token="",
        browser_profile="",
        image="ctf-sandbox",
        models=["deepseek/deepseek-chat"],
        coordinator="ctco",
        coordinator_model="",
        coordinator_full_access=None,
        writeup_model="",
        challenge_types=[],
        solver_mcp_config="",
        max_challenges=4,
        max_preparations=4,
        allow_submit=False,
        login=False,
        resume_run="",
        msg_port=0,
        verbose=False,
    )
    assert "--run-id" in cmd
    assert cmd[cmd.index("--run-id") + 1] == "unified_id_42"

    # 3. patch_workspace_file edits cleanly, enforces allow_local_exec, and UTF-16LE shell handles tricky quotes
    reg = CtfAgentToolRegistry(store=store, job_manager=jm, repo_root=ws, allow_local_exec=True)
    rt = AgentRuntimeSettings(approval_policy="auto_safe")
    asyncio.run(
        reg.execute(
            name="write_workspace_file",
            arguments={"path": "work/c08/exp.py", "content": "PORT = 8080\nprint('old')\n"},
            settings=rt,
        )
    )
    patched = asyncio.run(
        reg.execute(
            name="patch_workspace_file",
            arguments={"path": "work/c08/exp.py", "target": "PORT = 8080", "replacement": "PORT = 7860"},
            settings=rt,
        )
    )
    assert patched["ok"] is True
    assert "PORT = 7860" in (ws / "work" / "c08" / "exp.py").read_text(encoding="utf-8")

    reg_ro = CtfAgentToolRegistry(store=store, job_manager=jm, repo_root=ws, allow_local_exec=False)
    assert "patch_workspace_file" not in {s["name"] for s in reg_ro.get_tool_schemas(settings=rt)}
    assert (
        asyncio.run(
            reg_ro.execute(
                name="patch_workspace_file",
                arguments={"path": "work/c08/exp.py", "target": "7860", "replacement": "9999"},
                settings=rt,
            )
        )["ok"]
        is False
    )

    sh_quotes = asyncio.run(
        reg.execute(
            name="run_shell",
            arguments={"command": 'python -c "print(\'CTCO_QUOTES_OK\')"'},
            settings=rt,
        )
    )
    assert sh_quotes["ok"] is True
    assert sh_quotes["result"]["exit_code"] == 0
    assert "CTCO_QUOTES_OK" in sh_quotes["result"]["stdout"]

    # 4. DeepSeek cache-aware pricing discounts cached prompt tokens by 10x
    full_cost = estimate_cost_usd("deepseek-chat", 1_000_000, 0, is_local=False, cached_prompt_tokens=0)
    cached_cost = estimate_cost_usd("deepseek-chat", 1_000_000, 0, is_local=False, cached_prompt_tokens=900_000)
    assert cached_cost < full_cost * 0.25

    # 5. Historical user-uploaded images are preserved on follow-up turns ("继续")
    from backend.web.chat_agent import CtfOperatorChatAgent

    op = CtfOperatorChatAgent(store=store, job_manager=jm, repo_root=ws)
    thr = store.create_chat_thread(thread_id="thr_img_persist", title="Img Test", agent_id="ctco")
    store.append_chat_message(
        msg_id="m_img_1",
        thread_id=thr["id"],
        role="user",
        content="请看这张准考证截图",
        metadata={"images": [{"name": "ticket.png", "mime_type": "image/png", "data_url": "data:image/png;base64,AAAA"}]},
    )
    store.append_chat_message(msg_id="m_img_2", thread_id=thr["id"], role="assistant", content="收到。")
    store.append_chat_message(msg_id="m_img_3", thread_id=thr["id"], role="user", content="继续")
    hist = op._load_history_for_llm(thr["id"], rt, current_turn_images=None)
    assert hist[0].get("images") and hist[0]["images"][0]["name"] == "ticket.png"


def test_context_harness_structured_ledger_kv_cache_and_team_handoff(tmp_path: Path) -> None:
    """Verify production context harness: structured tool ledger, static KV prefix, team handoff."""
    import asyncio

    from backend.web.chat_agent import CtfOperatorChatAgent
    from backend.web.job_manager import SolveJobManager
    from backend.web.llm_brain import save_brain_config
    from backend.web.tools import create_challenge_package

    ws = _make_workspace(tmp_path)
    (ws / "work").mkdir(parents=True, exist_ok=True)
    (ws / "work" / "token_hint.txt").write_text("SECRET_TARGET_ENDPOINT=https://bench.local/api/v9", encoding="utf-8")

    store = WebUIStore(ws / ".runtime" / "web_ui.sqlite3")
    save_brain_config(
        store,
        {
            "provider": "deepseek",
            "protocol": "openai_compat",
            "base_url": "https://mock.local/v1",
            "model": "deepseek-chat",
            "api_key": "sk-test-harness",
        },
    )
    jm = SolveJobManager(store=store, repo_root=ws)

    captured_requests: list[dict] = []

    def _mock_llm(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(body)
        idx = len(captured_requests)
        # Turn 1 Step 1: call read_workspace_file
        if idx == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "先读取配置文件确认接口地址。",
                                "tool_calls": [
                                    {
                                        "id": "call_read_hint",
                                        "type": "function",
                                        "function": {
                                            "name": "read_workspace_file",
                                            "arguments": json.dumps({"path": "work/token_hint.txt"}),
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
                },
            )
        # Turn 1 Step 2: finish Turn 1
        if idx == 2:
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"role": "assistant", "content": "已确认目标地址。"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 160, "completion_tokens": 15, "total_tokens": 175},
                },
            )
        # Turn 2 Step 1: follow-up "继续"
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": "继续推进中。"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 15, "total_tokens": 215},
            },
        )

    op = CtfOperatorChatAgent(
        store=store,
        job_manager=jm,
        repo_root=ws,
        transport=httpx.MockTransport(_mock_llm),
    )
    thr = store.create_chat_thread(thread_id="thr_harness_kv", title="KV Cache Test", agent_id="ctco")

    async def _run_two_turns() -> None:
        async for _ in op.run_turn_stream(
            thread_id=thr["id"],
            user_message="检查 work/token_hint.txt",
            settings_override={"agent_mode": "standard", "approval_policy": "auto_safe"},
        ):
            pass
        # Mutate workspace between Turn 1 and Turn 2 by adding a new challenge!
        create_challenge_package(
            ws / "challenges",
            name="newly-added-ch",
            category="web",
            description="Dynamic workspace change",
        )
        async for _ in op.run_turn_stream(
            thread_id=thr["id"],
            user_message="继续",
            settings_override={"agent_mode": "standard", "approval_policy": "auto_safe"},
        ):
            pass

    asyncio.run(_run_two_turns())
    assert len(captured_requests) == 3

    # 1. System prompt is byte-for-byte identical across Turn 1 and Turn 2 despite workspace mutation!
    sys_t1 = captured_requests[0]["messages"][0]["content"]
    sys_t2 = captured_requests[2]["messages"][0]["content"]
    assert sys_t1 == sys_t2
    assert "newly-added-ch" not in sys_t2

    # 2. Dynamic <runtime_context> appears in Turn 2's user message, NOT in system prompt
    t2_msgs = captured_requests[2]["messages"]
    assert t2_msgs[-1]["role"] == "user"
    assert "<runtime_context>" in t2_msgs[-1]["content"]
    assert "newly-added-ch" in t2_msgs[-1]["content"]

    # 3. Turn 2 sees Turn 1's EXACT structured assistant(tool_calls) + tool(result) verbatim!
    tool_call_msgs = [m for m in t2_msgs if m.get("role") == "assistant" and m.get("tool_calls")]
    tool_res_msgs = [m for m in t2_msgs if m.get("role") == "tool"]
    assert len(tool_call_msgs) == 1
    assert tool_call_msgs[0]["tool_calls"][0]["function"]["name"] == "read_workspace_file"
    assert "token_hint.txt" in tool_call_msgs[0]["tool_calls"][0]["function"]["arguments"]
    assert len(tool_res_msgs) == 1
    assert tool_res_msgs[0]["tool_call_id"] == "call_read_hint"
    assert "SECRET_TARGET_ENDPOINT=https://bench.local/api/v9" in tool_res_msgs[0]["content"]

    # 4. Team mode baton handoff: Exploit Lead receives Recon Analyst's real tool calls & outputs
    team_reqs: list[dict] = []

    def _mock_team(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        team_reqs.append(body)
        n = len(team_reqs)
        if n == 1:
            # Recon calls read_workspace_file
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "侦察读取线索文件。",
                                "tool_calls": [
                                    {
                                        "id": "call_recon_1",
                                        "type": "function",
                                        "function": {
                                            "name": "read_workspace_file",
                                            "arguments": json.dumps({"path": "work/token_hint.txt"}),
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": f"阶段 {n} 完成。"}, "finish_reason": "stop"}]},
        )

    op_team = CtfOperatorChatAgent(
        store=store,
        job_manager=jm,
        repo_root=ws,
        transport=httpx.MockTransport(_mock_team),
    )
    thr_team = store.create_chat_thread(thread_id="thr_team_handoff", title="Team Handoff", agent_id="ctco")

    async def _run_team() -> None:
        async for _ in op_team.run_turn_stream(
            thread_id=thr_team["id"],
            user_message="按 Team 模式摸排",
            settings_override={"agent_mode": "team", "approval_policy": "auto_safe"},
        ):
            pass

    asyncio.run(_run_team())
    # Requests: 1=Recon tool call, 2=Recon final, 3=Exploit baton, 4=Verifier baton
    assert len(team_reqs) == 4
    exploit_msgs = team_reqs[2]["messages"]
    assert any(
        m.get("role") == "tool"
        and m.get("tool_call_id") == "call_recon_1"
        and "SECRET_TARGET_ENDPOINT" in str(m.get("content") or "")
        for m in exploit_msgs
    )


def test_context_harness_sanitize_spill_loop_vision_subagent_and_compact(tmp_path: Path) -> None:
    """Verify sanitizer, spill-to-disk, loop detector, vision warning, subagent inheritance, fork/rewind/compact."""
    import asyncio

    from backend.web.chat_agent import (
        CtfOperatorChatAgent,
        _format_tool_output_with_spill,
        _sanitize_llm_messages,
    )
    from backend.web.job_manager import SolveJobManager
    from backend.web.llm_brain import save_brain_config
    from backend.web.runtime_settings import load_runtime_settings

    ws = _make_workspace(tmp_path)
    store = WebUIStore(ws / ".runtime" / "web_ui.sqlite3")
    save_brain_config(
        store,
        {
            "provider": "deepseek",
            "protocol": "openai_compat",
            "base_url": "https://mock.local/v1",
            "model": "deepseek-chat",
            "api_key": "sk-test-harness2",
        },
    )
    jm = SolveJobManager(store=store, repo_root=ws)

    # 1. _sanitize_llm_messages strips dangling tool_calls, orphan tool replies, and merges consecutive users
    dirty = [
        {"role": "tool", "tool_call_id": "orphan_1", "name": "run_shell", "content": "orphan"},
        {"role": "user", "content": "第一句", "images": [{"name": "a.png", "data_url": "data:image/png;base64,AA"}]},
        {"role": "user", "content": "第二句"},
        {
            "role": "assistant",
            "content": "准备调工具但被中断",
            "tool_calls": [{"id": "dangling_1", "name": "run_shell", "arguments": {}}],
        },
        {"role": "user", "content": "继续"},
    ]
    clean = _sanitize_llm_messages(dirty)
    assert len(clean) == 3
    assert clean[0]["role"] == "user"
    assert "第一句" in clean[0]["content"] and "第二句" in clean[0]["content"]
    assert clean[0]["images"][0]["name"] == "a.png"
    assert clean[1] == {"role": "assistant", "content": "准备调工具但被中断"}
    assert clean[2] == {"role": "user", "content": "继续"}

    # 2. Spill-to-disk writes full large output to .runtime/tool_outputs/<call_id>.txt and is readable
    big_payload = {"ok": True, "result": {"stdout": "HEADER_START_" + ("X" * 12000) + "_TAIL_MARKER_999"}}
    spilled = _format_tool_output_with_spill(
        big_payload, repo_root=ws, call_id="call:big/output", max_inline_chars=2000
    )
    assert ".runtime/tool_outputs/call_big_output.txt" in spilled
    assert "HEADER_START_" in spilled and "_TAIL_MARKER_999" in spilled
    spill_file = ws / ".runtime" / "tool_outputs" / "call_big_output.txt"
    assert spill_file.is_file()
    assert len(spill_file.read_text(encoding="utf-8")) > 12000

    # 3. LoopDetector warning injection + Vision-drop warning + Subagent parent context inheritance
    loop_reqs: list[dict] = []
    subagent_seen_parent_ctx = False

    def _mock_loop_and_vision(request: httpx.Request) -> httpx.Response:
        nonlocal subagent_seen_parent_ctx
        body = json.loads(request.content.decode("utf-8"))
        # Simulate non-vision OpenAI-compat server returning HTTP 400 when image_url is sent
        for m in body.get("messages") or []:
            if isinstance(m.get("content"), list):
                return httpx.Response(400, json={"error": {"message": "unknown variant `image_url`, expected `text`"}})
        # Detect delegated subagent call
        first_user = next((m for m in body.get("messages") or [] if m.get("role") == "user"), {})
        if "<delegated_task>" in str(first_user.get("content") or ""):
            if "<parent_thread_context>" in str(first_user.get("content") or "") and "PARENT_FACT_777" in str(
                first_user.get("content") or ""
            ):
                subagent_seen_parent_ctx = True
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": "子代理已收到父上下文。"}, "finish_reason": "stop"}]},
            )
        loop_reqs.append(body)
        idx = len(loop_reqs)
        if idx <= 3:
            # Repeat the exact same tool call 3 times to trigger LoopDetector warning on the 3rd output
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": f"第 {idx} 次查看概览。",
                                "tool_calls": [
                                    {
                                        "id": f"call_loop_{idx}",
                                        "type": "function",
                                        "function": {"name": "get_system_overview", "arguments": "{}"},
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                },
            )
        if idx == 4:
            # Delegate to subagent codex to verify parent thread context inheritance
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "委派给子代理继续。",
                                "tool_calls": [
                                    {
                                        "id": "call_delegate_1",
                                        "type": "function",
                                        "function": {
                                            "name": "delegate_to_agent",
                                            "arguments": json.dumps({"agent_id": "codex", "task": "核对线索"}),
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "全部测试完成。"}, "finish_reason": "stop"}]},
        )

    op = CtfOperatorChatAgent(
        store=store,
        job_manager=jm,
        repo_root=ws,
        transport=httpx.MockTransport(_mock_loop_and_vision),
    )
    thr = store.create_chat_thread(thread_id="thr_loop_vis", title="Loop Vision Subagent", agent_id="ctco")
    events_seen: list[dict] = []

    async def _run_loop_turn() -> None:
        async for ev in op.run_turn_stream(
            thread_id=thr["id"],
            user_message="检查 PARENT_FACT_777 并查看截图",
            images=[{"name": "shot.png", "mime_type": "image/png", "data_url": "data:image/png;base64,AAAA"}],
            settings_override={"agent_mode": "standard", "approval_policy": "auto_safe"},
        ):
            events_seen.append(ev)

    asyncio.run(_run_loop_turn())

    # Vision drop emitted an explicit assistant_note warning!
    vision_notes = [
        ev["data"]["text"]
        for ev in events_seen
        if ev["event"] == "assistant_note" and "不支持图片输入" in str(ev["data"].get("text") or "")
    ]
    assert len(vision_notes) == 1

    # LoopDetector injected [Loop Detector Warning] into the 3rd tool response (visible in request #4)!
    req4_tools = [m for m in loop_reqs[3]["messages"] if m.get("role") == "tool"]
    assert any("[Loop Detector Warning]" in str(m.get("content") or "") for m in req4_tools)

    # Subagent inherited parent thread context!
    assert subagent_seen_parent_ctx is True

    # 4. Manual /compact archives JSONL + keeps recent tail + fork & rewind keep thread_llm_items in sync
    rt = load_runtime_settings(store)
    before_items = store.list_llm_items(thr["id"], after_last_compaction=True)
    assert len(before_items) >= 10

    def _mock_compact(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "1. 任务目标：验证压缩。\n2. 进度：已完成。",
                        },
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    op_compact = CtfOperatorChatAgent(
        store=store,
        job_manager=jm,
        repo_root=ws,
        transport=httpx.MockTransport(_mock_compact),
    )
    cmp_res = asyncio.run(op_compact.compact_thread(thr["id"]))
    assert cmp_res["ok"] is True
    archive_file = ws / cmp_res["archive_path"]
    assert archive_file.is_file()
    assert "PARENT_FACT_777" in archive_file.read_text(encoding="utf-8")

    after_items = op_compact._load_history_for_llm(thr["id"], rt)
    assert "结构化上下文压缩摘要" in after_items[0]["content"]
    # Recent tail preserved verbatim after compaction summary!
    assert len(after_items) >= 2

    # Fork copies thread_llm_items cleanly
    forked = store.fork_chat_thread(source_thread_id=thr["id"], new_thread_id="thr_forked_harness")
    assert forked is not None
    assert len(store.list_llm_items(forked["id"], after_last_compaction=True)) == len(
        store.list_llm_items(thr["id"], after_last_compaction=True)
    )

    # Rewind from the /compact summary message removes the compaction checkpoint from thread_llm_items
    compact_msg_id = cmp_res["message"]["id"]
    rewound = store.rewind_chat_thread(thread_id=thr["id"], from_message_id=compact_msg_id)
    assert rewound is not None and rewound["ok"] is True
    restored_items = store.list_llm_items(thr["id"], after_last_compaction=True)
    assert len(restored_items) == len(before_items)


def test_unified_solver_sandbox_tools_and_swarm_routing(tmp_path: Path, monkeypatch) -> None:
    """Phase 1 & 2: UnifiedSolver uses UnifiedAgentRuntime, patch/paged-read/spill/PTY/skill/MCP search, and swarm routes API models to it."""
    import asyncio
    from types import SimpleNamespace

    from backend.agents.solver import Solver
    from backend.agents.swarm import ChallengeSwarm
    from backend.agents.unified_solver import UnifiedSolver
    from backend.config import Settings
    from backend.cost_tracker import CostTracker
    from backend.prompts import ChallengeMeta
    from backend.sandbox import ExecResult
    from backend.solver_base import CANDIDATE_FOUND
    from backend.tools.core import (
        do_bash,
        do_patch_file,
        do_pty_close,
        do_pty_read,
        do_pty_start,
        do_pty_write,
        do_read_file,
    )
    from backend.web.llm_brain import BrainConfig

    monkeypatch.chdir(tmp_path)
    ch_dir = tmp_path / "challenges" / "demo-rev"
    (ch_dir / "distfiles").mkdir(parents=True)
    (ch_dir / "distfiles" / "readme.txt").write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")

    # 1. ChallengeSwarm routes deepseek/openai to UnifiedSolver, bedrock to Solver
    settings = Settings(challenge_run_id="run_unified_test", knowledge_enabled=False)
    swarm = ChallengeSwarm(
        challenge_dir=str(ch_dir),
        meta=ChallengeMeta(name="demo-rev", category="reverse"),
        platform=SimpleNamespace(),
        cost_tracker=CostTracker(),
        settings=settings,
        model_specs=["deepseek/deepseek-chat", "bedrock/us.anthropic.claude-opus-4-6-v1"],
    )
    s_uni = swarm._create_solver("deepseek/deepseek-chat")
    s_bed = swarm._create_solver("bedrock/us.anthropic.claude-opus-4-6-v1")
    try:
        assert isinstance(s_uni, UnifiedSolver)
        assert isinstance(s_bed, Solver)
    finally:
        s_uni.tracer.close()
        s_bed.tracer.close()

    # 2. Sandbox core tools: spill-to-disk in do_bash, paged read_file, patch_file, and PTY/tmux
    class FakeSandbox:
        def __init__(self) -> None:
            self.workspace_dir = str(tmp_path / "ws")
            Path(self.workspace_dir).mkdir(parents=True, exist_ok=True)
            self._container = object()
            self.files: dict[str, str] = {
                "/challenge/workspace/exp.py": "alpha\nbeta\ngamma\ndelta\n",
            }
            self.cmds: list[str] = []

        async def exec(self, command: str, timeout_s: int = 60) -> ExecResult:
            self.cmds.append(command)
            if command.startswith("uname"):
                return ExecResult(0, "x86_64\n", "")
            if "ghidra-headless" in command:
                return ExecResult(1, "", "")
            if "HUGE_OUT" in command:
                return ExecResult(0, "HEAD_OK_" + ("A" * 15000) + "_TAIL_SECRET", "")
            if "command -v tmux" in command:
                return ExecResult(0, "", "")
            if "tmux" in command:
                return ExecResult(0, "gdb> breakpoint hit\n", "")
            return ExecResult(0, "ok\n", "")

        async def read_file(self, path: str) -> str:
            if path not in self.files:
                raise FileNotFoundError(path)
            return self.files[path]

        async def write_file(self, path: str, content: str) -> None:
            self.files[path] = content

        async def stop(self) -> None:
            pass

    fs = FakeSandbox()
    big_out = asyncio.run(do_bash(fs, "echo HUGE_OUT"))
    assert "HEAD_OK_" in big_out and "_TAIL_SECRET" in big_out
    assert "/challenge/workspace/.tool_outputs/bash_" in big_out
    assert any(k.startswith("/challenge/workspace/.tool_outputs/bash_") for k in fs.files)

    paged = asyncio.run(do_read_file(fs, "/challenge/workspace/exp.py", start_line=2, end_line=3))
    assert "2: beta" in paged and "3: gamma" in paged and "1: alpha" not in paged

    patched = asyncio.run(do_patch_file(fs, "/challenge/workspace/exp.py", "beta", "BETA_PATCHED"))
    assert "Patched" in patched
    assert "BETA_PATCHED" in fs.files["/challenge/workspace/exp.py"]

    assert "started" in asyncio.run(do_pty_start(fs, "gdb1", "gdb ./app"))
    assert "breakpoint hit" in asyncio.run(do_pty_write(fs, "gdb1", "c"))
    assert "breakpoint hit" in asyncio.run(do_pty_read(fs, "gdb1"))
    assert "closed" in asyncio.run(do_pty_close(fs, "gdb1"))
    assert "PTY error" in asyncio.run(do_pty_start(fs, "bad;rm -rf /", "bash"))

    # 3. UnifiedSolver end-to-end execution with finish_attempt + structured solver_events JSONL
    call_n = 0

    def _mock_solver_llm(request: httpx.Request) -> httpx.Response:
        nonlocal call_n
        call_n += 1
        if call_n == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "Load reverse playbook and check workspace.",
                                "tool_calls": [
                                    {
                                        "id": "call_skill_1",
                                        "type": "function",
                                        "function": {"name": "load_ctf_skill", "arguments": json.dumps({"domain": "reverse"})},
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {"prompt_tokens": 500, "prompt_cache_hit_tokens": 400, "completion_tokens": 40, "total_tokens": 540},
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Found verified candidate.",
                            "tool_calls": [
                                {
                                    "id": "call_fin_1",
                                    "type": "function",
                                    "function": {
                                        "name": "finish_attempt",
                                        "arguments": json.dumps(
                                            {
                                                "outcome": "candidate_found",
                                                "flag": "CTF{unified_runtime_ok}",
                                                "method": "static analysis",
                                                "evidence": ["matched checker"],
                                            }
                                        ),
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 600, "prompt_cache_hit_tokens": 500, "completion_tokens": 50, "total_tokens": 650},
            },
        )

    ct = CostTracker()
    solver = UnifiedSolver(
        model_spec="deepseek/deepseek-chat",
        challenge_dir=str(ch_dir),
        meta=ChallengeMeta(name="demo-rev", category="reverse"),
        platform=SimpleNamespace(),
        cost_tracker=ct,
        settings=settings,
        sandbox=fs,  # type: ignore[arg-type]
        owns_sandbox=False,
        brain_override=BrainConfig(
            provider="deepseek",
            protocol="openai_compat",
            base_url="https://mock.local/v1",
            model="deepseek-chat",
            api_key="sk-test",
        ),
        transport=httpx.MockTransport(_mock_solver_llm),
    )
    res = asyncio.run(solver.run_until_done_or_gave_up())
    asyncio.run(solver.stop())
    assert res.status == CANDIDATE_FOUND
    assert res.flag == "CTF{unified_runtime_ok}"
    assert res.step_count == 2
    ev_file = tmp_path / ".runtime" / "solver_events" / "run_unified_test.jsonl"
    assert ev_file.is_file()
    assert "solver_finish" in ev_file.read_text(encoding="utf-8")


def test_task_board_hooks_and_anthropic_cache_control(tmp_path: Path) -> None:
    """Phase 2 & 3: Competition board API & context injection, deterministic Hooks, and Anthropic prompt caching."""
    import asyncio

    from backend.web.chat_agent import CtfOperatorChatAgent
    from backend.web.hooks import CoordinatorHooks
    from backend.web.job_manager import SolveJobManager
    from backend.web.llm_brain import BrainConfig, LLMBrainClient, save_brain_config

    ws = _make_workspace(tmp_path)
    store = WebUIStore(ws / ".runtime" / "web_ui.sqlite3")
    save_brain_config(
        store,
        {
            "provider": "deepseek",
            "protocol": "openai_compat",
            "base_url": "https://mock.local/v1",
            "model": "deepseek-chat",
            "api_key": "sk-test",
        },
    )
    jm = SolveJobManager(store=store, repo_root=ws)

    # 1. Competition Board REST API + structured solver endpoint
    app = create_app(store=store, repo_root=ws, allow_local_exec=True)
    with TestClient(app) as client:
        thr_resp = client.post("/api/chat/threads", json={"title": "Board Test"})
        tid = thr_resp.json()["id"]
        up = client.post(
            f"/api/chat/threads/{tid}/board",
            json={
                "challenge_name": "c01-web",
                "category": "web",
                "status": "solving",
                "endpoint": "http://10.0.0.1:8080",
                "solver_run_id": "run_abc123",
                "notes": "checking auth",
            },
        )
        assert up.status_code == 200
        assert len(up.json()["items"]) == 1
        got = client.get(f"/api/chat/threads/{tid}/board").json()
        assert got["items"][0]["challenge_name"] == "c01-web"

        # Seed a structured solver event file and read via /api/jobs/{run_id}/structured
        ev_dir = ws / ".runtime" / "solver_events"
        ev_dir.mkdir(parents=True, exist_ok=True)
        (ev_dir / "run_abc123.jsonl").write_text(
            json.dumps({"event": "tool_end", "model": "deepseek-chat", "data": {"step": 1, "name": "bash"}}) + "\n",
            encoding="utf-8",
        )
        st = client.get("/api/jobs/run_abc123/structured").json()
        assert len(st["events"]) == 1 and st["events"][0]["data"]["name"] == "bash"

        # Fork copies competition board items
        fk = store.fork_chat_thread(source_thread_id=tid, new_thread_id="thr_board_fork")
        assert fk is not None
        assert len(store.list_board_items("thr_board_fork")) == 1

        # Delete board item
        dl = client.delete(f"/api/chat/threads/{tid}/board/c01-web").json()
        assert dl["ok"] is True and dl["items"] == []

    # 2. Deterministic Hooks: block .env dump, block duplicate rejected flag, auto-capture real candidate flag
    thr2 = store.create_chat_thread(thread_id="thr_hooks_test", title="Hooks", agent_id="ctco")
    hooks = CoordinatorHooks(store=store, job_manager=jm, thread_id=thr2["id"], enable_auto_rag=False)
    ok_env, reason_env, _ = asyncio.run(hooks.pre_tool_use("run_shell", {"command": "cat .env"}))
    assert ok_env is False and "安全护栏拦截" in (reason_env or "")

    hooks.record_rejected_flag("flag{already_wrong_99}")
    ok_dup, reason_dup, _ = asyncio.run(
        hooks.pre_tool_use(
            "http_request",
            {"url": "https://ctf.local/submit", "json_body": {"flag": "flag{already_wrong_99}"}},
        )
    )
    assert ok_dup is False and "重复提交护栏拦截" in (reason_dup or "")

    post_out, found_flags = asyncio.run(
        hooks.post_tool_use(
            "http_request",
            {"url": "https://ctf.local/api"},
            {"ok": True},
            "ignore flag{test} but real one is flag{real_candidate_2026}",
            False,
        )
    )
    assert found_flags == ["flag{real_candidate_2026}"]
    assert "自动捕获候选 Flag" in post_out

    # 3. Runtime context includes <competition_board> when items exist
    store.upsert_board_item(thread_id=thr2["id"], challenge_name="c09-pwn", status="solving", endpoint="nc 1.2.3.4 9999")
    op = CtfOperatorChatAgent(store=store, job_manager=jm, repo_root=ws)
    from backend.web.runtime_settings import load_runtime_settings

    ctx_block = op._build_runtime_context_block(None, load_runtime_settings(store), thread_id=thr2["id"])
    assert "<competition_board>" in ctx_block and "c09-pwn" in ctx_block

    # 4. Anthropic explicit cache_control breakpoints + cache_hit_pct telemetry
    ant_seen: list[dict] = []

    def _mock_anthropic(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        ant_seen.append(body)
        return httpx.Response(
            200,
            json={
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 1000,
                    "cache_read_input_tokens": 800,
                    "cache_creation_input_tokens": 100,
                    "output_tokens": 50,
                },
            },
        )

    ant_client = LLMBrainClient(
        BrainConfig(
            provider="anthropic",
            protocol="anthropic",
            base_url="https://mock.anthropic.local/v1",
            model="claude-sonnet-4-20250514",
            api_key="sk-ant-test",
        ),
        transport=httpx.MockTransport(_mock_anthropic),
    )
    ant_resp = asyncio.run(
        ant_client.complete(
            system_prompt="Static sys prompt",
            messages=[
                {"role": "user", "content": "turn 1"},
                {"role": "assistant", "content": "reply 1"},
                {"role": "user", "content": "turn 2"},
            ],
            tools=[{"name": "demo_tool", "description": "demo", "parameters": {"type": "object", "properties": {}}}],
        )
    )
    assert ant_resp.raw_error is None
    # Anthropic total prompt tokens = input_tokens(1000) + cache_read(800) + cache_creation(100) = 1900 -> 800/1900 = 42.1%
    assert ant_resp.usage["prompt_tokens"] == 1900
    assert ant_resp.usage["cache_hit_pct"] == 42.1
    assert ant_resp.usage["cached_prompt_tokens"] == 800
    assert ant_seen[0]["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert ant_seen[0]["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert ant_seen[0]["messages"][-2]["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_isolated_unified_solver_import_and_board_job_autosync(tmp_path: Path) -> None:
    """Ensure fresh CLI subprocess has zero circular imports and Board auto-syncs with finished SolveJobs."""
    import subprocess
    import sys

    # 1. Fresh Python subprocess import check (catches backend.runtime <-> backend.web.__init__ cycles)
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from backend.agents.unified_solver import UnifiedSolver; "
                "from backend.agents.ctco_coordinator import run_ctco_coordinator; "
                "from backend.web import create_app; "
                "print('SUBPROCESS_IMPORT_OK')"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"Circular import failed:\n{proc.stderr}"
    assert "SUBPROCESS_IMPORT_OK" in proc.stdout

    # 2. Board auto-reconciles stale 'solving' rows when linked SolveJob finishes or fails
    ws = _make_workspace(tmp_path)
    store = WebUIStore(ws / ".runtime" / "web_ui.sqlite3")
    app = create_app(store=store, repo_root=ws, allow_local_exec=True)
    with TestClient(app) as client:
        tid = client.post("/api/chat/threads", json={"title": "Sync Test"}).json()["id"]
        # Seed a finished failed job and a solving board row referencing it
        store.upsert_solve_job(
            {
                "run_id": "run_failed_01",
                "mode": "single",
                "challenge": "challenges/c-09",
                "platform": "local",
                "status": "failed",
                "exit_code": 1,
                "summary": {"fatal_error": "Fatal: boom"},
            }
        )
        store.upsert_board_item(
            thread_id=tid,
            challenge_name="c-09",
            status="solving",
            solver_run_id="run_failed_01",
            notes="Tomcat, 求解器运行中",
        )
        got = client.get(f"/api/chat/threads/{tid}/board").json()["items"]
        assert len(got) == 1
        assert got[0]["status"] == "blocked"
        assert "求解器运行中" not in got[0]["notes"]
        assert got[0]["solver_job_status"] == "failed"
        assert got[0]["solver_job_running"] is False
        assert "Fatal: boom" in got[0]["solver_fatal_error"]

        # Flag detection promotes board row to 'candidate' with flag populated
        store.upsert_board_item(
            thread_id=tid,
            challenge_name="c-03",
            status="solving",
            solver_run_id="run_flag_02",
            notes="求解器运行中",
        )
        affected = store.sync_board_for_solver_run(
            solver_run_id="run_flag_02",
            job_status="completed",
            flags_detected=["FLAG FOUND: flag{auto_synced_ok}"],
        )
        assert affected == [tid]
        items_after = {x["challenge_name"]: x for x in store.list_board_items(tid)}
        assert items_after["c-03"]["status"] == "candidate"
        assert "flag{auto_synced_ok}" in items_after["c-03"]["candidate_flag"]

        # 3. Deleting a thread cascades to delete linked solve jobs, log files, structured events, and transcripts
        (ws / "logs").mkdir(parents=True, exist_ok=True)
        (ws / ".runtime" / "solver_events").mkdir(parents=True, exist_ok=True)
        (ws / ".runtime" / "transcripts").mkdir(parents=True, exist_ok=True)
        store.upsert_solve_job(
            {
                "run_id": "run_owned_by_thr",
                "thread_id": tid,
                "mode": "single",
                "challenge": "challenges/c-01",
                "platform": "local",
                "status": "completed",
                "log_path": "logs/ui-job-run_owned_by_thr.log",
            }
        )
        store.upsert_solve_job(
            {
                "run_id": "run_other_thr",
                "thread_id": "other_thread_keep",
                "mode": "single",
                "challenge": "challenges/c-02",
                "platform": "local",
                "status": "stopped",
                "log_path": "logs/ui-job-run_other_thr.log",
            }
        )
        log_owned = ws / "logs" / "ui-job-run_owned_by_thr.log"
        ev_owned = ws / ".runtime" / "solver_events" / "run_owned_by_thr.jsonl"
        tr_owned = ws / ".runtime" / "transcripts" / f"{tid}.jsonl"
        log_other = ws / "logs" / "ui-job-run_other_thr.log"
        for p in (log_owned, ev_owned, tr_owned, log_other):
            p.write_text("demo\n", encoding="utf-8")

        del_thr = client.delete(f"/api/chat/threads/{tid}")
        assert del_thr.status_code == 200
        deleted_jobs = set(del_thr.json()["deleted_jobs"])
        assert {"run_owned_by_thr", "run_failed_01"} <= deleted_jobs
        assert not log_owned.exists()
        assert not ev_owned.exists()
        assert not tr_owned.exists()
        assert store.get_solve_job("run_owned_by_thr") is None
        # Unrelated thread's job remains intact until explicitly pruned
        assert store.get_solve_job("run_other_thr") is not None
        assert log_other.exists()

        # 4. DELETE /api/jobs prunes finished jobs & removes their logs
        pruned = client.delete("/api/jobs")
        assert pruned.status_code == 200
        assert "run_other_thr" in pruned.json()["deleted_run_ids"]
        assert store.get_solve_job("run_other_thr") is None
        assert not log_other.exists()


def test_subagent_auto_push_anti_duplication_and_verify_schema(tmp_path: Path) -> None:
    """Verify solver flag/finish auto-push into coordinator steer_queue, anti-dup pulse, and verify_candidate schema."""
    import asyncio
    from types import SimpleNamespace

    from backend.agents.unified_solver import _build_unified_solver_tool_schemas
    from backend.web.chat_agent import CtfOperatorChatAgent
    from backend.web.hooks import CoordinatorHooks
    from backend.web.job_manager import LiveSolveJob, SolveJobManager
    from backend.web.llm_brain import save_brain_config

    ws = _make_workspace(tmp_path)
    store = WebUIStore(ws / ".runtime" / "web_ui.sqlite3")
    save_brain_config(
        store,
        {
            "provider": "deepseek",
            "protocol": "openai_compat",
            "base_url": "https://mock.local/v1",
            "model": "deepseek-chat",
            "api_key": "sk-test",
        },
    )
    jm = SolveJobManager(store=store, repo_root=ws)

    # 1. LiveSolveJob deduplicates repeated flag formats & skips bare header lines
    seen_flags: list[str] = []
    live = LiveSolveJob(
        {"run_id": "run_live_flag", "thread_id": "thr_sync_1", "challenge": "challenges/c-03"},
        on_flag=lambda _j, fl: seen_flags.append(fl),
    )
    live.emit(
        "solver_event",
        {"event": "solver_finish", "data": {"status": "candidate_found", "flag": "flag{push_worked_99}"}},
    )
    live.emit(
        "log",
        {"line": "[18:16:07] INFO [c-03] Flag found by deepseek: flag{push_worked_99}"},
    )
    live.emit(
        "log",
        {"line": "FLAG LOCALLY VERIFIED (platform not confirmed):"},
    )
    assert live.flags_detected == ["flag{push_worked_99}"]
    assert seen_flags == ["flag{push_worked_99}"]

    # 1b. PreToolUse blocks shell Start-Sleep / sleep and redirects to wait_for_solve_jobs
    hooks_sleep = CoordinatorHooks(store=store, job_manager=jm, thread_id="thr_sync_1", enable_auto_rag=False)
    ok_sl, msg_sl, _ = asyncio.run(hooks_sleep.pre_tool_use("run_shell", {"command": "Start-Sleep -Seconds 90"}))
    assert ok_sl is False and "wait_for_solve_jobs" in (msg_sl or "")
    ok_sl2, msg_sl2, _ = asyncio.run(hooks_sleep.pre_tool_use("run_shell", {"command": "sleep 60"}))
    assert ok_sl2 is False and "wait_for_solve_jobs" in (msg_sl2 or "")

    # 2. CoordinatorHooks surfaces finished/flagged solver jobs immediately & fires anti-duplication pulse
    thr = store.create_chat_thread(thread_id="thr_sync_1", title="Synergy", agent_id="ctco")
    store.upsert_solve_job(
        {
            "run_id": "run_done_flag",
            "thread_id": thr["id"],
            "mode": "single",
            "challenge": "challenges/c-03-dify",
            "platform": "local",
            "status": "completed",
            "summary": {"flags_detected": ["FLAG CANDIDATE: flag{instant_surface_1}"]},
        }
    )
    hooks = CoordinatorHooks(store=store, job_manager=jm, thread_id=thr["id"], enable_auto_rag=False)
    out1, _ = asyncio.run(
        hooks.post_tool_use("run_shell", {"command": "echo hi"}, {"ok": True}, "hi", False)
    )
    assert "Hook · 子代理实时回报" in out1 and "flag{instant_surface_1}" in out1

    # Seed an active running job in memory and verify 5-step anti-duplication reminder
    active_job = LiveSolveJob(
        {"run_id": "run_active_09", "thread_id": thr["id"], "challenge": "challenges/c-09", "status": "running"}
    )
    jm._jobs["run_active_09"] = active_job
    store.upsert_solve_job(active_job.meta)
    pulse_hit = False
    for _ in range(5):
        out_p, _ = asyncio.run(
            hooks.post_tool_use("run_shell", {"command": "echo probe"}, {"ok": True}, "ok", False)
        )
        if "Hook · 调度防重复提醒" in out_p:
            pulse_hit = True
    assert pulse_hit is True

    # 3. System event injected into steer_queue turns into <subagent_notification> + assistant_note
    seen_reqs: list[dict] = []

    def _mock_steer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_reqs.append(body)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "已收到子代理通知并处理。"}, "finish_reason": "stop"}]},
        )

    op = CtfOperatorChatAgent(
        store=store,
        job_manager=jm,
        repo_root=ws,
        transport=httpx.MockTransport(_mock_steer),
    )
    sq: asyncio.Queue[dict] = asyncio.Queue()
    sq.put_nowait(
        {
            "id": "sys_1",
            "is_system_event": True,
            "event_kind": "flag_detected",
            "run_id": "run_done_flag",
            "content": "求解器 c-03-dify 已拿到 Flag flag{instant_surface_1}",
        }
    )
    evs: list[dict] = []

    async def _run_with_sys_steer() -> None:
        async for ev in op.run_turn_stream(
            thread_id=thr["id"],
            user_message="继续调度",
            steer_queue=sq,
            settings_override={"agent_mode": "standard", "approval_policy": "auto_safe"},
        ):
            evs.append(ev)

    asyncio.run(_run_with_sys_steer())
    assert any(
        ev["event"] == "assistant_note" and "子代理自动汇报" in str(ev["data"].get("text") or "")
        for ev in evs
    )
    assert any(
        "<subagent_notification>" in str(m.get("content") or "")
        for m in seen_reqs[0]["messages"]
    )

    # 4. UnifiedSolver verify_candidate tool schema documents exact 4-field observed data-flow JSON
    schemas = _build_unified_solver_tool_schemas(SimpleNamespace(platform=None, use_vision=False, analysis_gateway=None))  # type: ignore[arg-type]
    vc = next(s for s in schemas if s["name"] == "verify_candidate")
    desc_blob = vc["description"] + " " + json.dumps(vc["parameters"])
    for key in ("observed", "location", "source", "delivery"):
        assert key in desc_blob

    # 5. Stopping main chat thread cascades to stop active SolveJobs owned by that thread (non-blocking)
    stopped_calls: list[tuple[str, bool]] = []

    async def _fake_stop_job(rid: str, *, wait_exit: bool = True) -> dict:
        stopped_calls.append((rid, wait_exit))
        return {"ok": True, "run_id": rid, "status": "stopping"}

    jm.stop_job = _fake_stop_job  # type: ignore[method-assign]
    stopped = asyncio.run(jm.stop_thread_jobs(thr["id"]))
    assert "run_active_09" in stopped and ("run_active_09", False) in stopped_calls

    # 6. wait_for_jobs wakes up immediately (< 1s) when a solver event arrives instead of waiting 60s
    async def _test_reactive_wait() -> dict:
        async def _trigger_soon() -> None:
            await asyncio.sleep(0.05)
            jm._notify_job_event(
                "flag_detected",
                {"run_id": "run_active_09", "thread_id": thr["id"], "challenge": "challenges/c-09"},
            )

        t = asyncio.create_task(_trigger_soon())
        res = await jm.wait_for_jobs(thread_id=thr["id"], timeout_sec=30.0)
        await t
        return res

    wait_res = asyncio.run(_test_reactive_wait())
    assert wait_res["woken_by"] == "job_event"
    assert wait_res["elapsed_sec"] < 2.0


def test_non_blocking_stop_and_shell_cancel(tmp_path: Path) -> None:
    """Verify stop requests never block HTTP and active run_shell aborts immediately on cancel."""
    import asyncio
    import sys
    import time

    from backend.web.job_manager import LiveSolveJob, SolveJobManager
    from backend.web.store import WebUIStore
    from backend.web.tools import execute_shell_command

    store = WebUIStore(tmp_path / "webui.sqlite3")
    jm = SolveJobManager(store, repo_root=tmp_path)

    # 1. execute_shell_command cancels a long-running Python subprocess immediately when cancel_event fires
    async def _run_cancel_shell() -> tuple[dict, float]:
        ev = asyncio.Event()

        async def _cancel_soon() -> None:
            await asyncio.sleep(0.2)
            ev.set()

        t0 = time.monotonic()
        trigger = asyncio.create_task(_cancel_soon())
        cmd = f'& "{sys.executable}" -c "import time; time.sleep(20)"' if sys.platform == "win32" else f'"{sys.executable}" -c "import time; time.sleep(20)"'
        res = await execute_shell_command(store, tmp_path, {"command": cmd, "timeout_sec": 30}, cancel_event=ev)
        await trigger
        return res, time.monotonic() - t0

    shell_res, elapsed_shell = asyncio.run(_run_cancel_shell())
    assert shell_res["cancelled"] is True
    assert shell_res["exit_code"] == -1
    assert elapsed_shell < 5.0

    # 2. stop_job(wait_exit=False) returns immediately without blocking on subprocess exit
    async def _run_nonblocking_stop_job() -> tuple[dict, float]:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(20)",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        live = LiveSolveJob(
            {
                "run_id": "run_nb_stop",
                "mode": "single",
                "status": "running",
                "thread_id": "thr_nb",
                "challenge": "challenges/demo",
            }
        )
        live.process = proc
        jm._jobs["run_nb_stop"] = live
        t0 = time.monotonic()
        res = await jm.stop_job("run_nb_stop", wait_exit=False)
        elapsed = time.monotonic() - t0
        # Give detached killer a moment to clean up the subprocess cleanly before event loop closes
        await asyncio.sleep(0.6)
        if proc.returncode is None:
            await jm._force_kill_tree(proc)
        return res, elapsed

    stop_res, elapsed_stop = asyncio.run(_run_nonblocking_stop_job())
    assert stop_res["ok"] is True
    assert stop_res["status"] == "stopping"
    assert elapsed_stop < 0.5


def test_audit_hardening_guidance_modes_and_doctor(tmp_path: Path) -> None:
    """Verify full-stack audit fixes: guidance inbox, solver alerts, zero-tool agents, Gemini schema, doctor, and modes."""
    import asyncio
    from types import SimpleNamespace

    from starlette.testclient import TestClient

    from backend.agents.unified_solver import UnifiedSolver
    from backend.prompts import ChallengeMeta
    from backend.web.agent_registry import validate_and_save_agent
    from backend.web.app import create_app
    from backend.web.job_manager import LiveSolveJob, SolveJobManager
    from backend.web.llm_brain import (
        BrainConfig,
        LLMBrainClient,
        _sanitize_gemini_schema,
        estimate_cost_usd,
        get_context_window,
        save_brain_config,
    )
    from backend.web.store import WebUIStore

    # 1. Gemini schema sanitization strips additionalProperties & empty required
    cleaned_schema = _sanitize_gemini_schema(
        {
            "type": "object",
            "properties": {"q": {"type": "string", "default": "a"}},
            "required": ["q"],
            "additionalProperties": False,
        }
    )
    assert "additionalProperties" not in cleaned_schema
    assert "default" not in cleaned_schema["properties"]["q"]

    # 2. Longest-key context window & pricing lookup (gpt-5.4-mini != gpt-5.4)
    assert get_context_window("gpt-5.4-mini") == 400000
    assert get_context_window("gpt-5.4") == 1000000
    assert estimate_cost_usd("gpt-4o-mini", 1_000_000, 0) < estimate_cost_usd("gpt-4o", 1_000_000, 0)

    # 3. Anthropic usage total prompt tokens sums input + cache_read + cache_creation
    ant_client = LLMBrainClient(
        BrainConfig(provider="anthropic", protocol="anthropic", base_url="https://api.anthropic.com/v1", model="claude-sonnet-4-20250514", api_key="k")
    )
    ant_usage = ant_client._finalize_usage(
        {"input_tokens": 100, "cache_read_input_tokens": 9000, "cache_creation_input_tokens": 900, "output_tokens": 200},
        "sys",
        [],
        "ok",
        "",
    )
    assert ant_usage["prompt_tokens"] == 10000
    assert ant_usage["cache_hit_pct"] == 90.0

    # 4. Zero-tool custom agent saves [] without re-enabling dangerous tools; masked key does not overwrite secret
    store = WebUIStore(tmp_path / "webui.sqlite3")
    saved_zero = validate_and_save_agent(
        store,
        {
            "id": "chat-only",
            "name": "Chat Only",
            "tool_groups": [],
            "api_key_override": "sk-real-secret-12345",
        },
    )
    assert saved_zero["tool_groups"] == []
    saved_again = validate_and_save_agent(
        store,
        {
            "id": "chat-only",
            "name": "Chat Only",
            "tool_groups": [],
            "api_key_override": "sk-r••••2345",
        },
    )
    assert saved_again["api_key_override"] == "sk-real-secret-12345"

    # 5. Switching brain provider clears previous provider's saved API key instead of leaking it
    save_brain_config(
        store,
        {"provider": "deepseek", "protocol": "openai_compat", "base_url": "https://api.deepseek.com/v1", "api_key": "sk-ds-secret"},
    )
    switched = save_brain_config(
        store,
        {"provider": "anthropic", "protocol": "anthropic", "base_url": "https://api.anthropic.com/v1", "model": "claude-sonnet-4-20250514"},
    )
    assert switched.api_key == ""

    # 6. Mid-run Coordinator -> Solver guidance inbox & arbitrary flag prefix detection
    jm = SolveJobManager(store, repo_root=tmp_path)
    alerts_seen: list[dict] = []
    jm.set_job_event_callback(lambda kind, payload: alerts_seen.append({"kind": kind, **payload}))
    live = LiveSolveJob(
        {"run_id": "run_guide_1", "mode": "single", "status": "running", "thread_id": "thr_g", "challenge": "challenges/web1"},
        on_flag=lambda j, fl: jm._notify_job_event("flag_detected", {"run_id": j.run_id, "latest_flag": fl}),
        on_alert=lambda j, al: jm._notify_job_event("solver_alert", {"run_id": j.run_id, "alert": al}),
    )
    jm._jobs["run_guide_1"] = live
    live.emit("solver_event", {"event": "flag_confirmed", "data": {"flag": "CISCN{non_standard_prefix_ok}"}})
    assert "CISCN{non_standard_prefix_ok}" in live.flags_detected
    g_res = jm.send_solver_guidance("run_guide_1", "优先测 /api/import XXE", sender="coordinator")
    assert g_res["ok"] is True

    # Verify UnifiedSolver reads guidance inbox cleanly
    ch_dir = tmp_path / "challenges" / "web1"
    ch_dir.mkdir(parents=True)
    (ch_dir / "metadata.yml").write_text("name: web1\ncategory: web\nconnection_info: http://127.0.0.1:80\n", encoding="utf-8")
    solver = UnifiedSolver(
        model_spec="deepseek/deepseek-chat",
        challenge_dir=str(ch_dir),
        meta=ChallengeMeta(name="web1", category="web", connection_info="http://127.0.0.1:80"),
        settings=SimpleNamespace(challenge_run_id="run_guide_1", sandbox_image="ctf-sandbox"),  # type: ignore[arg-type]
        platform=SimpleNamespace(),  # type: ignore[arg-type]
        cost_tracker=SimpleNamespace(),  # type: ignore[arg-type]
        sandbox=SimpleNamespace(),  # type: ignore[arg-type]
    )
    solver._guidance_inbox_path = tmp_path / ".runtime" / "solver_guidance" / "run_guide_1.jsonl"
    drained = solver._drain_coordinator_guidance()
    assert len(drained) == 1 and "XXE" in drained[0]["message"]
    assert solver._drain_coordinator_guidance() == []

    # 7. Forking a thread does NOT transfer ownership of parent thread's solve_jobs
    parent_thr = store.create_chat_thread(thread_id="thr_parent", title="Parent")
    store.upsert_solve_job(
        {"run_id": "run_parent_owned", "thread_id": parent_thr["id"], "mode": "single", "challenge": "challenges/web1", "status": "running"}
    )
    store.upsert_board_item(thread_id=parent_thr["id"], challenge_name="web1", status="solving", solver_run_id="run_parent_owned")
    forked = store.fork_chat_thread(source_thread_id=parent_thr["id"], new_thread_id="thr_forked")
    assert forked is not None
    assert "run_parent_owned" not in store.list_thread_linked_run_ids(forked["id"])

    # 8. Zero-token /api/doctor endpoint & new 3 collaboration modes
    app = create_app(repo_root=tmp_path, store=store)
    with TestClient(app) as client:
        doc = client.get("/api/doctor")
        assert doc.status_code == 200
        djson = doc.json()
        assert djson["token_cost"] == 0
        assert len(djson["checks"]) >= 5

        s_resp = client.put("/api/settings", json={"agent_mode": "swarm_race", "auto_escalate_stall_steps": 25})
        assert s_resp.status_code == 200
        assert s_resp.json()["settings"]["agent_mode"] == "swarm_race"
        assert s_resp.json()["settings"]["auto_escalate_stall_steps"] == 25

        # Invalid settings return 400 (not 500)
        bad_s = client.put("/api/settings", json={"max_steps_standard": 1})
        assert bad_s.status_code == 400
        # Knowledge search always returns dict with `results` list
        ks = client.get("/api/knowledge/search?q=sql")
        assert ks.status_code == 200 and isinstance(ks.json().get("results"), list)
        # Ensure asyncio is referenced cleanly
        assert asyncio is not None













