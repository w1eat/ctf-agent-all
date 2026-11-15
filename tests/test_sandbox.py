from __future__ import annotations

import pytest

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
    sandbox = DockerSandbox(image="unused", challenge_dir=str(challenge))
    await sandbox.start()
    try:
        mounts = {mount["Target"]: mount for mount in configs[0]["HostConfig"]["Mounts"]}
        assert mounts["/challenge/distfiles"]["Source"] == str(distfiles.resolve())
        assert mounts["/challenge/distfiles"]["ReadOnly"] is True
        assert mounts["/challenge/workspace"]["ReadOnly"] is False
        assert mounts["/challenge/metadata.yml"]["ReadOnly"] is True
        assert "Binds" not in configs[0]["HostConfig"]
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
