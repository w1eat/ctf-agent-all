"""SDK-agnostic tool logic — pure async functions, no Pydantic AI types."""

import json
import logging
import re
import shlex
import tempfile
import uuid
from pathlib import Path

import httpx

MAX_OUTPUT = 24_000
SPILL_THRESHOLD = 12_000
_SAFE_PTY_SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
logger = logging.getLogger(__name__)
_REJECTION_REVIEW = (
    "\n[review] This verdict concerns the exact submitted candidate. "
    "Recheck its derivation and a competing explanation; do not discard an entire clue solely from this result."
)


def exact_flag_confirmed(platform, challenge_name: str, flag: str, status: str) -> bool:
    """An already-solved challenge alone does not confirm the submitted value."""
    if status == "correct":
        return True
    if status == "already_solved":
        getter = getattr(platform, "get_confirmed_flag", None)
        if callable(getter):
            try:
                return getter(challenge_name) == flag.strip()
            except Exception:
                logger.warning("Could not check the previously confirmed flag for %s", challenge_name, exc_info=True)
    return False


def _truncate(text: str, limit: int = MAX_OUTPUT) -> str:
    if len(text) <= limit:
        return text
    head_len = int(limit * 0.65)
    tail_len = max(1000, int(limit * 0.28))
    lines = text.split("\n")
    return (
        f"{text[:head_len]}\n\n"
        f"... [truncated middle — {len(text)} total chars, {len(lines)} lines] ...\n\n"
        f"{text[-tail_len:]}"
    )


async def _spill_or_truncate(sandbox, text: str, prefix: str = "bash", limit: int = SPILL_THRESHOLD) -> str:
    """Persist oversized output inside /challenge/workspace/.tool_outputs/ and return head + tail + path."""
    if len(text) <= limit:
        return text
    lines = text.split("\n")
    spill_path = f"/challenge/workspace/.tool_outputs/{prefix}_{uuid.uuid4().hex[:10]}.txt"
    spilled = False
    if sandbox is not None and callable(getattr(sandbox, "write_file", None)):
        try:
            if callable(getattr(sandbox, "exec", None)):
                await sandbox.exec("mkdir -p /challenge/workspace/.tool_outputs", timeout_s=5)
            await sandbox.write_file(spill_path, text)
            spilled = True
        except Exception:
            spilled = False
    if not spilled:
        if len(text) <= MAX_OUTPUT:
            return text
        return f"{text[:MAX_OUTPUT]}\n... [truncated {len(text) - MAX_OUTPUT} chars]"
    note = (
        f"full output ({len(text)} chars, {len(lines)} lines) saved to {spill_path} — "
        f"use read_file(path={spill_path!r}, start_line=..., end_line=...) to inspect"
    )
    head_len = max(2000, int(limit * 0.6))
    tail_len = max(1500, int(limit * 0.3))
    return f"{text[:head_len]}\n\n... [{note}] ...\n\n{text[-tail_len:]}"


async def do_bash(sandbox, command: str, timeout_seconds: int = 60) -> str:
    result = await sandbox.exec(command, timeout_s=timeout_seconds)
    from backend.writeup_evidence import observe_execution

    observe_execution(result)
    parts: list[str] = []
    if result.stdout:
        parts.append(result.stdout)
    if result.stderr:
        parts.append(f"[stderr]\n{result.stderr}")
    if result.exit_code != 0:
        parts.append(f"[exit {result.exit_code}]")
    out = "\n".join(parts).strip() or "(no output)"
    return await _spill_or_truncate(sandbox, out, prefix="bash", limit=SPILL_THRESHOLD)


async def do_read_file(
    sandbox,
    path: str,
    start_line: int | None = None,
    end_line: int | None = None,
) -> str:
    try:
        data = await sandbox.read_file(path)
    except Exception as e:
        return f"Error reading file: {e}"

    if isinstance(data, bytes):
        sample = data[:4096]
        non_text = sum(
            1
            for b in sample
            if b == 0 or (b < 9 and b not in (7, 8)) or (9 < b < 13) or (13 < b < 32 and b != 27)
        )
        if len(sample) > 0 and non_text / len(sample) > 0.05:
            return (
                f"Binary file ({len(data)} bytes) — use bash to inspect it:\n"
                f"  file {path}\n"
                f"  xxd {path} | head -40\n"
                f"  strings {path}\n"
                f"  exiftool {path}\n"
                f"  binwalk {path}"
            )
        text = data.decode("utf-8", errors="replace")
    elif isinstance(data, str):
        text = data
    else:
        return str(data)

    if start_line is not None or end_line is not None:
        all_lines = text.splitlines()
        total = len(all_lines)
        s = max(1, int(start_line or 1))
        e = min(total, int(end_line or (s + 200 - 1)))
        if s > total:
            return f"(file has {total} lines; start_line={s} is past EOF)"
        numbered = [f"{ln}: {all_lines[ln - 1]}" for ln in range(s, max(s, e + 1))]
        header = f"[{path} lines {s}-{e} of {total}]\n"
        return _truncate(header + "\n".join(numbered))

    return _truncate(text)


