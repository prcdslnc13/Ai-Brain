---
paths:
  - "hooks/*.py"
  - "mcp-server/brain_mcp/cli.py"
  - "mcp-server/brain_mcp/server.py"
  - "mcp-server/brain_mcp/transcript.py"
  - "pi/extensions/**"
  - "templates/skills/**"
  - "mcp-server/tests/test_stop_hook.py"
  - "mcp-server/tests/test_save_events.py"
  - "mcp-server/tests/test_agent_surface.py"
  - "mcp-server/tests/test_hook_stdio_utf8.py"
  - "mcp-server/tests/test_mcp_tool_threading.py"
---

# Rules: the hooks, the CLI agent surface, the MCP server, and the pi extension

Each rule has a case history in `docs/GOTCHAS.md` under the same lead phrase: what
happened, what was measured, and why the fix has the shape it has. Read that entry before
changing anything a rule guards.

- **The pre-approved CLI invocation is unattended: keep file-import options off it.**
  `BRAIN_AGENT_SURFACE=1`, set by the launcher, makes `cli._enforce_agent_surface` refuse
  `--file`, `--from-pi`, `--from-cherryd`, `--from-antigravity` and `doctor --cwd`; a new path-opening option joins
  `cli.RESTRICTED_OPTIONS`, and every option must be classified in `test_agent_surface.py`;
  `SKILL.md`'s `allowed-tools` stays narrowed. Permission rules are prefix matches and cannot
  enforce this.
- **An agy `SYSTEM_MESSAGE` step is never a user turn, and an MCP call is named by its
  `ToolName`.** The Brain's preload and gate reasons reach agy transcripts as SYSTEM_MESSAGE
  steps; only USER_INPUT steps, through `transcript.antigravity_user_text`, are user turns.
  `transcript.antigravity_tool_name` / `is_brain_save_call` are the one reading of
  `call_mcp_tool`. agy transcripts carry no cwd, so the project comes from the caller.
- **The agy hooks always print one JSON object and exit 0, gate only on `executionNum == 0`,
  and cap each injected part in UTF-8 bytes.** Every script in `antigravity/hooks/` runs
  through `_agy.run()`; `test_antigravity_hooks.py` globs the directory, so a new script is
  covered. `continuationActive` stayed false in the probe, so it is a second guard, never the
  only one. Parts are ≤ 40,000 bytes (agy cuts at ~49 KB); the Stop hook is the only
  checkpoint source (`BRAIN_AGY_CHECKPOINT_EVERY`, default 3, 0 off). Nudge/gate wording for
  agy is `_savesig.AGY_*`, next to the Claude texts.
- **A config blocklist does not make git safe in an untrusted repo — gate the option.** Repo
  config and `.gitattributes` filters run commands that no `-c` disables, so no unattended
  caller may choose the repo. Every git call goes through `doctor._run_git` (hardening only).
- **Hooks read their payload through `_common.read_payload()` and nothing else** (it pins UTF-8
  first); hooks never create the vault; `append_activity` rotates `activity.md` at 2,000 lines.
- **`stop.py` reads the transcript from the end and learns about saves from the save-event
  record, never from shell commands.** Every model-facing save surface calls
  `vault.record_save_event()` after its write lands; the hook counts events at or after the
  turn's user-message timestamp for the payload's `session_id`, plus structured
  `brain_save`/`brain_checkpoint` tool_use blocks. `test_save_events.py` fails the build if
  `stop.py` looks at a `"Bash"` command again. Promise patterns require a Brain noun;
  emphasis-strip regexes are bounded, and double-quoted spans are stripped too (a phrase quoted for someone else to say is not a commitment); `re=Y` rows supersede the row before them;
  `transcript.SYSTEM_TURN_PREFIXES` is the one list of system-turn markers, and `sig` is
  computed on `user_authored_text()`, never the raw entry.
- **MCP tools run in a worker thread, one at a time, and nothing in a tool may wait on
  stdin.** `call_tool` hands `_call_tool_sync` to `asyncio.to_thread` under
  `_TOOL_LOCK`; `run()` calls `_preload_native_modules()` before `stdio_server`; every
  `subprocess` call in `brain_mcp` passes `stdin=` (`test_mcp_tool_threading.py`). On
  Windows a DLL load or an stdin-inheriting spawn in a tool thread hangs behind the
  reader's pending read.
- **The pi extension clears `BRAIN_AGENT_SURFACE` per spawn** (`execFile`, `shell:false`,
  explicit env), never in `process.env`, and only for its own spawns: the `brain_*` tools
  run under the gate (`toolEnv`) and build argv with `toolArgv` (`--name=value`, positionals
  after `--`). `BRAIN_PI_CMD` must be the venv executable.
