"""Docker sandbox for CTF challenge solving — native async via aiodocker."""

from __future__ import annotations

import asyncio
import io
import logging
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import aiodocker
import yaml

logger = logging.getLogger(__name__)

CONTAINER_LABEL = "ctf-agent"

# Concurrency control
_start_semaphore: asyncio.Semaphore | None = None
_active_count: int = 0
_count_lock = asyncio.Lock()

_WARN_THRESHOLDS = {100, 200, 500}


class ChallengeNotReadyError(RuntimeError):
    """Raised when a solver package is missing required input."""


def configure_semaphore(max_concurrent: int = 50) -> None:
    """Set the max concurrent container starts. Call once at startup."""
    global _start_semaphore
    _start_semaphore = asyncio.Semaphore(max_concurrent)


async def _track_start() -> None:
    global _active_count
    async with _count_lock:
        _active_count += 1
        if _active_count in _WARN_THRESHOLDS:
            logger.warning("Active containers: %d", _active_count)


async def _track_stop() -> None:
    global _active_count
    async with _count_lock:
        _active_count = max(0, _active_count - 1)


async def cleanup_orphan_containers() -> None:
    """Kill any leftover ctf-agent containers from a previous run."""
    try:
        docker = aiodocker.Docker()
        try:
            containers = await docker.containers.list(
                all=True,
                filters={"label": [CONTAINER_LABEL]},
            )
            for c in containers:
                try:
                    await c.delete(force=True)
                except Exception:
                    pass
            if containers:
                logger.info("Cleaned up %d orphan container(s)", len(containers))
        finally:
            await docker.close()
    except Exception as e:
        logger.warning("Orphan cleanup failed: %s", e)


@dataclass
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str


