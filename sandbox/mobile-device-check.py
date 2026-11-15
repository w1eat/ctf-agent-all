#!/usr/bin/env python3
"""Probe an explicitly selected Android device and Frida server without changing it."""

from __future__ import annotations

import argparse
import json
import subprocess


def probe(args: list[str]) -> dict:
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=15, check=False)
        return {"ok": result.returncode == 0, "output": (result.stdout + result.stderr).strip()[-2000:]}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "output": str(exc)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True, help="ADB device serial; no device is selected automatically")
    parser.add_argument("--frida-device", help="Frida device ID, if different from the ADB serial")
    parser.add_argument("--frida-remote", help="Frida remote server host:port instead of a device ID")
    args = parser.parse_args()
    adb = probe(["adb", "-s", args.serial, "get-state"])
    adb["ok"] = adb["ok"] and adb["output"] == "device"
    result = {"adb": adb, "frida": None}
    if adb["ok"]:
        frida_target = ["-H", args.frida_remote] if args.frida_remote else ["-D", args.frida_device or args.serial]
        result["frida"] = probe(["frida-ps", *frida_target])
    result["ok"] = adb["ok"] and bool(result["frida"] and result["frida"]["ok"])
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
