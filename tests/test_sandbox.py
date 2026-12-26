from __future__ import annotations

import asyncio
import subprocess
import sys

import pytest

import backend.sandbox as sandbox_module
from backend.sandbox import ChallengeNotReadyError, DockerSandbox


@pytest.mark.asyncio
async def test_write_file_uses_container_posix_path_on_windows(tmp_path):
    calls = []

    class FakeContainer:
        async def put_archive(self, path, archive):
            calls.append(path)

    sandbox = DockerSandbox(image="unused", challenge_dir=str(tmp_path))
    sandbox._container = FakeContainer()
    await sandbox.write_file("/challenge/workspace/knowledge/test.py", b"print('ok')")
    assert calls == ["/challenge/workspace/knowledge"]


@pytest.mark.asyncio
async def test_invalid_package_releases_workspace_and_docker_client(tmp_path, monkeypatch):
    closed = []

    class FakeDocker:
        async def close(self):
            closed.append(True)

    monkeypatch.setattr("backend.sandbox.aiodocker.Docker", FakeDocker)
    sandbox = DockerSandbox(image="unused", challenge_dir=str(tmp_path))
    with pytest.raises(ChallengeNotReadyError, match="no attachment or remote environment"):
        await sandbox.start()
    assert closed == [True]
    assert sandbox.workspace_dir == ""
    assert sandbox._docker is None


@pytest.mark.asyncio
async def test_failed_container_start_removes_created_container(tmp_path, monkeypatch):
    (tmp_path / "distfiles").mkdir()
    (tmp_path / "distfiles" / "input.txt").write_text("fixture", encoding="utf-8")
    deleted = []
    closed = []

    class FakeContainer:
        async def start(self):
            raise RuntimeError("Docker start failed")

        async def delete(self, force):
            deleted.append(force)

    class FakeContainers:
        async def create(self, config):
            return FakeContainer()

    class FakeDocker:
        containers = FakeContainers()

        async def close(self):
            closed.append(True)

    monkeypatch.setattr("backend.sandbox.aiodocker.Docker", FakeDocker)
    sandbox = DockerSandbox(image="unused", challenge_dir=str(tmp_path))
    with pytest.raises(RuntimeError, match="Docker start failed"):
        await sandbox.start()
    assert deleted == [True]
    assert closed == [True]
    assert sandbox.workspace_dir == ""
    assert sandbox._container is None
    assert sandbox._tracked is False


@pytest.mark.asyncio
async def test_mounts_preserve_host_paths_and_read_only_attachments(tmp_path, monkeypatch):
    challenge = tmp_path / "\u9898\u76ee, $MFT's files"
    distfiles = challenge / "distfiles"
    distfiles.mkdir(parents=True)
    (distfiles / "input.txt").write_text("fixture", encoding="utf-8")
    (challenge / "metadata.yml").write_text("mode: attachment\n", encoding="utf-8")
    configs = []

    class FakeContainer:
        id = "a" * 64

        async def start(self):
            pass

        async def show(self):
            return {"Id": self.id}

        async def delete(self, force):
            pass

    class FakeContainers:
        async def create(self, config):
            configs.append(config)
            return FakeContainer()

    class FakeDocker:
        containers = FakeContainers()

        async def close(self):
            pass

    monkeypatch.setattr("backend.sandbox.aiodocker.Docker", FakeDocker)
    sandbox = DockerSandbox(image="unused", challenge_dir=str(challenge), run_id="run-1")
    await sandbox.start()
    try:
        mounts = {mount["Target"]: mount for mount in configs[0]["HostConfig"]["Mounts"]}
        assert mounts["/challenge/distfiles"]["Source"] == str(distfiles.resolve())
        assert mounts["/challenge/distfiles"]["ReadOnly"] is True
        assert mounts["/challenge/workspace"]["ReadOnly"] is False
        assert mounts["/challenge/metadata.yml"]["ReadOnly"] is True
        assert "Binds" not in configs[0]["HostConfig"]
        labels = configs[0]["Labels"]
        assert labels[sandbox_module.RUN_LABEL] == "run-1"
        assert labels[sandbox_module.OWNER_LABEL]
        assert labels[sandbox_module.OWNER_HOST_LABEL] == sandbox_module._OWNER_HOST
    finally:
        await sandbox.stop()


@pytest.mark.asyncio
async def test_exec_passes_command_once_to_bash_with_pipefail():
    captured = []

    class FakeStream:
        async def read_out(self):
            return None

    class FakeExec:
        def start(self, detach):
            return FakeStream()

        async def inspect(self):
            return {"ExitCode": 127}

    class FakeContainer:
        async def exec(self, **kwargs):
            captured.append(kwargs)
            return FakeExec()

    sandbox = DockerSandbox(image="unused", challenge_dir="unused")
    sandbox._container = FakeContainer()
    command = "printf '%s\\n' '$MFT' | missing-command"
    result = await sandbox.exec(command, timeout_s=12)
    assert captured[0]["cmd"] == [
        "timeout", "--signal=KILL", "--kill-after=5", "12",
        "bash", "-o", "pipefail", "-c", command,
    ]
    assert result.exit_code == 127