@dataclass
class DockerSandbox:
    """Isolated Docker container for a single solver agent."""

    image: str
    challenge_dir: str
    memory_limit: str = "16g"
    workspace_dir: str = ""
    _container: Any = field(default=None, repr=False)
    _docker: Any = field(default=None, repr=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _empty_distfiles_dir: str = field(default="", repr=False)
    _tracked: bool = field(default=False, repr=False)

    @property
    def container_id(self) -> str:
        """The Docker container ID, available after start()."""
        if not self._container:
            raise RuntimeError("Sandbox not started")
        return self._container.id

    def _parse_memory_limit(self) -> int:
        s = self.memory_limit.strip().lower()
        try:
            if s.endswith("g"):
                return int(s[:-1]) * 1024 * 1024 * 1024
            if s.endswith("m"):
                return int(s[:-1]) * 1024 * 1024
            return int(s)
        except (ValueError, IndexError):
            logger.warning("Invalid memory_limit %r, defaulting to 4GB", self.memory_limit)
            return 4 * 1024 * 1024 * 1024

    async def start(self) -> None:
        if self._container or self._docker:
            raise RuntimeError("Sandbox already started")
        sem = _start_semaphore or asyncio.Semaphore(50)
        async with sem:
            try:
                await self._start_container()
            except BaseException:
                await self.stop()
                raise

    async def _start_container(self) -> None:
        self._docker = aiodocker.Docker()

        self.workspace_dir = tempfile.mkdtemp(prefix="ctf-workspace-")

        challenge_root = Path(self.challenge_dir).resolve()
        distfiles_path = challenge_root / "distfiles"
        meta_yml = str(challenge_root / "metadata.yml")

        metadata = {}
        if Path(meta_yml).is_file():
            try:
                metadata = yaml.safe_load(Path(meta_yml).read_text(encoding="utf-8")) or {}
            except (OSError, ValueError, yaml.YAMLError) as exc:
                raise ChallengeNotReadyError(f"invalid metadata.yml: {exc}") from exc
        mode = str(metadata.get("challenge_mode", metadata.get("mode", "unknown"))).lower()
        connection_info = str(metadata.get("connection_info", "") or "")
        environment = metadata.get("environment") or {}
        has_files = distfiles_path.is_dir() and any(
            path.is_file() and not path.is_symlink() for path in distfiles_path.rglob("*")
        )
        has_remote = bool(connection_info or environment)
        if mode in {"attachment", "hybrid"} and not has_files:
            raise ChallengeNotReadyError("attachment package is empty")
        if mode == "remote" and not has_remote:
            raise ChallengeNotReadyError("remote environment is missing")
        if mode in {"", "unknown"} and not has_files and not has_remote:
            raise ChallengeNotReadyError("no attachment or remote environment is available")

        if not has_files:
            self._empty_distfiles_dir = tempfile.mkdtemp(prefix="ctf-empty-distfiles-")
            distfiles_path = Path(self._empty_distfiles_dir)
        distfiles = str(distfiles_path)

        mounts: list[dict[str, Any]] = [
            {
                "Type": "bind",
                "Source": self.workspace_dir,
                "Target": "/challenge/workspace",
                "ReadOnly": False,
            }
        ]
        if Path(distfiles).exists():
            mounts.append({
                "Type": "bind", "Source": distfiles,
                "Target": "/challenge/distfiles", "ReadOnly": True,
            })
        if Path(meta_yml).exists():
            mounts.append({
                "Type": "bind", "Source": meta_yml,
                "Target": "/challenge/metadata.yml", "ReadOnly": True,
            })

        config = {
            "Image": self.image,
            "Cmd": ["sleep", "infinity"],
            "WorkingDir": "/challenge",
            "Tty": False,
            "Labels": {CONTAINER_LABEL: "true"},
            "HostConfig": {
                "Mounts": mounts,
                "ExtraHosts": ["host.docker.internal:host-gateway"],
                "CapAdd": ["SYS_ADMIN", "SYS_PTRACE"],
                "SecurityOpt": ["seccomp=unconfined"],
                "Devices": [{"PathOnHost": "/dev/loop-control", "PathInContainer": "/dev/loop-control", "CgroupPermissions": "rwm"}],
                "Memory": self._parse_memory_limit(),
                "NanoCpus": int(2 * 1e9),
            },
        }

        self._container = await self._docker.containers.create(config)
        await self._container.start()
        await _track_start()
        self._tracked = True

        info = await self._container.show()
        short_id = info["Id"][:12]
        logger.info("Sandbox started: %s", short_id)

    async def exec(self, command: str, timeout_s: int = 300) -> ExecResult:
        if not self._container:
            raise RuntimeError("Sandbox not started")

        async with self._lock:
            try:
                return await self._exec_inner(command, timeout_s)
            except aiodocker.exceptions.DockerError as e:
                # Container was deleted (e.g., sibling solver found the flag)
                return ExecResult(exit_code=-1, stdout="", stderr=f"Container gone: {e}")

    async def _exec_inner(self, command: str, timeout_s: int) -> ExecResult:
        # Wrap command with `timeout` so the container kills the process on expiry.
        # --signal=KILL ensures hard kill; --kill-after=5 is a safety net.
        exec_instance = await self._container.exec(
            cmd=[
                "timeout", "--signal=KILL", "--kill-after=5", str(timeout_s),
                "bash", "-o", "pipefail", "-c", command,
            ],
            stdout=True,
            stderr=True,
            tty=False,
        )

        stream = exec_instance.start(detach=False)
        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []

        async def _collect() -> None:
            while True:
                msg = await stream.read_out()
                if msg is None:
                    break
                if msg.stream == 1:
                    stdout_chunks.append(msg.data)
                else:
                    stderr_chunks.append(msg.data)

        try:
            # Give extra margin beyond the container-side timeout
            await asyncio.wait_for(_collect(), timeout=timeout_s + 30)
        except TimeoutError:
            try:
                await stream.close()
            except Exception:
                pass
            return ExecResult(
                exit_code=-1,
                stdout=b"".join(stdout_chunks).decode("utf-8", errors="replace"),
                stderr="Command timed out",
            )

        inspect = await exec_instance.inspect()
        exit_code = inspect.get("ExitCode", 0)

        return ExecResult(
            exit_code=exit_code,
            stdout=b"".join(stdout_chunks).decode("utf-8", errors="replace"),
            stderr=b"".join(stderr_chunks).decode("utf-8", errors="replace"),
        )

    async def read_file(self, path: str) -> str | bytes:
        """Read a file from the container. Returns str for text, bytes for binary."""
        if not self._container:
            raise RuntimeError("Sandbox not started")

        try:
            tar = await asyncio.wait_for(
                self._container.get_archive(path),
                timeout=30,
            )
        except TimeoutError as e:
            raise TimeoutError(f"Timed out reading {path}") from e

        # aiodocker 0.26.0 returns tarfile.TarFile directly
        with tar:
            for member in tar:
                if member.isfile():
                    f = tar.extractfile(member)
                    if f:
                        data = f.read()
                        try:
                            return data.decode("utf-8")
                        except UnicodeDecodeError:
                            return data
        raise FileNotFoundError(f"No file found at {path}")

    async def read_file_bytes(self, path: str) -> bytes:
        """Read a file from the container as raw bytes."""
        result = await self.read_file(path)
        if isinstance(result, str):
            return result.encode("utf-8")
        return result

    async def write_file(self, path: str, content: str | bytes) -> None:
        """Write a file into the container via tar archive."""
        if not self._container:
            raise RuntimeError("Sandbox not started")

        if isinstance(content, str):
            content = content.encode("utf-8")

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            info = tarfile.TarInfo(name=PurePosixPath(path).name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
        buf.seek(0)

        try:
            await asyncio.wait_for(
                self._container.put_archive(str(PurePosixPath(path).parent), buf.getvalue()),
                timeout=30,
            )
        except TimeoutError as e:
            raise TimeoutError(f"Timed out writing {path}") from e

    async def copy_from(self, container_path: str, host_path: str) -> None:
        """Copy a file from the container to the host."""
        data = await self.read_file_bytes(container_path)
        Path(host_path).parent.mkdir(parents=True, exist_ok=True)
        Path(host_path).write_bytes(data)

    async def stop(self) -> None:
        if self._container:
            try:
                await self._container.delete(force=True)
            except Exception:
                pass
            self._container = None
            if self._tracked:
                await _track_stop()
                self._tracked = False

        if self._docker:
            try:
                await self._docker.close()
            except Exception:
                pass
            self._docker = None

        if self.workspace_dir:
            import shutil
            try:
                shutil.rmtree(self.workspace_dir, ignore_errors=True)
            except Exception:
                pass
            self.workspace_dir = ""
        if self._empty_distfiles_dir:
            import shutil
            try:
                shutil.rmtree(self._empty_distfiles_dir, ignore_errors=True)
            except Exception:
                pass
            self._empty_distfiles_dir = ""
        logger.info("Sandbox stopped")