async def do_write_file(sandbox, path: str, content: str) -> str:
    try:
        await sandbox.write_file(path, content)
        return f"Written {len(content)} bytes to {path}"
    except Exception as e:
        return f"Error writing file: {e}"


async def do_patch_file(
    sandbox,
    path: str,
    old_text: str,
    new_text: str,
    replace_all: bool = False,
) -> str:
    """Apply an exact local substring replacement to a text file inside the sandbox."""
    if not old_text:
        return "Error patching file: old_text must not be empty."
    try:
        raw = await sandbox.read_file(path)
    except Exception as e:
        return f"Error reading file for patch: {e}"
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    count = text.count(old_text)
    if count == 0:
        return f"Error patching {path}: old_text not found."
    if count > 1 and not replace_all:
        return (
            f"Error patching {path}: old_text matched {count} times; "
            "include more surrounding context or pass replace_all=True."
        )
    updated = text.replace(old_text, new_text) if replace_all else text.replace(old_text, new_text, 1)
    try:
        await sandbox.write_file(path, updated)
    except Exception as e:
        return f"Error writing patched file: {e}"
    replaced = count if replace_all else 1
    return f"Patched {path} ({replaced} replacement(s), now {len(updated)} bytes)."


def _validate_pty_session(session_id: str) -> str:
    sid = (session_id or "").strip()
    if not _SAFE_PTY_SESSION_RE.fullmatch(sid):
        raise ValueError("session_id must match [A-Za-z0-9_-]{1,32}")
    return f"ctco_{sid}"


async def do_pty_start(sandbox, session_id: str, command: str = "bash") -> str:
    """Start a persistent interactive tmux terminal session inside the sandbox (gdb/nc/REPL)."""
    try:
        tmux_name = _validate_pty_session(session_id)
    except ValueError as exc:
        return f"PTY error: {exc}"
    cmd = (command or "bash").strip()
    check = await sandbox.exec("command -v tmux >/dev/null 2>&1", timeout_s=5)
    if check.exit_code != 0:
        return "PTY unavailable: tmux is not installed in this container; use bash or python pexpect."
    q_name = shlex.quote(tmux_name)
    q_cmd = shlex.quote(cmd)
    res = await sandbox.exec(
        f"tmux kill-session -t {q_name} 2>/dev/null || true; "
        f"tmux new-session -d -s {q_name} -c /challenge/workspace {q_cmd} && sleep 0.3 && "
        f"tmux capture-pane -pt {q_name} -S -80",
        timeout_s=15,
    )
    if res.exit_code != 0:
        return f"PTY start failed: {res.stderr.strip() or res.stdout.strip()}"
    out = res.stdout.strip() or "(session started, no initial output)"
    return f"[PTY `{session_id}` started]\n{_truncate(out, 8000)}"


async def do_pty_write(
    sandbox,
    session_id: str,
    input_text: str,
    press_enter: bool = True,
    wait_seconds: float = 0.5,
) -> str:
    """Send input to a running persistent PTY session and capture updated pane output."""
    try:
        tmux_name = _validate_pty_session(session_id)
    except ValueError as exc:
        return f"PTY error: {exc}"
    q_name = shlex.quote(tmux_name)
    q_text = shlex.quote(input_text)
    wait_s = max(0.05, min(float(wait_seconds or 0.5), 10.0))
    enter_part = f" && tmux send-keys -t {q_name} Enter" if press_enter else ""
    res = await sandbox.exec(
        f"tmux send-keys -t {q_name} -l -- {q_text}{enter_part} && sleep {wait_s:.2f} && "
        f"tmux capture-pane -pt {q_name} -S -150",
        timeout_s=max(15, int(wait_s) + 10),
    )
    if res.exit_code != 0:
        return f"PTY write failed (is session `{session_id}` active?): {res.stderr.strip()}"
    out = res.stdout.strip() or "(no visible output)"
    return await _spill_or_truncate(sandbox, out, prefix=f"pty_{session_id}", limit=8000)


