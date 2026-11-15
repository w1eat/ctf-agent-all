from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from backend.platforms.browser_mcp import BrowserAutoPlatformAdapter, PendingSubmission
from backend.platforms.recipes import PlatformRecipe
from backend.platforms.state import ChallengeStateStore
from backend.prompts import ChallengeMeta, interactive_route_reasons


def test_route_uses_observed_workflow_and_leaves_ordinary_web_standard():
    meta = ChallengeMeta(name="news", category="web", connection_info="https://example.test")
    assert interactive_route_reasons(meta) == []
    meta.submission_workflow = {"kind": "interactive"}
    assert interactive_route_reasons(meta) == ["interactive_workflow"]


@pytest.mark.parametrize(("reply", "candidate", "expected"), [
    ('"flag{" + "sample}"', "flag{sample}", True),
    ("ZmxhZ3tzYW1wbGV9", "flag{sample}", True),
    ("flag{ sample}", "flag{sample}", False),
    ('"flag{" + "other}"', "flag{sample}", False),
])
def test_candidate_requires_explicit_recoverable_value(reply, candidate, expected):
    assert BrowserAutoPlatformAdapter._reply_contains_candidate(reply, candidate) is expected


def make_adapter(tmp_path):
    recipe = PlatformRecipe.model_validate({
        "platform_origin": "https://example.test",
        "challenge_id": "1",
        "kind": "interactive",
        "steps": [],
        "interaction": {
            "page_url": "https://example.test/chat",
            "message_input": "#message",
            "send_button": "#send",
            "assistant_reply": ".assistant",
            "poll_interval_seconds": 0.2,
            "timeout_seconds": 1,
        },
    })
    adapter = BrowserAutoPlatformAdapter.__new__(BrowserAutoPlatformAdapter)
    adapter.base_url = "https://example.test"
    adapter._bundles = {}
    adapter.recipes = SimpleNamespace(load=lambda *args: recipe)
    adapter._pending_submissions = {}
    adapter._interactive_pending = {}
    adapter._interactive_turns = {}
    adapter._browser_action_lock = asyncio.Lock()
    adapter.state = ChallengeStateStore(tmp_path / "state.sqlite3", run_id="test-run")

    async def select(url):
        assert url == "https://example.test/chat"

    adapter._select_interaction_page = select
    return adapter


@pytest.mark.asyncio
async def test_chat_sends_valid_form_and_returns_stable_reply(tmp_path):
    adapter = make_adapter(tmp_path)
    calls = []
    states = iter([
        {"url": "https://example.test/chat", "replies": [], "busy": False},
        {"url": "https://example.test/chat", "replies": ["reply"], "busy": False},
        {"url": "https://example.test/chat", "replies": ["reply"], "busy": False},
    ])

    async def read(config):
        return next(states)

    async def call(name, args):
        calls.append((name, args))
        if name == "browser_fill_form":
            field = args["fields"][0]
            assert field == {"name": "Challenge message", "type": "textbox", "target": "#message", "value": "hello"}
        return "ok"

    adapter._read_interaction_state = read
    adapter._checked_recipe_browser_call = call
    result = await adapter.interact_challenge("1", "hello", role="recon")
    assert result["status"] == "complete"
    assert result["reply"] == "reply"
    assert sum(name == "browser_click" for name, _ in calls) == 1