@pytest.mark.asyncio
async def test_cleanup_only_deletes_containers_with_an_unlocked_local_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_module, "_OWNER_DIR", tmp_path)
    live_owner, stale_owner, missing_owner = "a" * 32, "b" * 32, "c" * 32
    live_path = tmp_path / f"{live_owner}.lock"
    live_path.write_bytes(b"1")
    (tmp_path / f"{stale_owner}.lock").write_bytes(b"1")
    deleted = []

    class FakeContainer:
        def __init__(self, owner, host):
            self.owner, self.host = owner, host

        async def show(self):
            return {"Config": {"Labels": {
                sandbox_module.OWNER_LABEL: self.owner,
                sandbox_module.OWNER_HOST_LABEL: self.host,
            }}}

        async def delete(self, force):
            deleted.append((self.owner, force))

    class FakeContainers:
        async def list(self, **kwargs):
            assert kwargs["filters"] == {"label": [sandbox_module.CONTAINER_LABEL]}
            return [
                FakeContainer(live_owner, sandbox_module._OWNER_HOST),
                FakeContainer(stale_owner, sandbox_module._OWNER_HOST),
                FakeContainer(missing_owner, sandbox_module._OWNER_HOST),
                FakeContainer("", sandbox_module._OWNER_HOST),
                FakeContainer(stale_owner, "another-host"),
            ]

    class FakeDocker:
        containers = FakeContainers()

        async def close(self):
            pass

    monkeypatch.setattr(sandbox_module.aiodocker, "Docker", FakeDocker)
    with live_path.open("r+b", buffering=0) as live_handle:
        sandbox_module._lock_owner_file(live_handle)
        await sandbox_module.cleanup_orphan_containers()

    assert deleted == [(stale_owner, True)]


@pytest.mark.asyncio
async def test_capacity_is_held_until_container_is_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_module, "_start_semaphore", asyncio.Semaphore(1))
    started = []

    class FakeContainer:
        async def delete(self, force):
            pass

    async def start_container(self):
        self._container = FakeContainer()
        started.append(self)

    monkeypatch.setattr(DockerSandbox, "_start_container", start_container)
    first = DockerSandbox(image="unused", challenge_dir=str(tmp_path))
    second = DockerSandbox(image="unused", challenge_dir=str(tmp_path))
    await first.start()
    waiting = asyncio.create_task(second.start())
    await asyncio.sleep(0)
    assert started == [first]
    with pytest.raises(RuntimeError, match="capacity"):
        sandbox_module.configure_semaphore(2)
    await first.stop()
    await asyncio.wait_for(waiting, 1)
    assert started == [first, second]
    await second.stop()
    await second.stop()
    assert sandbox_module._capacity_in_use == 0


@pytest.mark.asyncio
async def test_owner_lease_prevents_cleanup_while_another_process_is_alive(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_module, "_OWNER_DIR", tmp_path)
    owner = "d" * 32
    path = tmp_path / f"{owner}.lock"
    path.write_bytes(b"1")
    script = (
        "import sys; from backend.sandbox import _lock_owner_file; "
        "f=open(sys.argv[1], 'r+b', buffering=0); _lock_owner_file(f); "
        "print('locked', flush=True); sys.stdin.read(1)"
    )
    process = subprocess.Popen(
        [sys.executable, "-B", "-c", script, str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    deleted = []

    class FakeContainer:
        async def show(self):
            return {"Config": {"Labels": {
                sandbox_module.OWNER_LABEL: owner,
                sandbox_module.OWNER_HOST_LABEL: sandbox_module._OWNER_HOST,
            }}}

        async def delete(self, force):
            deleted.append(force)

    class FakeContainers:
        async def list(self, **kwargs):
            return [FakeContainer()]

    class FakeDocker:
        containers = FakeContainers()

        async def close(self):
            pass

    monkeypatch.setattr(sandbox_module.aiodocker, "Docker", FakeDocker)
    try:
        assert process.stdout.readline().strip() == "locked"
        await sandbox_module.cleanup_orphan_containers()
        assert deleted == []
    finally:
        process.communicate(input="x", timeout=5)
    assert process.returncode == 0
    await sandbox_module.cleanup_orphan_containers()
    assert deleted == [True]


@pytest.mark.asyncio
async def test_cancelled_capacity_wait_does_not_release_another_container(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_module, "_start_semaphore", asyncio.Semaphore(1))

    class FakeContainer:
        async def delete(self, force):
            pass

    async def start_container(self):
        self._container = FakeContainer()

    monkeypatch.setattr(DockerSandbox, "_start_container", start_container)
    first = DockerSandbox(image="unused", challenge_dir=str(tmp_path))
    second = DockerSandbox(image="unused", challenge_dir=str(tmp_path))
    await first.start()
    waiting = asyncio.create_task(second.start())
    await asyncio.sleep(0)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert sandbox_module._capacity_in_use == 1
    await first.stop()
    assert sandbox_module._capacity_in_use == 0


@pytest.mark.asyncio
async def test_failed_removal_keeps_capacity_until_retry_succeeds(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_module, "_start_semaphore", asyncio.Semaphore(1))

    class FakeContainer:
        failures = 1

        async def delete(self, force):
            if self.failures:
                self.failures -= 1
                raise RuntimeError("Docker unavailable")

    async def start_container(self):
        self._container = FakeContainer()

    monkeypatch.setattr(DockerSandbox, "_start_container", start_container)
    sandbox = DockerSandbox(image="unused", challenge_dir=str(tmp_path))
    await sandbox.start()
    await sandbox.stop()
    assert sandbox._container is not None and sandbox_module._capacity_in_use == 1
    await sandbox.stop()
    assert sandbox._container is None and sandbox_module._capacity_in_use == 0
