"""Start and stop the configured Android runtime without installing an APK."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from backend.android_runtime import AndroidRuntime


async def check(config_path: Path) -> None:
    config = json.loads(config_path.read_text(encoding="utf-8"))
    runtime = AndroidRuntime(config.get("android_runtime"))
    try:
        print(json.dumps(await runtime.start("runtime-smoke-test"), ensure_ascii=False), flush=True)
    finally:
        await runtime.close()
        print("Owned runtime closed", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path, nargs="?", default=Path("solver-mcp.local.json"))
    asyncio.run(check(parser.parse_args().config))


if __name__ == "__main__":
    main()
