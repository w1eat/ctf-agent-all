# dsh-plugins

Two DeepSeek Harness bundles that bring this machine's CTF/RE toolchain into the
Harness profile, plus the diagnostic scripts that were used to verify it.

| Path | What it is |
|---|---|
| [`ctf-agent-solver/`](ctf-agent-solver/README.md) | `@local/ctf-agent-solver`: the Codex plugin `ctf-agent-solver` 1.0.0 (skill + `ctf-android-runtime` MCP server) |
| [`rea-tools-mcp/`](rea-tools-mcp/README.md) | `@local/rea-tools-mcp`: IDA, JADX, and Kali MCP servers active; REA Windows/WSL rows present but disabled |
| [`probe-mcp.py`](probe-mcp.py) | Starts any of the configs below, performs a real `initialize` + `tools/list` handshake, and prints tool counts and schema sizes |
| [`extract-asar.py`](extract-asar.py) | Copies one file out of `app.asar` (the Harness ships as an asar archive, which shell tools cannot read) |

## Install / update

```
plugin_manager  install_bundle  target=<absolute directory of the bundle>
```

Both bundles are linked into the profile (`C:\Users\15528\.dsh\profiles\desktop`),
so editing a file here and reloading the plugin is enough; removing one is
`plugin_manager` `remove_bundle`.

## Model cost of MCP servers

`dsh-mcp-client` registers every tool a server advertises, with its full input
schema, and the Harness sends the visible set on every request. Nothing filters
it (`lib/index.js` has no filter option and does not set `deferLoading`), so a
server's schema size is a per-turn cost. Measured with `probe-mcp.py`:

| Server | Tools | Model-visible bytes | Rough tokens |
|---|---|---|---|
| `ctf-android-runtime` | 2 | 1 KB | <1k |
| `ida` | 66 | 66 KB | ~18k |
| `jadx` (headless) | 26 | 12 KB | ~3k |
| `kali` | 12 | 10 KB | ~3k |
| `rea` / `rea-linux` (disabled) | 207 | 816 KB each | ~227k each |

Add a server here only after measuring it; for REA the CLI plus the installed
`reverse-engineer-anything` skill is the cheaper interface.

## Prerequisites

- IDA: `IDADIR` env var in the row must point at an IDA 9.x install.
- JADX: headless (`jadx-headless-mcp`), nothing to start; the disabled
  `jadx-gui-bridge-mcp` row would need JADX-GUI with the AI MCP plugin on 8650.
- Kali: the Kali API server reachable at `http://192.168.218.128:5000`.
- CTF sandbox: the `ctf-sandbox` image and `uv` in `E:\code\python311`.

## Run the probe

```
uv run --no-sync --directory E:\华为杯\AGENT\ctf-agent python -B dsh-plugins/probe-mcp.py
uv run --no-sync --directory E:\华为杯\AGENT\ctf-agent python -B dsh-plugins/probe-mcp.py rea ida
```

Each probe is read-only: it starts the server, lists tools, then terminates it.
