# @local/ctf-agent-solver

A DeepSeek Harness bundle that bridges the personal Codex plugin
`ctf-agent-solver` v1.0.0 into this Harness profile. It contains no JavaScript:
both rows are configuration for packages that ship with DSH.

Source plugin: `C:\Users\15528\.codex\plugins\cache\personal\ctf-agent-solver\1.0.0`
(byte-identical to the workspace copy at `plugins/ctf-agent-solver`).

## What it wires

| Codex plugin part | Harness row | Result |
|---|---|---|
| `skills/ctf-agent-solver/SKILL.md` (+ `references/`, `scripts/`) | `ctf-agent-solver-skills` (`@deepseek-ai/dsh-skill-filesystem`, provider `ctf-codex-plugin`) | `ctf-agent-solver` appears in the session skill catalog; loading it reads the body from the Codex plugin directory |
| `.mcp.json` server `ctf-android-runtime` | `ctf-agent-solver-mcp` (`@deepseek-ai/dsh-mcp-client`) | `mcp__ctf-android-runtime__start_android_runtime` and `mcp__ctf-android-runtime__stop_android_runtime` |

The skill provider deliberately sets `includeDefaultRoots: false`, so the
preset's own filesystem provider stays the only scanner of the project,
custom, user, and bundled roots; this row adds exactly one extra root.

## Runtime expectations

- `uv` runs from its absolute path, `E:\code\python311\Scripts\uv.exe`, so the
  Harness process does not need it on `PATH`.
- The MCP server is started as
  `uv run --no-sync --directory E:\华为杯\AGENT\ctf-agent python -m backend.android_runtime_mcp E:\华为杯\AGENT\ctf-agent\solver-mcp.local.json`,
  which reads `android_runtime` from that file (AVD, ADB, Frida, boot timeout).
- `toolCallTimeoutMs` is 600 s because `start_android_runtime` waits for the
  emulator boot (`boot_timeout_seconds: 300` in `solver-mcp.local.json`) plus
  the Frida check; the 60 s client default would abort it.
- `failOnStartupError: true` makes a broken server visible at activation
  instead of silently offering no tools.

## Install / update / remove

Installed through `plugin_manager` `install_bundle` with this directory as the
target; the profile links this checkout, so edits take effect on reload.

Remove with `plugin_manager` `remove_bundle` (target `@local/ctf-agent-solver`).

## Notes

- The skill body is Codex-flavoured ("Codex subagents", `fork_turns="none"`).
  In Harness the coordinator maps those lanes onto `subagent` /
  `subagent_fork`; the rest of the workflow (candidate gate, dispatch,
  verification contract) is tool-agnostic because it calls its own Python
  scripts through the shell.
- Point `customSkillDirs` at `E:\华为杯\AGENT\ctf-agent\plugins\ctf-agent-solver\skills`
  if you want the repository copy to be the single source of truth.
