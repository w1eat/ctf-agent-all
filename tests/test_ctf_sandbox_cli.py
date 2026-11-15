from __future__ import annotations

import csv
import importlib.util
import io
import subprocess
from pathlib import Path


def _helper():
    path = Path(__file__).resolve().parents[1] / "tools" / "ctf_sandbox.py"
    spec = importlib.util.spec_from_file_location("ctf_sandbox_cli", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_start_passes_literal_mount_arguments(tmp_path, monkeypatch):
    helper = _helper()
    distfiles = tmp_path / "\u9898\u76ee, $MFT's files"
    workspace = tmp_path / "workspace with spaces"
    distfiles.mkdir()
    workspace.mkdir()
    calls = []
    monkeypatch.setattr(helper, "_run", lambda args, **kwargs: calls.append(args) or 0)

    assert helper.main([
        "start", "--run-id", "run-1", "--name", "solver-1",
        "--distfiles", str(distfiles), "--workspace", str(workspace),
    ]) == 0
    command = calls[0]
    mounts = [command[i + 1] for i, value in enumerate(command) if value == "--mount"]
    parsed = [next(csv.reader(io.StringIO(mount))) for mount in mounts]
    assert parsed[0] == ["type=bind", f"source={distfiles.resolve()}", "target=/challenge/distfiles", "readonly"]
    assert parsed[1] == ["type=bind", f"source={workspace.resolve()}", "target=/challenge/workspace"]
    assert f"{helper.RUN_LABEL}=run-1" in command


def test_exec_passes_shell_command_and_data_as_separate_arguments(monkeypatch):
    helper = _helper()
    monkeypatch.setattr(helper, "_container_id", lambda name, run: "a" * 64)
    calls = []
    monkeypatch.setattr(helper, "_run", lambda args, **kwargs: calls.append((args, kwargs)) or 7)
    script = "printf '%s\\n' \"$1\" | head -n 1"
    value = "\u9898\u76ee, $MFT's data"

    assert helper.main([
        "exec", "--run-id", "run-1", "--name", "solver-1", "--timeout", "12",
        "--command", script, "--arg", value,
    ]) == 7
    command, options = calls[0]
    assert command[-7:] == ["bash", "-o", "pipefail", "-c", script, "ctf-sandbox", value]
    assert options["timeout"] == 47


def test_exec_script_is_sent_as_stdin(tmp_path, monkeypatch):
    helper = _helper()
    monkeypatch.setattr(helper, "_container_id", lambda name, run: "b" * 64)
    script = tmp_path / "script.sh"
    script.write_bytes(b"printf '%s\\n' \"$1\"\r\n")
    calls = []
    monkeypatch.setattr(helper, "_run", lambda args, **kwargs: calls.append((args, kwargs)) or 0)

    assert helper.main([
        "exec", "--run-id", "run-1", "--name", "solver-1",
        "--script", str(script), "--arg", "$MFT",
    ]) == 0
    command, options = calls[0]
    assert command[-4:] == ["pipefail", "-s", "--", "$MFT"]
    assert options["input_data"] == b"printf '%s\\n' \"$1\"\n"

    assert helper.main([
        "exec", "--run-id", "run-1", "--name", "solver-1",
        "--script", str(script), "--raw-script", "--arg", "$MFT",
    ]) == 0
    assert calls[-1][1]["input_data"] == script.read_bytes()


def test_stop_refuses_another_run_and_removes_only_verified_id(monkeypatch, capsys):
    helper = _helper()
    container_id = "c" * 64
    owner = "different-run"

    def inspect(args, **kwargs):
        return subprocess.CompletedProcess(args, 0, stdout=f'{container_id}\t"{owner}"\n', stderr="")

    monkeypatch.setattr(helper.subprocess, "run", inspect)
    calls = []
    monkeypatch.setattr(helper, "_run", lambda args, **kwargs: calls.append(args) or 0)
    args = ["stop", "--run-id", "run-1", "--name", "solver-1"]
    assert helper.main(args) == 1
    assert "does not belong" in capsys.readouterr().err
    assert calls == []

    owner = "run-1"
    assert helper.main(args) == 0
    assert calls == [["docker", "rm", "-f", container_id]]