async def do_pty_read(sandbox, session_id: str, tail_lines: int = 150) -> str:
    """Read recent output from a running persistent PTY session."""
    try:
        tmux_name = _validate_pty_session(session_id)
    except ValueError as exc:
        return f"PTY error: {exc}"
    n_lines = max(20, min(int(tail_lines or 150), 1000))
    q_name = shlex.quote(tmux_name)
    res = await sandbox.exec(f"tmux capture-pane -pt {q_name} -S -{n_lines}", timeout_s=10)
    if res.exit_code != 0:
        return f"PTY read failed (session `{session_id}` not found): {res.stderr.strip()}"
    out = res.stdout.strip() or "(empty pane)"
    return await _spill_or_truncate(sandbox, out, prefix=f"pty_{session_id}", limit=8000)


async def do_pty_close(sandbox, session_id: str) -> str:
    """Close a persistent PTY session inside the sandbox."""
    try:
        tmux_name = _validate_pty_session(session_id)
    except ValueError as exc:
        return f"PTY error: {exc}"
    q_name = shlex.quote(tmux_name)
    res = await sandbox.exec(f"tmux kill-session -t {q_name}", timeout_s=10)
    if res.exit_code != 0:
        return f"PTY session `{session_id}` was already closed."
    return f"PTY session `{session_id}` closed."


async def do_list_files(sandbox, path: str = "/challenge/distfiles") -> str:
    result = await sandbox.exec(f"ls -la {shlex.quote(path)}")
    out = result.stdout.strip()
    if result.exit_code != 0:
        return result.stderr.strip() or f"Error listing {path}"
    return out or f"{path} is empty."


async def do_submit_flag(platform, challenge_name: str, flag: str, rejection_fn=None) -> tuple[str, bool]:
    """Submit a flag. Returns (display_message, is_confirmed)."""
    flag = flag.strip()
    if not flag:
        return "Empty flag — nothing to submit.", False

    if not getattr(platform, "browser_submission", False):
        return (
            "Flag submission is disabled for this platform. Use --platform auto; "
            "all submissions must go through Playwright MCP.",
            False,
        )

    try:
        result = await platform.submit_flag(challenge_name, flag)
        is_confirmed = exact_flag_confirmed(platform, challenge_name, flag, result.status)
        if result.status == "incorrect" and rejection_fn is not None:
            try:
                await rejection_fn(flag, result.display)
            except Exception:
                logger.exception("Could not record rejected candidate")
        display = result.display + (_REJECTION_REVIEW if result.status == "incorrect" else "")
        if result.status == "already_solved" and not is_confirmed:
            display = (
                "SUBMISSION_OUTCOME_UNKNOWN — " + display
                + " The solved state does not confirm this exact candidate."
            )
        return display, is_confirmed
    except Exception as e:
        return f"submit_flag error: {e}", False


async def do_submit_artifact(platform, sandbox, challenge_name: str, files: dict[str, str],
                             values: dict[str, str], no_submit: bool = False,
                             uploads: dict[str, str] | None = None) -> str:
    """Read named text artifacts from the solver sandbox and submit them without truncation."""
    if no_submit:
        return "DRY RUN — artifact not submitted."
    submit = getattr(platform, "submit_artifact", None)
    if not callable(submit):
        return "Artifact submission is not supported by this platform adapter."
    uploads = uploads or {}
    if set(files) & set(values) or (set(files) | set(values)) & set(uploads):
        return "Artifact field names must not appear in both files and values."
    fields = dict(values)
    try:
        for name, path in files.items():
            if not path.startswith("/challenge/workspace/") or ".." in path.split("/"):
                raise ValueError("Artifact files must be under /challenge/workspace")
            data = await sandbox.read_file(path)
            if isinstance(data, bytes):
                data = data.decode("utf-8")
            if len(data.encode("utf-8")) > 1_000_000:
                raise ValueError("Artifact exceeds 1 MB")
            fields[name] = data
        staging_root = getattr(getattr(platform, "browser", None), "download_dir", None)
        if uploads and staging_root is not None:
            Path(staging_root).mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="ctf-submit-", dir=str(staging_root) if uploads and staging_root else None) as directory:
            staged = {}
            for index, (name, path) in enumerate(uploads.items()):
                if not path.startswith("/challenge/workspace/") or ".." in path.split("/"):
                    raise ValueError("Upload files must be under /challenge/workspace")
                data = await sandbox.read_file(path)
                raw = data.encode("utf-8") if isinstance(data, str) else data
                if len(raw) > 50_000_000:
                    raise ValueError("Upload exceeds 50 MB")
                from pathlib import PurePosixPath

                safe_name = PurePosixPath(path).name
                if not safe_name or safe_name in {".", ".."} or "\\" in safe_name:
                    raise ValueError("Invalid upload filename")
                destination = Path(directory) / str(index) / safe_name
                destination.parent.mkdir()
                destination.write_bytes(raw)
                staged[name] = str(destination)
            result = await submit(challenge_name, fields, staged) if staged else await submit(challenge_name, fields)
        return result.display
    except Exception as exc:
        return f"submit_artifact error: {exc}"


