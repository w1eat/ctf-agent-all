"""Docker sandbox for CTF challenge solving — native async via aiodocker."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import socket
import tarfile
import tempfile
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import aiodocker
import yaml

logger = logging.getLogger(__name__)

CONTAINER_LABEL = "ctf-agent"
OWNER_LABEL = "io.ctf-agent.project.owner"
OWNER_HOST_LABEL = "io.ctf-agent.project.owner-host"
RUN_LABEL = "io.ctf-agent.project.run"
_OWNER_DIR = Path(tempfile.gettempdir()) / "ctf-agent-container-owners"
_OWNER_HOST = socket.gethostname()
_owner_guard = threading.Lock()
_owner_id = ""
_owner_pid = 0
_owner_file = None


def _lock_owner_file(handle) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _ensure_owner() -> str:
    """Hold a process-specific OS lock until this process exits."""
    global _owner_file, _owner_id, _owner_pid
    with _owner_guard:
        if _owner_file is not None and _owner_pid == os.getpid():
            return _owner_id
        if _owner_file is not None:
            _owner_file.close()
        _OWNER_DIR.mkdir(parents=True, exist_ok=True)
        owner = uuid.uuid4().hex
        fd = os.open(_OWNER_DIR / f"{owner}.lock", os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        handle = os.fdopen(fd, "r+b", buffering=0)
        try:
            handle.write(b"1")
            _lock_owner_file(handle)
        except BaseException:
            handle.close()
            raise
        _owner_id, _owner_pid, _owner_file = owner, os.getpid(), handle
        return owner


@contextmanager
def _stale_owner_lock(owner: str):
    """Lock an existing owner lease, or yield None if its owner may be alive."""
    if not re.fullmatch(r"[0-9a-f]{32}", owner) or owner == _owner_id:
        yield None
        return
    try:
        handle = (_OWNER_DIR / f"{owner}.lock").open("r+b", buffering=0)
        try:
            _lock_owner_file(handle)
        except OSError:
            handle.close()
            yield None
            return
    except OSError:
        yield None
        return
    try:
        yield handle
    finally:
        handle.close()

# Per-process concurrency control for the full container lifetime.
_start_semaphore: asyncio.Semaphore | None = None
_active_count: int = 0
_capacity_in_use: int = 0
_count_lock = asyncio.Lock()

_WARN_THRESHOLDS = {100, 200, 500}


class ChallengeNotReadyError(RuntimeError):
    """Raised when a solver package is missing required input."""


def configure_semaphore(max_concurrent: int = 50) -> None:
    """Limit containers owned by this process. Call before starting sandboxes."""
    global _start_semaphore
    if max_concurrent < 1:
        raise ValueError("max_concurrent must be positive")
    if _capacity_in_use:
        raise RuntimeError("cannot reconfigure container capacity while sandboxes are active")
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
    """Remove only project containers whose local owner lease is unlocked."""
    try:
        docker = aiodocker.Docker()
        try:
            containers = await docker.containers.list(
                all=True,
                filters={"label": [CONTAINER_LABEL]},
            )
            removed = 0
            for c in containers:
                try:
                    info = await c.show()
                    labels = info.get("Config", {}).get("Labels") or {}
                    if labels.get(OWNER_HOST_LABEL) != _OWNER_HOST:
                        continue
                    with _stale_owner_lock(str(labels.get(OWNER_LABEL, ""))) as lease:
                        if lease is None:
                            continue
                        await c.delete(force=True)
                        removed += 1
                except Exception:
                    logger.warning("Could not inspect or remove an orphan container", exc_info=True)
            if removed:
                logger.info("Cleaned up %d orphan container(s)", removed)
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
    run_id: str = ""
    allow_loop_mount: bool = False
    _container: Any = field(default=None, repr=False)
    _docker: Any = field(default=None, repr=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _empty_distfiles_dir: str = field(default="", repr=False)
    _tracked: bool = field(default=False, repr=False)
    _capacity: asyncio.Semaphore | None = field(default=None, repr=False)
    _starting: bool = field(default=False, repr=False)

    @property
    def container_id(self) -> str:
        """The Docker container ID, available after start()."""
        if not self._container:
            raise RuntimeError("Sandbox not started")
        return self._container.id

    def _parse_memory_limit(self) -> int:
        s = self.memory_limit.strip().lower()
        units = (
            ("gb", 1024 * 1024 * 1024),
            ("g", 1024 * 1024 * 1024),
            ("mb", 1024 * 1024),
            ("m", 1024 * 1024),
            ("kb", 1024),
            ("k", 1024),
            ("b", 1),
        )
        try:
            multiplier = 1
            num_str = s
            for suffix, factor in units:
                if s.endswith(suffix):
                    multiplier = factor
                    num_str = s[: -len(suffix)].strip()
                    break
            value = int(float(num_str) * multiplier)
            if value <= 0:
                raise ValueError("memory limit must be positive")
            return value
        except (ValueError, IndexError):
            logger.warning("Invalid memory_limit %r, defaulting to 4GB", self.memory_limit)
            return 4 * 1024 * 1024 * 1024

    async def start(self) -> None:
        global _start_semaphore, _capacity_in_use
        if self._container or self._docker or self._capacity or self._starting:
            raise RuntimeError("Sandbox already started")
        self._starting = True
        try:
            if _start_semaphore is None:
                _start_semaphore = asyncio.Semaphore(50)
            sem = _start_semaphore
            await sem.acquire()
            self._capacity = sem
            _capacity_in_use += 1
            await self._start_container()
        except BaseException:
            await self.stop()
            raise
        finally:
            self._starting = False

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

        memory_bytes = self._parse_memory_limit()
        host_config: dict[str, Any] = {
            "Mounts": mounts,
            "ExtraHosts": ["host.docker.internal:host-gateway"],
            "CapAdd": ["SYS_PTRACE"],
            "Memory": memory_bytes,
            "MemorySwap": memory_bytes,
            "PidsLimit": 512,
            "NanoCpus": int(2 * 1e9),
        }
        if self.allow_loop_mount:
            host_config["CapAdd"] = ["SYS_ADMIN", "SYS_PTRACE"]
            host_config["SecurityOpt"] = ["seccomp=unconfined"]
            host_config["Devices"] = [
                {
                    "PathOnHost": "/dev/loop-control",
                    "PathInContainer": "/dev/loop-control",
                    "CgroupPermissions": "rwm",
                }
            ]

        config = {
            "Image": self.image,
            "Cmd": ["sleep", "infinity"],
            "WorkingDir": "/challenge",
            "Tty": False,
            "Labels": {
                CONTAINER_LABEL: "true",
                OWNER_LABEL: _ensure_owner(),
                OWNER_HOST_LABEL: _OWNER_HOST,
                RUN_LABEL: self.run_id or _owner_id,
            },
            "HostConfig": host_config,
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
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
            raise ValueError("timeout_s must be a positive number")
        bounded_timeout = max(1, min(int(timeout_s), 3600))

        async with self._lock:
            try:
                return await self._exec_inner(command, bounded_timeout)
            except aiodocker.exceptions.DockerError as e:
                # Container was deleted (e.g., sibling solver found the flag)
                return ExecResult(exit_code=-1, stdout="", stderr=f"Container gone: {e}")

    async def _exec_inner(self, command: str, timeout_s: int) -> ExecResult:
        max_stream_bytes = 8 * 1024 * 1024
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
        stdout_bytes = 0
        stderr_bytes = 0
        stdout_truncated = False
        stderr_truncated = False

        async def _collect() -> None:
            nonlocal stdout_bytes, stderr_bytes, stdout_truncated, stderr_truncated
            while True:
                msg = await stream.read_out()
                if msg is None:
                    break
                data = msg.data
                if msg.stream == 1:
                    remaining = max_stream_bytes - stdout_bytes
                    if remaining > 0:
                        chunk = data[:remaining]
                        stdout_chunks.append(chunk)
                        stdout_bytes += len(chunk)
                    if len(data) > remaining:
                        stdout_truncated = True
                else:
                    remaining = max_stream_bytes - stderr_bytes
                    if remaining > 0:
                        chunk = data[:remaining]
                        stderr_chunks.append(chunk)
                        stderr_bytes += len(chunk)
                    if len(data) > remaining:
                        stderr_truncated = True

        timed_out = False
        try:
            # Give extra margin beyond the container-side timeout
            await asyncio.wait_for(_collect(), timeout=timeout_s + 30)
        except TimeoutError:
            timed_out = True
        finally:
            current_task = asyncio.current_task()
            if timed_out or (current_task is not None and current_task.cancelling()):
                close_fn = getattr(stream, "close", None)
                if callable(close_fn):
                    try:
                        await close_fn()
                    except Exception:
                        pass

        stdout_text = b"".join(stdout_chunks).decode("utf-8", errors="replace")
        if stdout_truncated:
            stdout_text += "\n... [stdout truncated at 8 MiB buffer limit]"
        stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")
        if stderr_truncated:
            stderr_text += "\n... [stderr truncated at 8 MiB buffer limit]"

        if timed_out:
            return ExecResult(
                exit_code=-1,
                stdout=stdout_text,
                stderr="Command timed out",
            )

        inspect = await exec_instance.inspect()
        exit_code = inspect.get("ExitCode", 0)

        return ExecResult(
            exit_code=exit_code,
            stdout=stdout_text,
            stderr=stderr_text,
        )

    async def read_file(self, path: str, *, max_bytes: int = 64 * 1024 * 1024) -> str | bytes:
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
            members = list(tar)
            if members and members[0].isdir():
                raise IsADirectoryError(f"{path} is a directory")
            for member in members:
                if member.isfile():
                    if member.size > max_bytes:
                        raise ValueError(f"File {path} exceeds maximum read limit ({max_bytes} bytes)")
                    f = tar.extractfile(member)
                    if f:
                        data = f.read(max_bytes + 1)
                        if len(data) > max_bytes:
                            raise ValueError(f"File {path} exceeds maximum read limit ({max_bytes} bytes)")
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
        """Write a file into the container via tar archive, preserving nested subdirectories."""
        if not self._container:
            raise RuntimeError("Sandbox not started")

        target = PurePosixPath(path)
        if not target.name or target.name in {".", ".."}:
            raise ValueError(f"Invalid container file path: {path!r}")
        if target.is_absolute():
            full_target = target
        else:
            full_target = PurePosixPath("/challenge/workspace") / target
        parent = full_target.parent.as_posix()
        if parent not in {"/", "/challenge", "/challenge/workspace"} and callable(
            getattr(self._container, "exec", None)
        ):
            import shlex

            await self.exec(f"mkdir -p {shlex.quote(parent)}", timeout_s=10)

        if isinstance(content, str):
            content = content.encode("utf-8")

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            info = tarfile.TarInfo(name=full_target.name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
        buf.seek(0)

        try:
            await asyncio.wait_for(
                self._container.put_archive(parent, buf.getvalue()),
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
        global _capacity_in_use
        removed = True
        if self._container:
            removed = False
            try:
                await self._container.delete(force=True)
                removed = True
            except aiodocker.exceptions.DockerError as exc:
                if exc.status == 404:
                    removed = True
                else:
                    logger.warning("Could not remove sandbox container: %s", exc)
            except Exception:
                logger.warning("Could not remove sandbox container", exc_info=True)
            if removed:
                self._container = None
                if self._tracked:
                    await _track_stop()
                    self._tracked = False

        if not removed:
            return

        try:
            if self._capacity is not None:
                self._capacity.release()
                self._capacity = None
                _capacity_in_use = max(0, _capacity_in_use - 1)
        finally:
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
