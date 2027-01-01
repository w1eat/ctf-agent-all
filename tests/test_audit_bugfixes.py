"""Regression tests for audited CTCO security, protocol, and multi-agent isolation fixes."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
from starlette.testclient import TestClient

from backend.agents.unified_solver import UnifiedSolver
from backend.config import Settings
from backend.cost_tracker import CostTracker
from backend.model_usage import usage_accounting
from backend.models import resolve_model
from backend.prompts import ChallengeMeta
from backend.web.app import create_app
from backend.web.chat_agent import ApprovalBroker, CtfOperatorChatAgent
from backend.web.job_manager import LiveSolveJob, SolveJobManager
from backend.web.llm_brain import BrainConfig, LLMBrainClient, save_brain_config
from backend.web.store import WebUIStore
from backend.writeup_writer import write_solution_sections


def _seed_workspace(tmp_path: Path) -> Path:
    ch = tmp_path / "challenges" / "demo-web"
    ch.mkdir(parents=True, exist_ok=True)
    (ch / "metadata.yml").write_text(
        "version: beta2\nplatform: local\nname: demo-web\ncategory: web\nstate: ready\nconnection_info: http://127.0.0.1:8080\n",
        encoding="utf-8",
    )
    return tmp_path


def test_delegate_to_agent_enforces_approval_broker_and_accumulates_usage(tmp_path: Path) -> None:
    ws = _seed_workspace(tmp_path)
    store = WebUIStore(ws / ".runtime" / "web_ui.sqlite3")
    save_brain_config(
        store,
        {
            "provider": "openai",
            "protocol": "openai_compat",
            "base_url": "http://mock.local/v1",
            "model": "gpt-4o",
            "api_key": "sk-test-key",
        },
    )
    jm = SolveJobManager(store=store, repo_root=ws)

    step_counter = {"n": 0}

    def _mock_delegate_flow(request: httpx.Request) -> httpx.Response:
        step_counter["n"] += 1
        n = step_counter["n"]
        body = json.loads(request.content.decode("utf-8"))
        msgs = body.get("messages") or []
        is_subagent = any("<delegated_task>" in str(m.get("content") or "") for m in msgs if m.get("role") == "user")
        if not is_subagent:
            has_delegate_result = any(m.get("role") == "tool" and m.get("name") == "delegate_to_agent" for m in msgs)
            if not has_delegate_result:
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "finish_reason": "tool_calls",
                                "message": {
                                    "role": "assistant",
                                    "content": "委派子代理执行检查。",
                                    "tool_calls": [
                                        {
                                            "id": "call_parent_del",
                                            "type": "function",
                                            "function": {
                                                "name": "delegate_to_agent",
                                                "arguments": json.dumps({"agent_id": "codex", "task": "尝试运行受限命令"}),
                                            },
                                        }
                                    ],
                                },
                            }
                        ],
                        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
                    },
                )
            return httpx.Response(
                200,
                json={
                    "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "父代理收到子代理结果。"}}],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 15, "total_tokens": 135},
                },
            )

        # Subagent turn
        has_shell_result = any(m.get("role") == "tool" and m.get("name") == "run_shell" for m in msgs)
        if not has_shell_result:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": f"call_sub_shell_{n}",
                                        "type": "function",
                                        "function": {
                                            "name": "run_shell",
                                            "arguments": json.dumps({"command": "echo SUBAGENT_RAN_OK"}),
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 80, "completion_tokens": 25, "total_tokens": 105},
                },
            )
        last_tool = [m for m in msgs if m.get("role") == "tool"][-1]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": f"子代理观察到: {last_tool['content'][:200]}"},
                    }
                ],
                "usage": {"prompt_tokens": 90, "completion_tokens": 15, "total_tokens": 105},
            },
        )

    op = CtfOperatorChatAgent(
        store=store,
        job_manager=jm,
        repo_root=ws,
        transport=httpx.MockTransport(_mock_delegate_flow),
    )

    # Case A: Headless turn without ApprovalBroker under confirm_launch MUST fail-closed (never execute run_shell!)
    thr_headless = store.create_chat_thread(thread_id="thr_del_headless", title="Headless Deny")
    headless_events: list[dict] = []

    async def _run_headless() -> None:
        async for ev in op.run_turn_stream(
            thread_id=thr_headless["id"],
            user_message="测试无审批通道委派",
            approval_broker=None,
            settings_override={"approval_policy": "confirm_launch"},
        ):
            headless_events.append(ev)

    asyncio.run(_run_headless())
    del_end = [
        ev["data"]
        for ev in headless_events
        if ev["event"] == "tool_end" and ev["data"].get("name") == "delegate_to_agent"
    ]
    assert len(del_end) == 1
    assert "denied_by_user" in json.dumps(del_end[0], ensure_ascii=False) or "不得越权执行" in json.dumps(
        del_end[0], ensure_ascii=False
    )
    assert "SUBAGENT_RAN_OK" not in json.dumps(del_end[0], ensure_ascii=False)

    # Case B: Interactive ApprovalBroker emits approval_required SSE for subagent's gated tool & accumulates subagent usage
    thr_interactive = store.create_chat_thread(thread_id="thr_del_apr", title="Interactive Approve")
    broker = ApprovalBroker()
    seen_apr: list[dict] = []
    final_asst: dict = {}

    async def _run_interactive() -> None:
        nonlocal final_asst
        async for ev in op.run_turn_stream(
            thread_id=thr_interactive["id"],
            user_message="测试交互式子代理审批",
            approval_broker=broker,
            settings_override={"approval_policy": "confirm_launch"},
        ):
            if ev["event"] == "approval_required":
                seen_apr.append(ev["data"])
                broker.resolve(approval_id=ev["data"]["approval_id"], decision="allow_once")
            elif ev["event"] == "assistant_message":
                final_asst = ev["data"]

    asyncio.run(_run_interactive())
    assert len(seen_apr) == 1
    assert seen_apr[0]["tool_name"] == "run_shell"
    # Parent (100+20 + 120+15 = 255) + Subagent (80+25 + 90+15 = 210) => total_tokens == 465
    usage = final_asst["metadata"]["usage"]
    assert usage["total_tokens"] == 465
    assert usage["prompt_tokens"] == 390
    assert usage["completion_tokens"] == 75


def test_doctor_sandbox_fields_and_health_version(tmp_path: Path, monkeypatch) -> None:
    import backend.web.app as web_app_mod

    ws = _seed_workspace(tmp_path)
    store = WebUIStore(ws / ".runtime" / "web_ui.sqlite3")

    monkeypatch.setattr(
        web_app_mod,
        "inspect_sandbox_status",
        lambda _root, _img: {
            "docker_cli": True,
            "engine_running": True,
            "engine_version": "27.5.1",
            "image_name": "ctf-sandbox",
            "image_present": True,
            "image_size_gib": 4.12,
            "error": "",
            "last_report": None,
        },
    )
    app = create_app(store=store, repo_root=ws)
    with TestClient(app) as client:
        h = client.get("/api/health").json()
        assert h["version"] == "4.1.0"

        doc = client.get("/api/doctor").json()
        sb_check = next(c for c in doc["checks"] if c["id"] == "sandbox")
        assert sb_check["ok"] is True
        assert "ctf-sandbox" in sb_check["detail"]
        assert "4.12 GiB" in sb_check["detail"]

        # Verify canonical 3-mode persistence and legacy team/parallel convergence via PUT /api/settings
        for req_mode, expected_mode in (
            ("auto", "auto"),
            ("swarm_race", "swarm_race"),
            ("plan", "plan"),
            ("team", "auto"),
            ("parallel", "plan"),
        ):
            sr = client.put("/api/settings", json={"agent_mode": req_mode})
            assert sr.status_code == 200
            assert sr.json()["settings"]["agent_mode"] == expected_mode
            assert client.get("/api/settings").json()["settings"]["agent_mode"] == expected_mode


def test_writeup_writer_anthropic_ollama_and_openai_default_url() -> None:
    # 1. resolve_model supports openai without explicit BASE_URL and ollama with local default
    m_openai = cast(Any, resolve_model("openai/gpt-4o", Settings(_env_file=None, openai_api_key="sk-test")))
    assert "api.openai.com" in str(m_openai.client.base_url)
    m_ollama = cast(Any, resolve_model("ollama/qwen2.5-coder:14b", Settings(_env_file=None)))
    assert "11434" in str(m_ollama.client.base_url)

    # 2. write_solution_sections supports anthropic/* and ollama/* and records usage into CostTracker
    valid_payload = {
        "principle": "测试 SSTI 模板注入漏洞成因。",
        "steps": ["通过参数注入读取配置并获取 Flag。"],
        "exp_usage": "运行 `python3 exp.py` 复现。",
        "limitations": "仅本地环境验证。",
        "environment": ["Python 3"],
        "detailed_steps": [
            {
                "title": "验证注入点",
                "explanation": "发送模板表达式观察回显。",
                "expected_result": "返回计算结果 49。",
                "evidence_ids": [],
                "artifact_ids": [],
            }
        ],
    }

    def _mock_anthropic(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/messages")
        return httpx.Response(
            200,
            json={
                "content": [{"type": "text", "text": "```json\n" + json.dumps(valid_payload, ensure_ascii=False) + "\n```"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 210, "output_tokens": 95},
            },
        )

    def _mock_ollama(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/chat/completions")
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(valid_payload, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 180, "completion_tokens": 85, "total_tokens": 265},
            },
        )

    s_ant = Settings(_env_file=None, anthropic_api_key="sk-ant-test")
    object.__setattr__(s_ant, "_http_transport", httpx.MockTransport(_mock_anthropic))
    tracker = CostTracker()
    with usage_accounting(tracker, "writeup:demo-ant"):
        out_ant = asyncio.run(write_solution_sections(s_ant, "anthropic/claude-sonnet-4-20250514", {"challenge": {"name": "demo"}}))
    assert "SSTI" in out_ant["principle"]
    assert tracker.by_agent["writeup:demo-ant"].usage.input_tokens == 210
    assert tracker.by_agent["writeup:demo-ant"].category == "writeup"

    s_oll = Settings(_env_file=None)
    object.__setattr__(s_oll, "_http_transport", httpx.MockTransport(_mock_ollama))
    with usage_accounting(tracker, "writeup:demo-oll"):
        out_oll = asyncio.run(write_solution_sections(s_oll, "ollama/qwen2.5-coder:14b", {"challenge": {"name": "demo"}}))
    assert len(out_oll["steps"]) == 1
    assert tracker.by_agent["writeup:demo-oll"].usage.input_tokens == 180


def test_solver_guidance_scoping_and_coordinator_event_attribution(tmp_path: Path) -> None:
    store = WebUIStore(tmp_path / ".runtime" / "web_ui.sqlite3")
    jm = SolveJobManager(store, repo_root=tmp_path)
    events_captured: list[dict] = []
    jm.set_job_event_callback(lambda kind, payload: events_captured.append({"kind": kind, **payload}))

    live = LiveSolveJob(
        {"run_id": "run_multi_1", "mode": "coordinator", "status": "running", "thread_id": "thr_m", "challenge": ""},
        on_flag=lambda j, fl: jm._notify_job_event(
            "flag_detected", {"run_id": j.run_id, "challenge": j.latest_flag_challenge, "latest_flag": fl}
        ),
        on_alert=lambda j, al: jm._notify_job_event(
            "solver_alert", {"run_id": j.run_id, "challenge": al.get("challenge", ""), "alert": al}
        ),
    )
    jm._jobs["run_multi_1"] = live

    # Coordinator-mode solver_alert & flag_confirmed preserve per-event challenge & agent attribution
    live.emit(
        "solver_event",
        {
            "challenge": "pwn-heap",
            "agent": "deepseek/deepseek-reasoner#1",
            "model": "deepseek-reasoner",
            "event": "solver_alert",
            "data": {"kind": "loop_warning", "detail": "gdb timeout"},
        },
    )
    live.emit(
        "solver_event",
        {
            "challenge": "pwn-heap",
            "agent": "deepseek/deepseek-reasoner#1",
            "event": "flag_confirmed",
            "data": {"flag": "FLAG{scoped_attr_ok}"},
        },
    )
    assert events_captured[0]["challenge"] == "pwn-heap"
    assert events_captured[0]["alert"]["agent"] == "deepseek/deepseek-reasoner#1"
    assert events_captured[1]["challenge"] == "pwn-heap"

    # Build 3 solvers sharing the same run_id (2 Swarm Race siblings on web1 + 1 solver on pwn-heap)
    def _mk_solver(ch_name: str, spec: str, agent_id: str, role: str = "") -> UnifiedSolver:
        cdir = tmp_path / "challenges" / ch_name
        cdir.mkdir(parents=True, exist_ok=True)
        s = UnifiedSolver(
            model_spec=spec,
            challenge_dir=str(cdir),
            meta=ChallengeMeta(name=ch_name, category="web"),
            settings=cast(Any, SimpleNamespace(challenge_run_id="run_multi_1", sandbox_image="ctf-sandbox")),
            platform=cast(Any, SimpleNamespace()),
            cost_tracker=cast(Any, SimpleNamespace()),
            sandbox=cast(Any, SimpleNamespace()),
        )
        s.agent_id = agent_id
        s.role = role
        s._guidance_inbox_path = tmp_path / ".runtime" / "solver_guidance" / "run_multi_1.jsonl"
        return s

    s_web_a = _mk_solver("web1", "deepseek/deepseek-chat", "deepseek/deepseek-chat#1", "strategy")
    s_web_b = _mk_solver("web1", "openai/gpt-5.4", "openai/gpt-5.4#2", "verification")
    s_pwn = _mk_solver("pwn-heap", "deepseek/deepseek-reasoner", "deepseek/deepseek-reasoner#1")
    try:
        jm.send_solver_guidance("run_multi_1", "只给 gpt-5.4 测 SSTI", challenge="web1", target_agent="openai/gpt-5.4#2")
        jm.send_solver_guidance("run_multi_1", "只给 pwn-heap 测 tcache", challenge="pwn-heap")
        jm.send_solver_guidance("run_multi_1", "全局广播：靶机已重置")

        g_a = [x["message"] for x in s_web_a._drain_coordinator_guidance()]
        g_b = [x["message"] for x in s_web_b._drain_coordinator_guidance()]
        g_pwn = [x["message"] for x in s_pwn._drain_coordinator_guidance()]

        assert g_a == ["全局广播：靶机已重置"]
        assert g_b == ["只给 gpt-5.4 测 SSTI", "全局广播：靶机已重置"]
        assert g_pwn == ["只给 pwn-heap 测 tcache", "全局广播：靶机已重置"]
    finally:
        for sv in (s_web_a, s_web_b, s_pwn):
            sv.tracer.close()
            Path(sv.tracer.path).unlink(missing_ok=True)


def test_llm_brain_forwards_reasoning_effort_with_relay_400_fallback() -> None:
    seen_bodies: list[dict] = []

    def _mock_relay(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        if "reasoning_effort" in body:
            return httpx.Response(400, json={"error": {"message": "Unrecognized request argument: reasoning_effort"}})
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            },
        )

    cfg = BrainConfig(
        provider="openai",
        protocol="openai_compat",
        base_url="http://relay.local/v1",
        model="gpt-5.4",
        api_key="sk-relay",
    )
    client = LLMBrainClient(cfg, transport=httpx.MockTransport(_mock_relay))
    res = asyncio.run(
        client.complete(
            system_prompt="sys",
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            reasoning_effort="max",
        )
    )
    assert not res.raw_error
    assert res.content == "ok"
    assert seen_bodies[0].get("reasoning_effort") == "high"
    assert "reasoning_effort" not in seen_bodies[1]
    # Ensure os.environ was never polluted
    assert "sk-relay" not in os.environ.values()


def test_web_origin_csrf_guard_and_optional_ui_token_auth(tmp_path: Path) -> None:
    ws = _seed_workspace(tmp_path)
    store = WebUIStore(ws / ".runtime" / "web_ui.sqlite3")

    # 1. Default open-local mode: blocks cross-origin & cross-site writes, allows same-origin & Vite dev origin
    app_open = create_app(store=store, repo_root=ws, ui_token="")
    with TestClient(app_open) as client:
        assert client.get("/api/health").json()["auth_enabled"] is False

        r_evil_origin = client.post(
            "/api/memories",
            json={"content": "csrf", "category": "note"},
            headers={"Origin": "http://evil-ctf-target.example:8080"},
        )
        assert r_evil_origin.status_code == 403

        r_cross_site = client.post(
            "/api/memories",
            json={"content": "csrf2", "category": "note"},
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert r_cross_site.status_code == 403

        r_same_origin = client.post(
            "/api/memories",
            json={"content": "ok-same", "category": "note"},
            headers={"Origin": "http://testserver"},
        )
        assert r_same_origin.status_code == 200

        r_dev_origin = client.post(
            "/api/memories",
            json={"content": "ok-dev", "category": "note"},
            headers={"Origin": "http://127.0.0.1:5173"},
        )
        assert r_dev_origin.status_code == 200

    # 2. Token-protected mode (CTCO_UI_TOKEN / ui_token): requires valid token via header, Bearer, or ?token=
    secret_tok = "ctco-team-token-2027"
    app_locked = create_app(store=store, repo_root=ws, ui_token=secret_tok)
    with TestClient(app_locked) as client:
        r_unauth = client.get("/api/health")
        assert r_unauth.status_code == 401
        assert r_unauth.json()["auth_required"] is True

        r_hdr = client.get("/api/health", headers={"X-CTCO-Token": secret_tok})
        assert r_hdr.status_code == 200
        assert r_hdr.json()["auth_enabled"] is True

        r_bearer = client.get("/api/doctor", headers={"Authorization": f"Bearer {secret_tok}"})
        assert r_bearer.status_code == 200

        r_query = client.get(f"/api/health?token={secret_tok}")
        assert r_query.status_code == 200


def test_single_mode_honors_allow_submit_and_cli_graceful_local_fallback(tmp_path: Path, monkeypatch) -> None:
    from click.testing import CliRunner

    from backend import cli as cli_module

    ws = _seed_workspace(tmp_path)
    store = WebUIStore(ws / ".runtime" / "web_ui.sqlite3")
    jm = SolveJobManager(store=store, repo_root=ws)

    cmd_dry = jm._build_command(
        run_id="r_dry",
        mode="single",
        challenge="challenges/demo-web",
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
        max_challenges=None,
        max_preparations=None,
        allow_submit=False,
        login=False,
        resume_run="",
        msg_port=0,
        verbose=False,
    )
    assert "--no-submit" in cmd_dry
    assert "--submit" not in cmd_dry

    cmd_sub = jm._build_command(
        run_id="r_sub",
        mode="single",
        challenge="challenges/demo-web",
        challenges_dir="challenges",
        platform="auto",
        platform_url="https://ctf.example.com",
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
        max_challenges=None,
        max_preparations=None,
        allow_submit=True,
        login=True,
        resume_run="",
        msg_port=0,
        verbose=False,
    )
    assert "--submit" in cmd_sub
    assert "--no-submit" not in cmd_sub
    assert "--platform" in cmd_sub and "auto" in cmd_sub
    assert "https://ctf.example.com" in cmd_sub
    assert "--login" in cmd_sub

    captured_calls: list[tuple[str, bool]] = []

    async def fake_run_single(settings, challenge_dir, model_specs, no_submit, max_challenges, **_kwargs):
        captured_calls.append((str(settings.platform), bool(no_submit)))

    monkeypatch.setattr(
        cli_module,
        "Settings",
        lambda: Settings(_env_file=None, external_knowledge_enabled=False, knowledge_enabled=False),
    )
    monkeypatch.setattr("backend.local_knowledge.pin_local_snapshot", lambda _rid: "test-snap")
    monkeypatch.setattr(cli_module, "_run_single", fake_run_single)
    runner = CliRunner()
    ch_dir = ws / "challenges" / "demo-web"

    # Local offline single challenge with --submit gracefully downgrades to dry-run (no_submit=True) instead of crashing
    res_local = runner.invoke(
        cli_module.main,
        ["--platform", "local", "--challenge", str(ch_dir), "--models", "deepseek/deepseek-chat", "--submit"],
    )
    assert res_local.exit_code == 0, res_local.output
    assert captured_calls[-1] == ("local", True)

    # Auto browser platform with URL + --submit runs with submission enabled (no_submit=False)
    res_auto = runner.invoke(
        cli_module.main,
        [
            "--platform",
            "auto",
            "--platform-url",
            "https://ctf.example.com",
            "--challenge",
            str(ch_dir),
            "--models",
            "deepseek/deepseek-chat",
            "--submit",
        ],
    )
    assert res_auto.exit_code == 0, res_auto.output
    assert captured_calls[-1] == ("auto", False)


def test_team_mode_has_guide_solve_job_and_inspect_solver_transcript(tmp_path: Path) -> None:
    from backend.web.chat_agent import TEAM_ROLE_DEFS
    from backend.web.tools import read_solver_transcript

    assert "guide_solve_job" in TEAM_ROLE_DEFS["exploit_dev"]["tools"]
    assert "inspect_solver_transcript" in TEAM_ROLE_DEFS["exploit_dev"]["tools"]
    assert "inspect_solver_transcript" in TEAM_ROLE_DEFS["verifier_writer"]["tools"]

    tx_dir = tmp_path / ".runtime" / "transcripts"
    tx_dir.mkdir(parents=True)
    tx_file = tx_dir / "solver_run_tx99_deepseek-chat.jsonl"
    rows = [
        {"role": "system", "content": "hidden system prompt"},
        {
            "role": "assistant",
            "content": "Checking stack layout",
            "tool_calls": [{"id": "c1", "name": "bash", "arguments": {"command": "checksec ./vuln"}}],
        },
        {
            "role": "tool",
            "name": "bash",
            "content": "Arch: amd64-64-little\nAuthorization: Bearer topsecret_live_tok_999\nPIE: No PIE (0x400000)",
        },
    ]
    tx_file.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

    diag = read_solver_transcript(tmp_path, run_id="run_tx99", last_n=5)
    assert diag["ok"] is True
    assert diag["source_kind"] == "transcript"
    assert len(diag["entries"]) == 2
    dumped = json.dumps(diag, ensure_ascii=False)
    assert "No PIE (0x400000)" in dumped
    assert "topsecret_live_tok_999" not in dumped


def test_swarm_initial_hypotheses_sharding_and_cli_forwarding(tmp_path: Path) -> None:
    from backend.agents.swarm import ChallengeSwarm

    ws = _seed_workspace(tmp_path)
    ch_dir = ws / "challenges" / "demo-web"
    swarm = ChallengeSwarm(
        challenge_dir=str(ch_dir),
        meta=ChallengeMeta(name="demo-web", category="web", connection_info="nc 127.0.0.1 8080"),
        platform=cast(Any, SimpleNamespace(browser_submission=False)),
        cost_tracker=CostTracker(),
        settings=cast(
            Any,
            SimpleNamespace(
                challenge_run_id="r_hyp",
                external_knowledge_enabled=False,
                knowledge_enabled=False,
                sandbox_image="ctf-sandbox",
            ),
        ),
        model_specs=["deepseek/deepseek-chat", "deepseek/deepseek-chat"],
        initial_hypotheses=[
            "分支1：重点验证 XML 外部实体注入 (XXE)",
            "分支2：重点审计 JWT 签名校验逻辑与静态密钥伪造",
        ],
        no_submit=True,
    )
    aids = list(swarm._main_agent_ids)
    assert len(aids) == 2 and aids[0] != aids[1]
    s1 = swarm._create_unified_solver("deepseek/deepseek-chat", sandbox=SimpleNamespace())
    s2 = swarm._create_unified_solver("deepseek/deepseek-chat", sandbox=SimpleNamespace())
    try:
        swarm._bind_solver(s1, aids[0], swarm.agent_roles[aids[0]])
        swarm._bind_solver(s2, aids[1], swarm.agent_roles[aids[1]])
        assert "XXE" in s1.assigned_hypothesis
        assert "JWT" in s2.assigned_hypothesis
    finally:
        for sv in (s1, s2):
            sv.tracer.close()
            Path(sv.tracer.path).unlink(missing_ok=True)

    store = WebUIStore(ws / ".runtime" / "web_ui.sqlite3")
    jm = SolveJobManager(store=store, repo_root=ws)
    cmd = jm._build_command(
        run_id="r_hyp",
        mode="single",
        challenge="challenges/demo-web",
        challenges_dir="challenges",
        platform="local",
        platform_url="",
        ctfd_token="",
        browser_profile="",
        image="ctf-sandbox",
        models=["deepseek/deepseek-chat", "deepseek/deepseek-chat"],
        coordinator="ctco",
        initial_hypotheses=["假设1", "假设2"],
        coordinator_model="",
        coordinator_full_access=None,
        writeup_model="",
        challenge_types=[],
        solver_mcp_config="",
        max_challenges=None,
        max_preparations=None,
        allow_submit=False,
        login=False,
        resume_run="",
        msg_port=0,
        verbose=False,
    )
    hyp_indices = [i for i, tok in enumerate(cmd) if tok == "--hypothesis"]
    assert [cmd[i + 1] for i in hyp_indices] == ["假设1", "假设2"]


def test_distill_writeup_to_inbox_redacts_and_promotes_to_local_knowledge(tmp_path: Path) -> None:
    from backend.local_knowledge import LocalKnowledge, approve_draft, distill_writeup_to_inbox

    inbox = tmp_path / "inbox"
    source = tmp_path / "local"
    idx_root = tmp_path / "index"
    source.mkdir(parents=True)

    draft = distill_writeup_to_inbox(
        {"name": "Flask-SSTI-Lab", "category": "web"},
        {
            "principle": "Jinja2 模板渲染未过滤用户输入，可读取环境变量获取 FLAG{super_private_flag}，携带 token=secret_session_tok",
            "steps": [
                "发送 {{7*7}} 确认模板表达式执行；携带 Authorization: Bearer secret_jwt_abc",
                "构造沙箱逃逸载荷读取进程环境并提取 Flag。",
            ],
            "environment": ["Python 3.12 / Flask / Jinja2"],
            "exp_usage": "运行复现脚本获取输出。",
        },
        "locally_verified",
        flag="FLAG{super_private_flag}",
        run_id="run_ssti_1",
        inbox_dir=inbox,
    )
    assert draft is not None and draft.is_file()
    raw = draft.read_text(encoding="utf-8")
    assert "FLAG{super_private_flag}" not in raw
    assert "secret_session_tok" not in raw
    assert "secret_jwt_abc" not in raw
    assert "verification_status: pending" in raw

    approved = approve_draft(
        draft.name,
        inbox_dir=inbox,
        source_dir=source,
        index_root=idx_root,
        allow_operator_review=True,
    )
    assert not draft.exists()
    kb = LocalKnowledge(idx_root)
    assert approved["snapshot_id"] == kb.snapshot_id
    hits = kb.search("Jinja2 模板渲染")
    assert len(hits) >= 1


def test_verify_candidate_inline_data_flow_stages_and_verifies(tmp_path: Path) -> None:
    from backend.agents.swarm import ChallengeSwarm
    from backend.tools.candidate import do_verify_candidate

    staged_files: dict[str, str] = {}

    async def _write_file(path: str, content: str) -> None:
        staged_files[path] = content

    async def _read_file(path: str) -> str:
        return staged_files[path]

    async def _exec(_cmd: str, _timeout: int):
        return SimpleNamespace(exit_code=0, stdout="Solved: FLAG{inline_flow_ok}\n", stderr="")

    mock_sandbox = SimpleNamespace(write_file=_write_file, read_file=_read_file, exec=_exec)
    mock_solver = SimpleNamespace(sandbox=mock_sandbox)

    swarm = ChallengeSwarm(
        challenge_dir=str(tmp_path),
        meta=ChallengeMeta(name="inline-demo", connection_info="nc 127.0.0.1 9000", challenge_mode="remote"),
        platform=cast(Any, SimpleNamespace(browser_submission=False)),
        cost_tracker=CostTracker(),
        settings=cast(
            Any,
            SimpleNamespace(challenge_run_id="r_inline", external_knowledge_enabled=False, knowledge_enabled=False),
        ),
        model_specs=["deepseek/deepseek-chat"],
        no_submit=True,
    )
    verify_fn = swarm._make_verify_candidate_fn("deepseek/deepseek-chat", solver=mock_solver)

    # Rejects un-observed status in inline data_flow
    bad_out = asyncio.run(
        do_verify_candidate(
            verify_fn,
            "FLAG{inline_flow_ok}",
            role="delivery",
            command="python3 exp.py",
            data_flow=[{"name": "guess", "source": "none", "location": "n/a", "status": "assumed"}],
            sandbox=mock_sandbox,
        )
    )
    assert "Invalid inline data_flow" in bad_out

    # Valid inline data_flow stages /challenge/workspace/.auto_data_flow.json and passes runtime verification
    good_out = asyncio.run(
        do_verify_candidate(
            verify_fn,
            "FLAG{inline_flow_ok}",
            role="delivery",
            command="python3 exp.py",
            data_flow=[
                {
                    "name": "aes_key",
                    "source": "binary_rodata",
                    "location": "/challenge/distfiles/chall:0x402010",
                    "status": "observed",
                }
            ],
            sandbox=mock_sandbox,
        )
    )
    parsed = json.loads(good_out)
    assert parsed["verified"] is True
    assert parsed["status"] == "verified"
    assert "/challenge/workspace/.auto_data_flow.json" in staged_files
    assert swarm.candidate_registry.records["FLAG{inline_flow_ok}"].locally_verified is True


def test_bind_local_challenge_is_nondestructive_for_single_submit(tmp_path: Path) -> None:
    from backend.platforms.browser_mcp import BrowserAutoPlatformAdapter

    challenges_root = tmp_path / "challenges"
    ch_dir = challenges_root / "my-rev"
    dist = ch_dir / "distfiles"
    dist.mkdir(parents=True)
    bin_file = dist / "chall.bin"
    bin_file.write_bytes(b"\x7fELFdemo")
    meta_file = ch_dir / "metadata.yml"
    orig_meta_text = (
        "version: beta2\n"
        "platform: local\n"
        "native_id: chal-42\n"
        "name: my-rev\n"
        "category: reverse\n"
        "value: 500\n"
        "description: keep this description intact\n"
        "files:\n"
        "  - distfiles/chall.bin\n"
        "state: ready\n"
    )
    meta_file.write_text(orig_meta_text, encoding="utf-8")

    s = Settings(
        _env_file=None,
        platform="auto",
        platform_url="https://ctf.example.com",
        platform_state_dir=str(tmp_path / ".platform-state"),
        challenge_run_id="r_bind_safe",
    )
    adapter = BrowserAutoPlatformAdapter(s, str(challenges_root), allow_submit=True)
    bound = adapter.bind_local_challenge(
        ch_dir,
        native_id="chal-42",
        name="my-rev",
        metadata={"native_id": "chal-42", "name": "my-rev", "category": "reverse", "value": 500},
    )
    assert bound.native_id == "chal-42"
    assert adapter._bundles["my-rev"].native_id == "chal-42"
    assert adapter._directories["my-rev"] == ch_dir
    # Must NEVER move distfiles to legacy-backup or overwrite metadata.yml
    assert bin_file.is_file() and bin_file.read_bytes() == b"\x7fELFdemo"
    assert meta_file.read_text(encoding="utf-8") == orig_meta_text
    assert not (tmp_path / ".platform-state" / "legacy-backup").exists()


def test_read_solver_transcript_live_events_and_trace_header_fallbacks(tmp_path: Path) -> None:
    from backend.web.tools import read_solver_transcript

    # 1. Tier 1: live per-step transcript written by UnifiedSolver before compaction
    cdir = tmp_path / "challenges" / "web-live"
    cdir.mkdir(parents=True)
    solver = UnifiedSolver(
        model_spec="deepseek/deepseek-chat",
        challenge_dir=str(cdir),
        meta=ChallengeMeta(name="web-live", category="web"),
        settings=cast(Any, SimpleNamespace(challenge_run_id="run_live_77", sandbox_image="ctf-sandbox")),
        platform=cast(Any, SimpleNamespace()),
        cost_tracker=cast(Any, SimpleNamespace()),
        sandbox=cast(Any, SimpleNamespace()),
    )
    try:
        solver.agent_id = "deepseek/deepseek-chat#solver-1"
        solver._live_transcript_path = (
            tmp_path / ".runtime" / "transcripts" / "live_run_live_77_deepseek_deepseek-chat_solver-1.jsonl"
        )
        solver._append_live_transcript(
            step=1,
            tool="bash",
            args={"command": "curl -H 'Authorization: Bearer tok_live_secret_1' http://127.0.0.1:8080"},
            result="HTTP/1.1 200 OK\ntoken=tok_live_secret_2\nadmin_panel_found",
        )
    finally:
        solver.tracer.close()
        Path(solver.tracer.path).unlink(missing_ok=True)

    res_live = read_solver_transcript(tmp_path, run_id="run_live_77", agent="solver-1", last_n=5)
    assert res_live["source_kind"] == "transcript"
    assert len(res_live["entries"]) == 1
    assert res_live["entries"][0]["step"] == 1
    assert res_live["entries"][0]["tool"] == "bash"
    dumped_live = json.dumps(res_live, ensure_ascii=False)
    assert "admin_panel_found" in dumped_live
    assert "tok_live_secret_1" not in dumped_live
    assert "tok_live_secret_2" not in dumped_live

    # 2. Tier 2: solver_events fallback when no transcript file exists
    ev_dir = tmp_path / ".runtime" / "solver_events"
    ev_dir.mkdir(parents=True)
    (ev_dir / "run_ev_88.jsonl").write_text(
        json.dumps(
            {
                "run_id": "run_ev_88",
                "challenge": "pwn-box",
                "agent": "openai/gpt-5.4",
                "event": "tool_end",
                "data": {"step": 4, "name": "bash", "preview": "ROP gadget 0x401234 found"},
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    res_ev = read_solver_transcript(tmp_path, run_id="run_ev_88", agent="gpt-5.4", last_n=5)
    assert res_ev["source_kind"] == "solver_events"
    assert len(res_ev["entries"]) == 1
    assert "ROP gadget 0x401234" in res_ev["entries"][0]["detail"]

    # 3. Tier 3: real SolverTracer filename without run_id matched via line-1 start header
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True)
    trace_file = logs_dir / "trace-crypto-rsa-deepseek-chat-20270101-120000-a1b2c3d4.jsonl"
    trace_rows = [
        {"ts": 1.0, "type": "start", "challenge": "crypto-rsa", "model": "deepseek-chat", "run_id": "run_hdr_9900"},
        {"ts": 2.0, "type": "tool_call", "tool": "bash", "args": "{\"command\": \"python3 factor.py\"}", "step": 1},
        {"ts": 3.0, "type": "tool_result", "tool": "bash", "result": "p=101 q=103 d=42", "step": 1},
    ]
    trace_file.write_text("\n".join(json.dumps(r) for r in trace_rows) + "\n", encoding="utf-8")
    res_trace = read_solver_transcript(tmp_path, run_id="run_hdr_9900", agent="deepseek-chat", last_n=5)
    assert res_trace["source_kind"] == "trace"
    assert len(res_trace["entries"]) == 2
    assert "p=101 q=103" in json.dumps(res_trace)
