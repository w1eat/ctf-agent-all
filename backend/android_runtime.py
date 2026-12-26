"""On-demand ownership of one isolated Android emulator and its Frida server."""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import socket
import subprocess
import tempfile
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class _WindowsJob:
    """Kill the emulator process tree if the owning Windows process exits."""

    def __init__(self, pid: int) -> None:
        class BasicLimits(ctypes.Structure):
            _fields_ = [("per_process_time", ctypes.c_longlong), ("per_job_time", ctypes.c_longlong),
                        ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
                        ("max_working_set", ctypes.c_size_t), ("active_processes", wintypes.DWORD),
                        ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
                        ("scheduling", wintypes.DWORD)]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in (
                "read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes")]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [("basic", BasicLimits), ("io", IoCounters),
                        ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                        ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t)]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel.SetInformationJobObject.restype = wintypes.BOOL
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        self._kernel = kernel
        self._handle = kernel.CreateJobObjectW(None, None)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            limits = ExtendedLimits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel.SetInformationJobObject(self._handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                raise ctypes.WinError(ctypes.get_last_error())
            process = kernel.OpenProcess(0x0101, False, pid)
            if not process:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                if not kernel.AssignProcessToJobObject(self._handle, process):
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                kernel.CloseHandle(process)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._handle:
            self._kernel.CloseHandle(self._handle)
            self._handle = None


class AndroidRuntime:
    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = config or {}
        self._process: asyncio.subprocess.Process | None = None
        self._job: _WindowsJob | None = None
        self._owner: str | None = None
        self._log: Any = None
        self._lock = asyncio.Lock()

    @staticmethod
    def _port_free(port: int) -> bool:
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return True
            except OSError:
                return False

    async def _command(self, *args: str, timeout: float = 30, check: bool = True,
                       env: dict[str, str] | None = None, input_data: bytes | None = None) -> str:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            stdin=asyncio.subprocess.PIPE if input_data is not None else asyncio.subprocess.DEVNULL,
            env=env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(input_data), timeout)
        except BaseException:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise
        text = out.decode("utf-8", errors="replace").strip()
        if check and proc.returncode:
            raise RuntimeError(f"{Path(args[0]).name} failed ({proc.returncode}): {text[-1200:]}")
        return text

    async def _ensure_avd(self, env: dict[str, str]) -> None:
        config = self.config
        home = Path(config["avd_home"])
        name = str(config["avd_name"])
        if not name.isascii() or not name.replace("_", "").replace("-", "").isalnum():
            raise ValueError("AVD name must contain only ASCII letters, digits, underscores or hyphens")
        ini = home / f"{name}.ini"
        avd = home / f"{name}.avd"
        if ini.is_file() and avd.is_dir():
            return
        manager, package = config.get("avdmanager"), config.get("system_image")
        if not manager or not package or not Path(manager).is_file():
            raise ValueError("AVD does not exist; configure avdmanager and an installed system_image")
        package_str = str(package).strip()
        import re as _re
        if not _re.fullmatch(r"[A-Za-z0-9._;:/-]+", package_str):
            raise ValueError("Android system_image contains unsupported or unsafe characters")
        manager_str = str(Path(manager).resolve())
        avd_str = str(avd.resolve())
        for label, value in (("avdmanager", manager_str), ("avd_path", avd_str)):
            if any(ch in value for ch in ('&', '|', '>', '<', '^', '%', '!', '\r', '\n', '"')):
                raise ValueError(f"Android {label} contains unsafe shell characters")
        home.mkdir(parents=True, exist_ok=True)
        lock = home / f".{name}.create-lock"
        try:
            lock.mkdir()
        except FileExistsError as exc:
            raise RuntimeError(f"AVD creation is already in progress or left a lock: {lock}") from exc
        try:
            if ini.exists() or avd.exists():
                raise RuntimeError(f"Incomplete AVD already exists under {home}; inspect it before retrying")
            if os.name == "nt":
                # Quote package explicitly because cmd.exe treats unquoted ';' as an argument delimiter.
                cmdline = (
                    f'"{manager_str}" create avd --name {name} '
                    f'--package "{package_str}" --path "{avd_str}"'
                )
                proc = await asyncio.create_subprocess_shell(
                    cmdline,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    stdin=asyncio.subprocess.PIPE,
                    env=env,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                try:
                    out, _ = await asyncio.wait_for(proc.communicate(b"no\n"), 120)
                except BaseException:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()
                    raise
                text = out.decode("utf-8", errors="replace").strip()
                if proc.returncode:
                    raise RuntimeError(f"{Path(manager_str).name} failed ({proc.returncode}): {text[-1200:]}")
            else:
                await self._command(
                    manager_str, "create", "avd", "--name", name, "--package", package_str,
                    "--path", avd_str, timeout=120, env=env, input_data=b"no\n",
                )
            if not ini.is_file() or not avd.is_dir():
                raise RuntimeError("AVD manager did not create the expected configuration")
        finally:
            lock.rmdir()

    async def start(self, owner: str) -> dict[str, Any]:
        async with self._lock:
            if self._process and self._process.returncode is None:
                if self._owner != owner:
                    raise RuntimeError("Android runtime is owned by another challenge")
                return {"serial": self._serial, "already_running": True, "owned": True}
            await self._stop_locked()
            config = self.config
            required = ("emulator", "sdk_root", "avd_home", "avd_name", "adb", "frida_server",
                        "frida_client_package", "frida_client_module", "node")
            if any(not config.get(key) for key in required):
                raise ValueError("Android runtime configuration is incomplete; see solver-mcp.example.json")
            for key in ("emulator", "adb", "frida_server", "frida_client_package", "node"):
                if not Path(config[key]).is_file():
                    raise ValueError(f"Android runtime {key} does not exist: {config[key]}")
            if not Path(config["frida_client_module"]).is_dir():
                raise ValueError("Android runtime Frida client module does not exist")
            client_package = json.loads(Path(config["frida_client_package"]).read_text(encoding="utf-8"))
            client_version = client_package.get("version") if isinstance(client_package, dict) else None
            if not isinstance(client_version, str) or not client_version:
                raise ValueError("Frida client package does not contain a version")
            port = int(config.get("port", 5554))
            if port < 5554 or port > 5680 or port % 2:
                raise ValueError("Android emulator port must be even and between 5554 and 5680")
            if not self._port_free(port) or not self._port_free(port + 1):
                raise RuntimeError(f"Emulator ports {port}/{port + 1} are already in use")
            adb = str(config["adb"])
            self._serial = f"emulator-{port}"
            env = os.environ.copy()
            env.update({"ANDROID_HOME": str(config["sdk_root"]), "ANDROID_SDK_ROOT": str(config["sdk_root"]),
                        "ANDROID_AVD_HOME": str(config["avd_home"])})
            if config.get("java_home"):
                env["JAVA_HOME"] = str(config["java_home"])
            self._owner = owner
            try:
                await self._ensure_avd(env)
                self._log = tempfile.TemporaryFile(mode="w+b")
                self._process = await asyncio.create_subprocess_exec(
                    str(config["emulator"]), "-avd", str(config["avd_name"]), "-port", str(port),
                    "-read-only", "-no-snapshot", "-no-window", "-no-audio", "-no-boot-anim", "-no-metrics",
                    "-gpu", "swiftshader_indirect", env=env, stdout=self._log,
                    stderr=self._log,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                    start_new_session=os.name != "nt",
                )
                if os.name == "nt":
                    self._job = _WindowsJob(self._process.pid)
                deadline = time.monotonic() + float(config.get("boot_timeout_seconds", 300))
                while time.monotonic() < deadline:
                    if self._process.returncode is not None:
                        self._log.seek(0, os.SEEK_END)
                        self._log.seek(max(0, self._log.tell() - 4000))
                        output = self._log.read().decode("utf-8", errors="replace").strip()
                        raise RuntimeError(f"Android emulator exited with code {self._process.returncode}: {output}")
                    state = await self._command(adb, "-s", self._serial, "get-state", timeout=5, check=False)
                    if state.strip() == "device":
                        boot = await self._command(adb, "-s", self._serial, "shell", "getprop",
                                                   "sys.boot_completed", timeout=5, check=False)
                        if boot.strip() == "1":
                            break
                    await asyncio.sleep(2)
                else:
                    raise TimeoutError("Android emulator did not finish booting")
                await self._command(adb, "-s", self._serial, "root")
                await self._command(adb, "-s", self._serial, "wait-for-device", timeout=30)
                uid = await self._command(adb, "-s", self._serial, "shell", "id", "-u")
                if uid.strip() != "0":
                    raise RuntimeError("Android runtime requires root to isolate network and start Frida")
                # Apply guest firewall rules before any challenge APK is installed.
                await self._command(adb, "-s", self._serial, "shell", "svc", "wifi", "disable")
                await self._command(adb, "-s", self._serial, "shell", "svc", "data", "disable")
                for firewall in ("iptables", "ip6tables"):
                    await self._command(adb, "-s", self._serial, "shell", firewall,
                                        "-I", "OUTPUT", "1", "!", "-o", "lo", "-j", "DROP")
                    await self._command(adb, "-s", self._serial, "shell", firewall,
                                        "-C", "OUTPUT", "!", "-o", "lo", "-j", "DROP")
                abi = await self._command(adb, "-s", self._serial, "shell", "getprop", "ro.product.cpu.abi")
                expected_abi = str(config.get("frida_abi", "x86_64"))
                if abi.strip() != expected_abi:
                    raise RuntimeError(f"Frida server architecture {expected_abi} does not match device {abi}")
                remote = "/data/local/tmp/frida-server"
                await self._command(adb, "-s", self._serial, "push", str(config["frida_server"]), remote, timeout=90)
                await self._command(adb, "-s", self._serial, "shell", "chmod", "700", remote)
                server_version = await self._command(adb, "-s", self._serial, "shell", remote, "--version")
                if server_version.strip() != client_version:
                    raise RuntimeError(f"Frida version mismatch: server {server_version}, REA client {client_version}")
                await self._command(adb, "-s", self._serial, "shell", "sh", "-c",
                                    f"'{remote} >/dev/null 2>&1 &'", timeout=15)
                pid = ""
                for _ in range(10):
                    pid = await self._command(adb, "-s", self._serial, "shell", "pidof", "frida-server", check=False)
                    if pid.strip():
                        break
                    await asyncio.sleep(0.5)
                if not pid.strip():
                    raise RuntimeError("Frida server did not start")
                node, module = config["node"], config["frida_client_module"]
                probe = (
                    "const f=require(process.argv[1]);"
                    "(async()=>{const m=f.getDeviceManager();"
                    "const d=(await m.enumerateDevices()).find(x=>x.id===process.argv[2]);"
                    "if(!d)throw Error('Frida device not found');"
                    "await d.enumerateProcesses();await m.close();console.log('connected')})()"
                    ".catch(e=>{console.error(e.message);process.exitCode=1})"
                )
                await self._command(str(node), "-e", probe, str(module), self._serial, timeout=30)
                return {"serial": self._serial, "owned": True, "frida_server_version": server_version,
                        "frida_pid": pid.strip(), "frida_connected": True,
                        "guest_network": "wifi and mobile data disabled; non-loopback IPv4/IPv6 blocked"}
            except BaseException:
                await self._stop_locked()
                raise

    async def stop(self, owner: str) -> dict[str, Any]:
        async with self._lock:
            if self._owner and self._owner != owner:
                raise RuntimeError("Android runtime is owned by another challenge")
            running = self._process is not None
            await self._stop_locked()
            return {"stopped": running}

    async def stop_if_owned(self, challenge: str) -> dict[str, Any]:
        """Atomically stop the emulator if currently owned by this challenge or one of its workspaces."""
        async with self._lock:
            if not self._owner or not (self._owner == challenge or self._owner.startswith(challenge + "\0")):
                return {"stopped": False}
            running = self._process is not None
            await self._stop_locked()
            return {"stopped": running}

    async def close(self) -> None:
        async with self._lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        import signal

        process, job = self._process, self._job
        self._process = None
        self._job = None
        self._owner = None
        if job:
            job.close()
        elif process and process.returncode is None:
            if os.name != "nt":
                try:
                    os.killpg(os.getpgid(process.pid), signal.SIGTERM)
                except OSError:
                    process.terminate()
            else:
                process.terminate()
        if process and process.returncode is None:
            try:
                await asyncio.wait_for(process.wait(), timeout=10)
            except TimeoutError:
                if os.name != "nt":
                    try:
                        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                    except OSError:
                        process.kill()
                else:
                    process.kill()
                await process.wait()
        if self._log:
            self._log.close()
            self._log = None