@pytest.mark.asyncio
async def test_default_chat_does_not_enable_flag_submission(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter.allow_submit = False
    result = await adapter.submit_flag("1", "flag{sample}")
    assert result.status == "dry_run"
    assert not adapter._pending_submissions


@pytest.mark.asyncio
async def test_uncertain_send_is_recovered_without_second_click(tmp_path):
    adapter = make_adapter(tmp_path)
    calls = []
    state = {"url": "https://example.test/chat", "replies": ["private baseline"], "busy": False}

    async def read(config):
        return state.copy()

    async def call(name, args):
        calls.append(name)
        if name == "browser_click":
            raise RuntimeError("connection lost after click")
        return "ok"

    adapter._read_interaction_state = read
    adapter._checked_recipe_browser_call = call
    first = await adapter.interact_challenge("1", "first", role="primary_analysis")
    assert first["status"] == "unknown"
    saved = adapter.state.get_interactive_pending("1")
    assert saved is not None and "first" not in str(saved) and "private baseline" not in str(saved)
    adapter = make_adapter(tmp_path)
    adapter._read_interaction_state = read
    adapter._checked_recipe_browser_call = call
    state["replies"] = ["late reply"]
    second = await adapter.interact_challenge("1", "second", role="primary_analysis")
    assert second["status"] == "recovered"
    assert second["reply"] == "late reply"
    assert calls.count("browser_click") == 1
    assert adapter.state.get_interactive_pending("1") is None


@pytest.mark.asyncio
async def test_candidate_is_submitted_once_and_requires_fresh_verdict(tmp_path):
    adapter = make_adapter(tmp_path)
    recipe = adapter.recipes.load()
    recipe.interaction.flag_input = "#flag"
    recipe.interaction.flag_submit = "#submit"
    recipe.success_markers = ["Accepted"]
    adapter.allow_submit = True
    adapter._submission_confirmations = []
    adapter._solved = set()
    adapter._store_interactive_turn("1", "candidate flag{sample}", "https://example.test/chat")
    submitted = False

    async def visible(*args):
        return None

    async def read(config):
        return {"url": "https://example.test/chat", "replies": ["candidate flag{sample}"], "busy": False}

    async def call(name, args):
        nonlocal submitted
        if name == "browser_fill_form":
            assert args["fields"][0] == {
                "name": "Flag", "type": "textbox", "target": "#flag", "value": "flag{sample}"
            }
        if name == "browser_click":
            assert not submitted
            submitted = True
        return "Accepted" if submitted else "Ready"

    adapter._assert_turn_is_visible = visible
    adapter._read_interaction_state = read
    adapter._checked_recipe_browser_call = call
    with pytest.raises(RuntimeError, match="latest completed assistant reply"):
        await adapter._submit_interactive_flag("1", "1", recipe, "flag{other}")
    result = await adapter._submit_interactive_flag("1", "1", recipe, "flag{sample}")
    assert result.status == "pending"
    confirmed = await adapter.confirm_submission("1", "flag{sample}", True, "Accepted")
    assert confirmed.status == "correct"
    assert "1" in adapter._solved


@pytest.mark.asyncio
async def test_preexisting_success_marker_does_not_confirm(tmp_path):
    adapter = make_adapter(tmp_path)
    recipe = adapter.recipes.load()
    recipe.success_markers = ["Accepted"]
    turn = adapter._store_interactive_turn("1", "flag{sample}", "https://example.test/chat")
    adapter._pending_submissions["1"] = PendingSubmission(
        flag="flag{sample}", submitted_at=0, initial_evidence="Already Accepted",
        turn_id=turn.turn_id, page_url=turn.page_url,
    )

    async def visible(*args):
        return None

    async def call(name, args):
        return "Already Accepted"

    adapter._assert_turn_is_visible = visible
    adapter._checked_recipe_browser_call = call
    with pytest.raises(RuntimeError, match="no newly observed success marker"):
        await adapter.confirm_submission("1", "flag{sample}", True, "Accepted")
    assert "1" in adapter._pending_submissions


@pytest.mark.asyncio
async def test_submission_and_reply_recover_after_restart(tmp_path):
    adapter = make_adapter(tmp_path)
    recipe = adapter.recipes.load()
    recipe.interaction.flag_input = "#flag"
    recipe.interaction.flag_submit = "#submit"
    recipe.success_markers = ["Accepted"]
    adapter.allow_submit = True
    adapter._store_interactive_turn("1", "flag{sample}", "https://example.test/chat")
    calls = []

    async def read(_config):
        return {"url": "https://example.test/chat", "replies": ["flag{sample}"], "busy": False}

    async def call(name, _args):
        calls.append(name)
        return "Accepted" if "browser_click" in calls else "Ready"

    adapter._read_interaction_state = read
    adapter._checked_recipe_browser_call = call
    await adapter._submit_interactive_flag("1", "1", recipe, "flag{sample}")
    adapter = make_adapter(tmp_path)
    adapter.recipes.load().interaction = recipe.interaction
    adapter.recipes.load().success_markers = ["Accepted"]
    adapter._read_interaction_state = read
    adapter._checked_recipe_browser_call = call
    adapter._submission_confirmations = []
    adapter._solved = set()
    result = await adapter.confirm_submission("1", "flag{sample}", True, "Accepted")
    assert result.status == "correct"
    assert calls.count("browser_click") == 1
    assert adapter.state.get_interactive_recovery("1", "submission") is None
    assert adapter.state.get_interactive_recovery("1", "verdict")["accepted"] is True


@pytest.mark.asyncio
async def test_restore_rejects_changed_reply(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._store_interactive_turn("1", "flag{old}", "https://example.test/chat")
    adapter = make_adapter(tmp_path)

    async def read(_config):
        return {"url": "https://example.test/chat", "replies": ["flag{new}"], "busy": False}

    adapter._read_interaction_state = read
    assert await adapter._restore_interactive_turn("1", adapter.recipes.load().interaction) is None
