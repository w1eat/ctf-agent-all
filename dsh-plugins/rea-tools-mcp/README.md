# @local/rea-tools-mcp

A DeepSeek Harness bundle for the reverse-engineering MCP toolchain that the
Codex config (`C:\Users\15528\.codex\config.toml`) already registers. No
JavaScript: every row is configuration for `@deepseek-ai/dsh-mcp-client`.

## Rows

| Row | Server name | Client tool names | Default |
|---|---|---|---|
| `analysis-ida-mcp` | `ida` | `mcp__ida__*` (66 tools, `idalib-mcp` 1.0.0) | enabled |
| `analysis-jadx-mcp` | `jadx` | `mcp__jadx__*` (26 tools, `jadx-headless-mcp` 0.7.1) | enabled |
| `analysis-kali-mcp` | `kali` | `mcp__kali__*` (12 tools, kali_mcp 1.26.0) | enabled |
| `jadx-gui-bridge-mcp` | `jadx-gui` | `mcp__jadx-gui__*` (32 tools, JADX-AI-MCP 3.3.1) | disabled |
| `rea-win-mcp` | `rea` | `mcp__rea__*` (207 tools, REA 6.7.0) | disabled |
| `rea-linux-mcp` | `rea-linux` | `mcp__rea-linux__*` (same 207 tools via WSL) | disabled |

Commands, arguments, env, and timeouts mirror the Codex entries, except that
`uv`, `python`, and `java` use absolute paths (`E:\code\...`) so the Harness
process does not depend on PATH.

## Why jadx is headless

`jadx_mcp_server.py --jadx-port 8650` — the server both Codex and the ctf-agent
solver gateway point at — is only a bridge to a **running JADX-GUI** with the
AI MCP plugin; it has no decompiler of its own. ctf-agent hides that from the
user: `backend/solver_mcp.py` `_activate_jadx()` launches
`jadx_gui.command` with the APK, polls `get_android_manifest` for up to
`jadx_ready_timeout_seconds` (180 in `solver-mcp.local.json`), holds a
per-challenge lease, and kills the GUI afterwards. Nothing in the Harness owns
that lifecycle, so the bridge alone would just answer "Cannot connect to JADX
plugin".

This bundle instead runs `jadx-headless-mcp-0.7.1-all.jar` (the jar REA ships
for `REA_JADX_MCP_JAR`): it embeds JADX, so `mcp__jadx__load_apk` opens a file
and `mcp__jadx__unload_apk` releases it — no GUI process, no port, and it
starts in under a second. Trade-off: the headless server has no
`fetch_current_class` / `get_selected_text` / `rename_*`, which only make sense
with a GUI selection; it adds `status`, `load_apk`, `unload_apk`,
`resolve_class`, `get_inner_classes`, `get_method_body`, and
`list_resource_files` instead. Enable `jadx-gui-bridge-mcp` when GUI-attached
behavior is what you need.

## Why REA is disabled

`dsh-plugins/probe-mcp.py` measured the live servers' `tools/list` payloads
(model-visible schema + description, not the raw wire bytes):

| Server | Tools | Model-visible bytes | Rough tokens |
|---|---|---|---|
| `rea` / `rea-linux` | 207 | 816 KB (largest single tool: `compare_web_captures`, 181 KB) | ~227k |
| `ida` | 66 | 66 KB | ~18k |
| `jadx` (headless) | 26 | 12 KB | ~3k |
| `jadx-gui` (bridge, disabled) | 32 | 8 KB | ~2k |
| `kali` | 12 | 10 KB | ~3k |

`dsh-mcp-client` registers every tool a server advertises with its full input
schema (`lib/index.js` has no filtering and does not set `deferLoading`), and
the Harness sends the whole visible set each request. Two REA servers would
cost ~450k tokens per turn, so REA keeps its documented agent interface:

- CLI: `rea` 6.7.0 is on PATH (`C:\Users\15528\AppData\Roaming\npm\rea.ps1`),
  driven through the installed `reverse-engineer-anything` skill.
- Enable the MCP transport only for a dedicated session:
  set `disabled: false` on `rea-win-mcp` (or `rea-linux-mcp`) in
  [cordis.patch.yml](cordis.patch.yml) and reload the plugin.

## Prerequisites per server

- `ida`: idalib-mcp spawns a worker on a local port and needs `IDADIR` to point
  at an IDA 9.x install (`E:\CTF\ctf\reverse\IDA Professional 9.3`). Verified
  here: `mcp__ida__idb_list` returned `{"sessions":[],"count":0}`.
- `jadx`: nothing to start — the headless server carries its own decompiler and
  needs Java 17+ (`E:\code\java\jdk-21.0.7`). Verified here: `load_apk` on
  `sandbox\fixtures\TestActivity.apk` → `{"state":"LOADED","class_count":134,
  "load_duration_ms":657}`, `get_app_info` → package `tests.androguard`.
  The disabled bridge row is the one that would need a running JADX-GUI.
- `kali`: needs the remote Kali API server reachable at
  `http://192.168.218.128:5000`. When it is down, every tool returns the
  connection error and no scan runs; start the Kali VM before use.

## Verify

```
uv run --no-sync --directory E:\华为杯\AGENT\ctf-agent python -B dsh-plugins/probe-mcp.py
uv run --no-sync --directory E:\华为杯\AGENT\ctf-agent python -B dsh-plugins/probe-mcp.py rea ida
```

The script performs a real `initialize` + `tools/list` handshake over stdio and
prints tool counts and schema sizes. It is diagnostic only: it starts each
server, lists tools, and terminates it. The headless JADX server is not in that
script's table; probe it with the same `probe()` helper and
`['java.exe', '-jar', jadx-headless-mcp-0.7.1-all.jar, '--transport', 'stdio']`.

## Removal

`plugin_manager` `remove_bundle` with target `@local/rea-tools-mcp`.
