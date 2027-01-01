"""CLI entrypoint for launching the CTCO Web UI & coordinator control plane."""

from __future__ import annotations

import os
import webbrowser

import click
import uvicorn
from rich.console import Console

console = Console()

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


@click.command()
@click.option("--host", default="127.0.0.1", help="Bind host (loopback recommended)")
@click.option("--port", default=8787, type=int, help="Port for CTCO Web UI & API")
@click.option("--open-browser", is_flag=True, help="Open the Web UI in your default browser")
@click.option(
    "--allow-remote-exec",
    is_flag=True,
    help="Allow run_shell/write_workspace_file when binding to a non-loopback host (unsafe on untrusted networks)",
)
@click.option(
    "--ui-token",
    default="",
    help="Require access token on all /api/* requests (can also be set via CTCO_UI_TOKEN)",
)
def main(host: str, port: int, open_browser: bool, allow_remote_exec: bool, ui_token: str) -> None:
    """Start the CTCO conversational Web UI & coordinator control plane."""
    if ui_token.strip():
        os.environ["CTCO_UI_TOKEN"] = ui_token.strip()
    active_token = os.environ.get("CTCO_UI_TOKEN", "").strip()
    is_remote_bind = host.strip().lower() not in _LOOPBACK_HOSTS
    if is_remote_bind and not allow_remote_exec:
        os.environ["CTCO_DISABLE_LOCAL_EXEC"] = "1"
        console.print(
            "[yellow]安全保护：非本机监听模式已自动禁用 run_shell / write_workspace_file"
            "（如需远程执行请显式附加 --allow-remote-exec）。[/yellow]"
        )
    else:
        os.environ.pop("CTCO_DISABLE_LOCAL_EXEC", None)
    if is_remote_bind and not active_token:
        console.print(
            "[yellow]安全提示：当前监听在非本机地址且未配置 CTCO_UI_TOKEN / --ui-token，"
            "建议在局域网联调时启用访问口令保护。[/yellow]"
        )
    url = f"http://{host}:{port}"
    console.print(f"[bold cyan]CTCO Web UI[/bold cyan] starting on [green]{url}[/green]")
    if open_browser:
        webbrowser.open(f"{url}?token={active_token}" if active_token else url)
    uvicorn.run("backend.web.app:create_app", factory=True, host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
