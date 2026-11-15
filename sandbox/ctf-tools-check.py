#!/usr/bin/env python3
"""Check the sandbox's documented tools and generate its reference file."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULT_MANIFEST = Path(os.environ.get("CTF_TOOL_MANIFEST", "/opt/ctf/tool-manifest.json"))


def check_tools(manifest: dict, selected_categories: set[str] | None = None) -> dict:
    categories: dict[str, list[dict]] = {}
    for category, tools in manifest["categories"].items():
        if selected_categories is not None and category not in selected_categories:
            continue
        results = []
        for tool in tools:
            command = tool.get("command")
            module = tool.get("module")
            if bool(command) == bool(module):
                raise ValueError(f"{category}/{tool['name']}: specify one command or module")
            required = tool.get("required", True)
            if not isinstance(required, bool):
                raise ValueError(f"{category}/{tool['name']}: required must be a boolean")
            if command:
                found = shutil.which(command)
                result = {"name": tool["name"], "kind": "command", "target": command,
                          "available": found is not None, "path": found, "required": required}
                if not found:
                    result["reason"] = "command_not_found"
                elif "probe_args" in tool:
                    probe_args = tool["probe_args"]
                    if not isinstance(probe_args, list) or not all(isinstance(arg, str) for arg in probe_args):
                        raise ValueError(f"{category}/{tool['name']}: probe_args must be a list of strings")
                    result["probe_args"] = probe_args
                    try:
                        completed = subprocess.run(
                            [found, *probe_args], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=15, check=False,
                        )
                        result["probe_output"] = (completed.stdout or completed.stderr).strip()[:1000]
                        if completed.returncode:
                            result.update(available=False, reason="probe_failed",
                                          error=(completed.stderr or completed.stdout).strip()[-1000:])
                    except subprocess.TimeoutExpired:
                        result.update(available=False, reason="timeout", error="command probe timed out")
                    except OSError as exc:
                        result.update(available=False, reason="execution_error", error=str(exc))
            else:
                interpreter = tool.get("interpreter", sys.executable)
                result = {"name": tool["name"], "kind": "module", "target": module,
                          "available": False, "interpreter": interpreter, "required": required}
                try:
                    completed = subprocess.run(
                        [interpreter, "-c", f"import {module}"], capture_output=True,
                        text=True, encoding="utf-8", errors="replace", timeout=90, check=False,
                    )
                    result["available"] = completed.returncode == 0
                    if completed.returncode:
                        result["reason"] = "import_failed"
                        result["error"] = completed.stderr.strip()[-1000:]
                except FileNotFoundError as exc:
                    result.update(reason="interpreter_not_found", error=str(exc))
                except subprocess.TimeoutExpired as exc:
                    result.update(reason="timeout", error=str(exc))
                except OSError as exc:
                    result.update(reason="execution_error", error=str(exc))
            results.append(result)
        categories[category] = results
    architecture = platform.machine()
    ok = architecture == manifest["target_architecture"] and all(
        tool["available"] or not tool["required"] for tools in categories.values() for tool in tools
    )
    return {"ok": ok, "architecture": architecture,
            "target_architecture": manifest["target_architecture"], "categories": categories,
            "scope": {"complete": selected_categories is None, "categories": list(categories)}}


def render_reference(manifest: dict, status: dict | None = None) -> str:
    lines = ["CTF SANDBOX TOOLS", "=================", "",
             "Validated by: ctf-tools-check --json",
             f"Architecture: linux/amd64 ({manifest['target_architecture']})",
             "Distfiles: /challenge/distfiles/ (read-only)",
             "Workspace: /challenge/workspace/ (writable)", ""]
    for category, tools in manifest["categories"].items():
        lines.extend([f"== {category.upper()} =="])
        for index, tool in enumerate(tools):
            target = tool.get("command") or f"{tool.get('interpreter', 'python3')} import {tool['module']}"
            optional = ""
            if not tool.get("required", True):
                available = status is None or status["categories"][category][index]["available"]
                optional = " [optional]" if available else " [optional; unavailable]"
            lines.append(f"{tool['name']}: {target} — {tool['use']}{optional}")
        lines.append("")
    lines.extend([
        "Use python3 -m playwright install chromium only when rebuilding the image;",
        "the browser is preinstalled in the built image.",
        "Android dynamic analysis requires a reachable external device or emulator.",
        "Challenge Compose environments are started by the host manager, not inside this image.",
        "PyGhidra uses GHIDRA_INSTALL_DIR=/opt/ghidra.",
        "ML challenge Keras uses the torch backend.",
        "",
    ])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit machine-readable status")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--write-reference", type=Path, help="write /tools.txt only if all checks pass")
    parser.add_argument("--category", action="append", help="check only this category; may be repeated")
    args = parser.parse_args(argv)
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    if args.category and args.write_reference:
        parser.error("--write-reference requires a complete tool check")
    unknown = set(args.category or ()) - set(manifest["categories"])
    if unknown:
        parser.error(f"unknown categories: {', '.join(sorted(unknown))}")
    result = check_tools(manifest, set(args.category) if args.category else None)
    if args.write_reference and result["ok"]:
        args.write_reference.write_text(render_reference(manifest, result), encoding="utf-8")
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        for category, tools in result["categories"].items():
            failures = [tool["name"] for tool in tools if tool["required"] and not tool["available"]]
            optional = [tool["name"] for tool in tools if not tool["required"] and not tool["available"]]
            line = f"{category}: {'OK' if not failures else 'MISSING ' + ', '.join(failures)}"
            if optional:
                line += "; OPTIONAL MISSING " + ", ".join(optional)
            print(line)
        if result["architecture"] != result["target_architecture"]:
            print(f"architecture: expected {result['target_architecture']}, got {result['architecture']}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