async def do_confirm_submission(
    platform, challenge_name: str, flag: str, accepted: bool, reason: str, rejection_fn=None
) -> tuple[str, bool]:
    """Record an Agent judgment after browser evidence was returned."""
    if not getattr(platform, "browser_submission", False):
        return "Flag confirmation is disabled for this platform.", False
    try:
        result = await platform.confirm_submission(challenge_name, flag, accepted, reason)
        if result.status == "incorrect" and rejection_fn is not None:
            try:
                await rejection_fn(flag, result.display)
            except Exception:
                logger.exception("Could not record rejected candidate")
        display = result.display + (_REJECTION_REVIEW if result.status == "incorrect" else "")
        is_confirmed = accepted and exact_flag_confirmed(platform, challenge_name, flag, result.status)
        if result.status == "already_solved" and not is_confirmed:
            display = (
                "SUBMISSION_OUTCOME_UNKNOWN — " + display
                + " The solved state does not confirm this exact candidate."
            )
        return display, is_confirmed
    except Exception as e:
        return f"confirm_submission error: {e}", False


def _is_blocked_ip(raw_ip: str) -> bool:
    import ipaddress

    try:
        ip = ipaddress.ip_address(raw_ip)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    cgnat = ipaddress.ip_network("100.64.0.0/10")
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
        or (isinstance(ip, ipaddress.IPv4Address) and ip in cgnat)
    )


def _is_internal_url(url: str) -> bool:
    import socket
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"}:
        return True
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host:
        return True
    if host in {"localhost", "host.docker.internal", "metadata.google.internal"} or host.endswith(".local"):
        return True
    if _is_blocked_ip(host):
        return True
    # Reject obfuscated integer/hex/octal IPv4 literals (e.g. 2130706433, 0x7f000001, 0177.0.0.1).
    try:
        if host.startswith("0x") or host.isdigit():
            import ipaddress

            int_val = int(host, 0)
            if 0 <= int_val <= 0xFFFFFFFF:
                return _is_blocked_ip(str(ipaddress.IPv4Address(int_val)))
        if all(part.isdigit() or part.startswith("0x") for part in host.split(".")) and len(host.split(".")) <= 4:
            packed = socket.inet_aton(host)
            return _is_blocked_ip(socket.inet_ntoa(packed))
    except (OSError, ValueError):
        pass
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme.lower() == "https" else 80))
    except OSError:
        return False
    for info in infos:
        addr = info[4][0]
        if isinstance(addr, str) and _is_blocked_ip(addr):
            return True
    return False


async def do_web_fetch(url: str, method: str = "GET", body: str = "") -> str:
    import asyncio
    from urllib.parse import urljoin

    max_bytes = 256 * 1024
    max_redirects = 5
    current_url = url
    if await asyncio.to_thread(_is_internal_url, current_url):
        return "Fetch error: access to internal/private networks is blocked."
    try:
        # verify=False: CTF challenge services often use self-signed certs
        async with httpx.AsyncClient(verify=False, timeout=30.0, follow_redirects=False) as client:
            for _ in range(max_redirects + 1):
                async with client.stream(
                    method,
                    current_url,
                    content=body or None,
                    headers={"User-Agent": "Mozilla/5.0"},
                ) as resp:
                    if resp.status_code in {301, 302, 303, 307, 308} and resp.headers.get("location"):
                        next_url = urljoin(current_url, resp.headers["location"])
                        if await asyncio.to_thread(_is_internal_url, next_url):
                            return "Fetch error: redirect to internal/private network is blocked."
                        current_url = next_url
                        if resp.status_code == 303:
                            method = "GET"
                            body = ""
                        continue
                    chunks: list[bytes] = []
                    total_read = 0
                    truncated = False
                    async for chunk in resp.aiter_bytes():
                        remaining = max_bytes - total_read
                        if remaining > 0:
                            chunks.append(chunk[:remaining])
                            total_read += min(len(chunk), remaining)
                        if len(chunk) > remaining:
                            truncated = True
                            break
                    text = b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")
                    prefix = f"HTTP {resp.status_code} {resp.reason_phrase}\n{'─' * 40}\n"
                    if len(text) > 20_000:
                        text = text[:20_000] + f"\n... [truncated at 20000 chars, read {total_read} bytes]"
                    elif truncated:
                        text += f"\n... [truncated at {max_bytes} byte limit]"
                    return prefix + text
            return f"Fetch error: exceeded {max_redirects} redirects."
    except Exception as e:
        return f"Fetch error: {e}"


