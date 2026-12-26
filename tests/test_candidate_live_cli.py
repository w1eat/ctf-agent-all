from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from backend.cli import _run_single


@pytest.mark.asyncio
async def test_single_challenge_prints_candidate_before_swarm_finishes(tmp_path, monkeypatch):
    from backend import sandbox, writeups
    from backend.agents import swarm as swarm_module
    from backend.platforms import local

    challenge = tmp_path / "challenge"
    challenge.mkdir()
    (challenge / "metadata.yml").write_text("name: demo\ncategory: misc\n", encoding="utf-8")
    shown = []
    emitted = asyncio.Event()
    release = asyncio.Event()

    class Console:
        def print(self, *args, **kwargs):
            shown.append((args, kwargs))

    class Platform:
        def __init__(self, *_args, **_kwargs):
            pass

        async def start(self):
            pass

        async def close(self):
            pass

        async def get_challenge_state(self, _name):
            return {"state": "ready"}

    class Swarm:
        def __init__(self, **kwargs):
            self.on_candidate = kwargs["on_candidate"]
            self.candidate_registry = SimpleNamespace(
                records={
                    "FLAG[raw]": SimpleNamespace(
                        role="delivery", verification_level="unverified", evidence=[]
                    )
                }
            )

        async def run(self):
            self.on_candidate("FLAG[raw]", "solver-a")
            emitted.set()
            await release.wait()
            return None

    class Manager:
        def __init__(self, *_args, **_kwargs):
            pass

        async def wait_for_pending(self, **_kwargs):
            pass

    async def cleanup():
        pass

    monkeypatch.setattr("backend.cli.console", Console())
    monkeypatch.setattr(sandbox, "cleanup_orphan_containers", cleanup)
    monkeypatch.setattr(sandbox, "configure_semaphore", lambda _value: None)
    monkeypatch.setattr(local, "LocalPlatformAdapter", Platform)
    monkeypatch.setattr(swarm_module, "ChallengeSwarm", Swarm)
    monkeypatch.setattr(writeups, "WriteupManager", Manager)
    settings = SimpleNamespace(
        solver_mcp_config="", writeup_model_spec="", writeup_timeout_seconds=0,
        writeup_replay_timeout_seconds=0,
    )
    running = asyncio.create_task(_run_single(settings, str(challenge), ["model"], True, 1))
    try:
        await asyncio.wait_for(emitted.wait(), 1)
        assert not running.done()
        assert any("FLAG CANDIDATE (unverified): FLAG[raw]" in args[0]
                   and kwargs.get("markup") is False for args, kwargs in shown)
    finally:
        release.set()
    await asyncio.wait_for(running, 1)
