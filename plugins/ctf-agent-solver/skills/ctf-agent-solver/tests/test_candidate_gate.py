from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / "scripts" / "candidate_gate.py"


def run_gate(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=False,
    )


def write_flow(path: Path, *, status: str = "observed") -> Path:
    path.write_text(
        json.dumps(
            [
                {
                    "name": "verifier-input",
                    "source": "artifact.bin",
                    "location": "[8:24]",
                    "transform": "none",
                    "status": status,
                }
            ]
        ),
        encoding="utf-8",
    )
    return path


def register(run_dir: Path, candidate: str, role: str, flow: Path | None = None) -> None:
    args = [
        "set-candidate",
        "--run-dir",
        str(run_dir),
        "--candidate",
        candidate,
        "--role",
        role,
        "--source",
        "test",
        "--evidence",
        "observed structural value",
    ]
    if flow is not None:
        args.extend(["--data-flow", str(flow)])
    completed = run_gate(*args, cwd=run_dir)
    assert completed.returncode == 0, completed.stderr


def assessment(run_dir: Path, candidate: str) -> tuple[int, dict]:
    completed = run_gate(
        "assess",
        "--run-dir",
        str(run_dir),
        "--candidate",
        candidate,
        cwd=run_dir,
    )
    return completed.returncode, json.loads(completed.stdout)


def test_intermediate_value_cannot_be_finalized(tmp_path):
    write_flow(tmp_path / "flow.json")
    register(tmp_path, "DASCTF{intermediate}", "intermediate")
    code, result = assessment(tmp_path, "DASCTF{intermediate}")
    assert code == 3
    assert not result["answerable"]
    assert "不得当作 Flag" in result["final_text"]


def test_local_end_to_end_verifier_authorizes_delivery_candidate(tmp_path):
    flow = write_flow(tmp_path / "flow.json")
    candidate = "flag{delivery}"
    register(tmp_path, candidate, "delivery", flow)
    completed = run_gate(
        "verify",
        "--run-dir",
        str(tmp_path),
        "--candidate",
        candidate,
        "--verifier",
        "end-to-end",
        "--kind",
        "local",
        "--data-flow",
        str(flow),
        "--",
        sys.executable,
        "-c",
        f"print({candidate!r})",
        cwd=tmp_path,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    code, result = assessment(tmp_path, candidate)
    assert code == 0
    assert result["verification"] == "locally_verified"
    assert result["answerable"]


def test_failed_verifier_does_not_authorize_candidate(tmp_path):
    flow = write_flow(tmp_path / "flow.json")
    candidate = "flag{not-yet}"
    register(tmp_path, candidate, "delivery", flow)
    completed = run_gate(
        "verify",
        "--run-dir",
        str(tmp_path),
        "--candidate",
        candidate,
        "--verifier",
        "end-to-end",
        "--kind",
        "local",
        "--data-flow",
        str(flow),
        "--",
        sys.executable,
        "-c",
        f"print({candidate!r}); raise SystemExit(1)",
        cwd=tmp_path,
    )
    assert completed.returncode == 3
    code, result = assessment(tmp_path, candidate)
    assert code == 3
    assert result["verification"] == "unverified"
    assert not result["answerable"]


def test_assumed_input_blocks_final_verification(tmp_path):
    flow = write_flow(tmp_path / "flow.json", status="assumed")
    candidate = "flag{guessed}"
    register(tmp_path, candidate, "delivery", flow)
    completed = run_gate(
        "verify",
        "--run-dir",
        str(tmp_path),
        "--candidate",
        candidate,
        "--verifier",
        "end-to-end",
        "--kind",
        "local",
        "--data-flow",
        str(flow),
        "--",
        sys.executable,
        "-c",
        f"print({candidate!r})",
        cwd=tmp_path,
    )
    assert completed.returncode == 2
    assert "observed" in completed.stdout
    assert assessment(tmp_path, candidate)[0] == 3


def test_platform_acceptance_is_the_highest_confidence(tmp_path):
    flow = write_flow(tmp_path / "flow.json")
    candidate = "flag{accepted}"
    register(tmp_path, candidate, "delivery", flow)
    completed = run_gate(
        "platform-confirm",
        "--run-dir",
        str(tmp_path),
        "--candidate",
        candidate,
        "--accepted",
        "--evidence",
        "visible accepted response",
        cwd=tmp_path,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    code, result = assessment(tmp_path, candidate)
    assert code == 0
    assert result["verification"] == "platform_confirmed"


def test_duplicate_independent_command_is_not_a_second_verifier(tmp_path):
    flow = write_flow(tmp_path / "flow.json")
    candidate = "flag{independent}"
    register(tmp_path, candidate, "delivery", flow)
    def verify(verifier: str) -> subprocess.CompletedProcess[str]:
        return run_gate(
            "verify",
            "--run-dir",
            str(tmp_path),
            "--candidate",
            candidate,
            "--verifier",
            verifier,
            "--kind",
            "independent",
            "--data-flow",
            str(flow),
            "--",
            sys.executable,
            "-c",
            f"print({candidate!r})",
            cwd=tmp_path,
        )

    first = verify("first")
    second = verify("second")
    assert first.returncode == 0
    assert second.returncode == 3
    code, result = assessment(tmp_path, candidate)
    assert code == 0
    assert result["verification"] == "locally_verified"
    assert result["independent_proof_count"] == 1