async def do_webhook_create() -> str:
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post("https://webhook.site/token")
            if resp.status_code != 200:
                return f"webhook.site error: HTTP {resp.status_code}"
            data = resp.json()
            return json.dumps({"uuid": data["uuid"], "url": f"https://webhook.site/{data['uuid']}"})
    except Exception as e:
        return f"webhook_create error: {e}"


async def do_webhook_get_requests(uuid: str) -> str:
    import re

    cleaned = str(uuid).strip()
    if not re.fullmatch(r"[A-Za-z0-9-]{8,64}", cleaned):
        return "webhook_get_requests error: invalid webhook UUID format"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(f"https://webhook.site/token/{cleaned}/requests")
            if resp.status_code != 200:
                return f"webhook.site error: HTTP {resp.status_code}"
            data = resp.json()
            if not data.get("data"):
                return "No requests received yet."
            out = json.dumps(data["data"], indent=2)
            return out[:8000] if len(out) > 8000 else out
    except Exception as e:
        return f"webhook_get_requests error: {e}"


async def do_check_findings(message_bus, model_spec: str) -> str:
    """Get unread findings from sibling solvers."""
    if not message_bus:
        return "No message bus available."
    findings = await message_bus.check(model_spec)
    if not findings:
        return "No new findings from other agents."
    return message_bus.format_unread(findings)


# Image constants (shared with vision wrapper)
IMAGE_EXTS_FOR_VISION: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".tiff": "image/tiff",
    ".tif": "image/tiff",
    ".webp": "image/webp",
}

IMAGE_MAGIC: dict[str, list[int]] = {
    "image/png": [0x89, 0x50, 0x4E, 0x47],
    "image/jpeg": [0xFF, 0xD8, 0xFF],
    "image/gif": [0x47, 0x49, 0x46],
    "image/bmp": [0x42, 0x4D],
    "image/webp": [0x52, 0x49, 0x46, 0x46],
}

MAX_IMAGE_BYTES = 4 * 1024 * 1024  # 4 MB


def _has_valid_magic(data: bytes, mime_type: str) -> bool:
    magic = IMAGE_MAGIC.get(mime_type)
    if not magic:
        return True
    return all(i < len(data) and data[i] == b for i, b in enumerate(magic))


async def do_view_image(sandbox, filename: str, use_vision: bool) -> tuple[bytes, str] | str:
    """Returns (image_bytes, media_type) on success, or error string."""
    from pathlib import PurePosixPath

    # Strip leading path if model passes full container path
    basename = PurePosixPath(filename).name
    ext = PurePosixPath(basename).suffix.lower()
    mime_type = IMAGE_EXTS_FOR_VISION.get(ext)
    if not mime_type:
        return f"Not a supported image type: {filename}"

    if not use_vision:
        return "Vision not available for this model. Use bash tools (steghide, zsteg, exiftool, strings) instead."

    # Try the filename as-is first (if it's an absolute path), then search standard dirs
    search_paths = []
    if filename.startswith("/"):
        search_paths.append(filename)
    search_paths.extend([f"/challenge/distfiles/{basename}", f"/challenge/workspace/{basename}"])

    for path in search_paths:
        try:
            data = await sandbox.read_file_bytes(path)
            if not _has_valid_magic(data, mime_type):
                return (
                    "Cannot load image: file appears invalid or corrupted. "
                    "Fix the magic bytes in the sandbox first, save to /challenge/workspace/, "
                    "then call view_image again."
                )
            if len(data) > MAX_IMAGE_BYTES:
                return (
                    f"Image too large for vision ({len(data) / 1024 / 1024:.1f} MB > 4 MB limit). "
                    "Use bash tools (steghide, zsteg, binwalk, exiftool, strings, xxd) instead."
                )
            return (data, mime_type)
        except Exception:
            continue

    return f"File not found: {filename} (searched: {', '.join(search_paths)})"
