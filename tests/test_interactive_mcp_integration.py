"""Optional local browser integration using an explicitly supplied Playwright MCP CLI."""

import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from backend.config import Settings
from backend.platforms.browser_mcp import BrowserAutoPlatformAdapter


PAGE = b"""<!doctype html><html><body>
<textarea id="message"></textarea><button id="send" onclick="send()">Send</button>
<div id="replies"></div><input id="flag"><button id="submit" onclick="submitFlag()">Submit</button>
<div id="result"></div><script>
function send() { const e = document.createElement('div'); e.className='assistant';
e.textContent='flag{local_fixture}'; document.querySelector('#replies').appendChild(e); }
function submitFlag() { document.querySelector('#result').textContent =
document.querySelector('#flag').value === 'flag{local_fixture}' ? 'Accepted' : 'Rejected'; }
</script></body></html>"""


@pytest.mark.asyncio
async def test_local_browser_chat_and_verdict(tmp_path):
    cli = os.environ.get("CTF_AGENT_MCP_TEST_CLI")
    node = shutil.which("node")
    if not cli or not node:
        pytest.skip("Set CTF_AGENT_MCP_TEST_CLI to the installed Playwright MCP CLI")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(PAGE)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"
    settings = Settings(
        platform_url=url, browser_profile_dir=str(tmp_path / "profile"),
        browser_download_dir=str(tmp_path / "downloads"),
        platform_recipe_dir=str(tmp_path / "recipes"),
        challenge_state_db_path=str(tmp_path / "state.sqlite3"),
        playwright_mcp_command=node, playwright_mcp_args=[cli], playwright_headless=True,
        platform_login=False, _env_file=None,
    )
    adapter = BrowserAutoPlatformAdapter(settings, str(tmp_path / "challenges"), allow_submit=True)
    adapter.save_recipe({
        "platform_origin": url, "challenge_id": "1", "kind": "interactive", "steps": [],
        "success_markers": ["Accepted"], "failure_markers": ["Rejected"],
        "interaction": {"page_url": url + "/", "message_input": "#message", "send_button": "#send",
                        "assistant_reply": ".assistant", "flag_input": "#flag", "flag_submit": "#submit",
                        "poll_interval_seconds": 0.2, "timeout_seconds": 10},
    })
    try:
        await adapter.start()
        reply = await adapter.interact_challenge("1", "hello", role="primary_analysis")
        assert reply["status"] == "complete", reply
        assert reply["reply"] == "flag{local_fixture}"
        result = await adapter.submit_flag("1", "flag{local_fixture}")
        assert result.status == "pending"
        confirmed = await adapter.confirm_submission("1", "flag{local_fixture}", True, "Accepted")
        assert confirmed.status == "correct"
    finally:
        await adapter.browser.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
