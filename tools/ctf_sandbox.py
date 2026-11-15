"""Start and use labeled CTF solver containers without a host shell."""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import subprocess
import sys
from pathlib import Path

RUN_LABEL = "io.ctf-agent.solver.run"
NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
CONTAINER_ID_PATTERN = re.compile(r"^[0-9a-f]{12,64}$")


def _name(value: str) -> str:
    if not NAME_PATTERN.fullmatch(value):
        raise argparse.ArgumentTypeError("use letters, digits, '.', '_' or '-' in names and run IDs")
    return value


def _positive_seconds(value: str) -> int:
    try:
        seconds = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timeout must be a positive number of seconds") from exc
    if seconds < 1:
        raise argparse.ArgumentTypeError("timeout must be a positive number of seconds")
    return seconds


def _path(value: str, *, directory: bool) -> Path:
    path = Path(value).expanduser().resolve(strict=True)
    if directory and not path.is_dir():
        raise ValueError(f"not a directory: {path}")
    if not directory and not path.is_file():
        raise ValueError(f"not a file: {path}")
    return path


def _bind(source: Path, target: str, *, readonly: bool) -> str:
    # Docker parses --mount as CSV even when the host passes one argument.
    fields = ["type=bind", f"source={source}", f"target={target}"]
    if readonly:
        fields.append("readonly")
    buffer = io.StringIO(newline="")
    csv.writer(buffer, lineterminator="\n").writerow(fields)
    return buffer.getvalue().removesuffix("\n")


def _container_id(name: str, run_id: str) -> str:
    template = '{{.Id}}\t{{json (index .Config.Labels "' + RUN_LABEL + '")}}'
    result = subprocess.run(
        ["docker", "inspect", "--type", "container", "--format", template, name],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"cannot inspect container {name}")
    container_id, separator, label = result.stdout.strip().partition("\t")
    if not separator or not CONTAINER_ID_PATTERN.fullmatch(container_id):
        raise RuntimeError(f"unexpected Docker inspect output for {name}")
    try:
        owner = json.loads(label)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"invalid Docker run label for {name}") from exc
    if owner != run_id:
        raise RuntimeError(f"container {name} does not belong to run {run_id}")
    return container_id


def _run(args: list[str], *, input_data: bytes | None = None, timeout: int | None = None) -> int:
    result = subprocess.run(args, input=input_data, timeout=timeout, check=False)
    return result.returncode


def _start(args: argparse.Namespace) -> int:
    distfiles = _path(args.distfiles, directory=True)
    workspace = _path(args.workspace, directory=True)
    if not args.image or args.image.startswith("-"):
        raise ValueError("invalid image name")
    command = [
        "docker", "run", "-d", "--init", "--pull=never", "--name", args.name,
        "--label", f"{RUN_LABEL}={args.run_id}", "--workdir", "/challenge",
        "--mount", _bind(distfiles, "/challenge/distfiles", readonly=True),
        "--mount", _bind(workspace, "/challenge/workspace", readonly=False),
    ]
    if args.metadata:
        metadata = _path(args.metadata, directory=False)
        command.extend(["--mount", _bind(metadata, "/challenge/metadata.yml", readonly=True)])
    if args.network:
        command.extend(["--network", args.network])
    if args.debug:
        command.extend(["--cap-add", "SYS_PTRACE", "--security-opt", "seccomp=unconfined"])
    if args.gpus:
        command.extend(["--gpus", args.gpus])
    command.extend([args.image, "sleep", "infinity"])
    return _run(command, timeout=120)


def _exec(args: argparse.Namespace) -> int:
    if args.command is not None and args.raw_script:
        raise ValueError("--raw-script requires --script or --stdin")
    container_id = _container_id(args.name, args.run_id)
    command = [
        "docker", "exec", "-i", container_id, "timeout", "--signal=KILL",
        "--kill-after=5", str(args.timeout), "bash", "-o", "pipefail",
    ]
    input_data = None
    if args.command is not None:
        command.extend(["-c", args.command, "ctf-sandbox", *args.arg])
    else:
        input_data = sys.stdin.buffer.read() if args.stdin else _path(args.script, directory=False).read_bytes()
        if not args.raw_script:
            input_data = input_data.replace(b"\r\n", b"\n")
        command.extend(["-s", "--", *args.arg])
    return _run(command, input_data=input_data, timeout=args.timeout + 35)


def _stop(args: argparse.Namespace) -> int:
    container_id = _container_id(args.name, args.run_id)
    return _run(["docker", "rm", "-f", container_id], timeout=60)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="action", required=True)
    start = subparsers.add_parser("start", help="start a labeled solver container")
    start.add_argument("--name", required=True, type=_name)
    start.add_argument("--run-id", required=True, type=_name)
    start.add_argument("--distfiles", required=True)
    start.add_argument("--workspace", required=True)
    start.add_argument("--metadata")
    start.add_argument("--image", default="ctf-sandbox")
    start.add_argument("--network")
    start.add_argument("--debug", action="store_true")
    start.add_argument("--gpus")
    start.set_defaults(handler=_start)

    execute = subparsers.add_parser("exec", help="execute Bash inside a solver container")
    execute.add_argument("--name", required=True, type=_name)
    execute.add_argument("--run-id", required=True, type=_name)
    execute.add_argument("--timeout", type=_positive_seconds, default=300)
    execute.add_argument("--arg", action="append", default=[], help="positional argument to the script")
    execute.add_argument("--raw-script", action="store_true", help="preserve CRLF in script input")
    source = execute.add_mutually_exclusive_group(required=True)
    source.add_argument("--command", help="Bash command; use --arg for data")
    source.add_argument("--script", help="host path to a Bash script")
    source.add_argument("--stdin", action="store_true", help="read the Bash script from standard input")
    execute.set_defaults(handler=_exec)

    stop = subparsers.add_parser("stop", help="remove a container belonging to this run")
    stop.add_argument("--name", required=True, type=_name)
    stop.add_argument("--run-id", required=True, type=_name)
    stop.set_defaults(handler=_stop)
    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"ctf-sandbox: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
