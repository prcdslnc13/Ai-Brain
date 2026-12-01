# Plan: Ai-Brain for the Antigravity CLI (`agy`)

_Written 2026-11-30. Revises `GEMINI-CLI-PLAN.md` (written the same day by gemini-4-neon) after
running its M0 probe against the CLI that is actually installed: `agy` 1.5.20._

## Why this replaces the Gemini CLI plan

`GEMINI-CLI-PLAN.md` targets Gemini CLI (`@google/gemini-cli`): a `gemini-extension.json`
extension, `gemini extensions link`, and the hook events `BeforeAgent`, `AfterAgent`,
`PreCompress` and `SessionEnd`. None of that is what `agy` uses. `gemini` is not installed on
F42-Studio1; `agy` is, and its customization system is different. What M0 found, each item either
read from the CLI's bundled docs (`~/.gemini/antigravity-cli/builtin/skills/agy-customizations/`)
or observed in a live probe session:

| Topic | Gemini CLI plan assumed | Antigravity CLI 1.5.20 actually does | Source |
|---|---|---|---|
| Packaging | `gemini-extension.json`, `gemini extensions link` | A **plugin**: `plugin.json`, with `mcp_config.json`, `hooks.json`, `rules/AGENTS.md` and `skills/` at the plugin root. `agy plugin install <dir>`. | docs |
| Hook events | SessionStart, BeforeAgent, AfterAgent, PreCompress, SessionEnd | SessionStart, PreToolUse, PostToolUse, PreInvocation, PostInvocation, Stop. **No compaction or session-end event.** | docs, probe |
| Hook timeout unit | milliseconds | **seconds** (default 30). The plan's "15000" would be 15000 s. | docs |
| Payload keys | snake_case (`transcript_path`, `session_id`) | **camelCase**: `conversationId`, `transcriptPath`, `cwd`, `workspacePaths`, `lastUserInput`, `hookEventName`, `modelName` | probe |
| Context injection | `hookSpecificOutput.additionalContext` | `{"injectSteps": [{"systemMessage": {"systemMessage": "..."}}]}` | docs, probe |
| Injection size cap | unknown | Each system message is **cut at about 49 KB**; each `injectSteps` entry has its own cap (see M0b). | probe |
| Turn-end gate | `AfterAgent`, `{"decision": "deny"}`, payload carries the response | `Stop`, `{"decision": "continue", "reason": ...}`. The payload has **no response text**; it must be read from the transcript. | docs, probe |
| Gate loop guard | `stop_hook_active` | Docs say `continuationActive`. **In the probe it stayed `false` on every call**; `executionNum` counted 0, 1, 2 … 10 and the CLI stopped forcing after 10. Guard on `executionNum > 0`. | probe |
| Prompt nudge | `BeforeAgent`, once per prompt | `PreInvocation` fires before **every model call**; `invocationNum == 0` marks the first call of a turn. | probe |
| Transcript | one JSON file under `~/.gemini/tmp/*/chats/` | JSONL at `~/.gemini/antigravity-cli/brain/<conversationId>/.system_generated/logs/transcript_full.jsonl`. One step per line: `step_index`, `source`, `type` (`USER_INPUT`, `PLANNER_RESPONSE`, `SYSTEM_MESSAGE`, `GENERIC`), `status`, `created_at`, `content`, `tool_calls[{name, args}]`. User text is wrapped in `<USER_REQUEST>`. | probe |
| `BRAIN_VAULT` | extension `settings` array, prompted on install | No such mechanism. MCP servers take a literal `env` map. Plugin hooks get `PLUGIN_ROOT` and `PLUGIN_DATA` only. | docs |
| Launcher | `run-venv.mjs`, "guaranteed Node runtime" | `agy` is not a Node program, so Node is not guaranteed. Hooks run through `sh -c` (Unix) or `cmd /c` (Windows) with the hook file's directory as cwd. | docs, probe |

Still right in the Gemini plan and kept here: one core in `mcp-server/brain_mcp/`; expose the
existing MCP server rather than a shell surface; a transcript parser with the same return shape as
the Claude and pi ones; any new path-reading CLI option goes in `cli.RESTRICTED_OPTIONS`; hooks are
thin adapters over `hooks/_common.py` and `hooks/_savesig.py`; the rules file carries the trust
fence section and is covered by `test_trust_boundary.py`.

### M0b findings (second probe, 2026-11-30)

- **Injection cap, corrected.** The cap is about **49 KB per system message**, not 68 KB:
  `transcript_full.jsonl` records each injected message at 49,309 bytes including the CLI's
  wrapper and truncation notice (the 68,181 in the first probe was the amount cut off, as the
  model reported it). **Each `injectSteps` entry gets its own cap**: three 49 KB steps all arrived.
  So the preload goes out as several steps of at most 40 KB.
- **MCP from a plugin works.** A plugin's `mcp_config.json` server named `brain` in plugin
  `ai-brain` is addressed as server `ai-brain_brain`. The transcript records a call as
  `{"name": "call_mcp_tool", "args": {"ServerName": "ai-brain_brain", "ToolName": "brain_save",
  "Arguments": {...}}}`.
- **MCP tools need permission rules.** Headless mode denies an MCP tool without a matching
  `permissions.allow` entry in `~/.gemini/antigravity-cli/settings.json`; the rule form is
  `mcp(<server>/<tool>)`, for example `mcp(ai-brain_brain/brain_recall)`. Interactive mode
  prompts. The installer therefore adds allow rules for the Brain tools (and removes them on
  uninstall), as it does for the `brain` CLI in Claude Code.
- **Plugin hooks** run with the plugin directory as cwd and get `PLUGIN_ROOT`; `PLUGIN_DATA` was
  unset for a workspace plugin.
- **Use `transcript_full.jsonl`.** `transcript.jsonl` beside it clips `content` at about 4 KB
  (`truncated_fields`). The hook payload's `transcriptPath` already points at the full file.

Probed later: the Stop loop guard behaves the same in an interactive session as in `agy -p`
(see the live check below). Not probed: anything on Windows.

## Goal

Antigravity CLI sessions get the same Brain behaviour as Claude Code sessions: automatic preload,
the `brain_*` tools, the save nudge, the say-equals-do gate with the `activity.md` audit row, and
automatic checkpoints.

## Design

### 1. Installer-generated plugin, not a hand-linked extension

`brain-setup.py --with-antigravity` writes a plugin directory to
`~/.gemini/config/plugins/ai-brain/` (global discovery, no marketplace needed):

```text
ai-brain/
├── plugin.json
├── mcp_config.json     # command = venv python, args = ["-m", "brain_mcp"], env = {BRAIN_VAULT: ...}
├── hooks.json          # absolute venv python + absolute repo hook paths, BRAIN_VAULT set per command
├── rules/AGENTS.md     # rendered from the shared template
└── skills/brain/SKILL.md
```

Reasons: there is no settings prompt to carry `BRAIN_VAULT`, and no guaranteed Node for a
launcher shim, so paths have to be written at install time. That is already how the Claude Code
hooks work (`render_hooks_template`), so the same code path, the same `validate_command_path`
check and the same per-platform `BRAIN_VAULT` pattern (env prefix on POSIX, `brain-launch.cmd` on
Windows) apply. `brain-uninstall.py --with-antigravity` removes the directory if it carries the
managed marker. Templates live in `templates/antigravity/`; hook scripts live in the repo under
`antigravity/hooks/` and are referenced by absolute path, like `hooks/*.py` today.

### 2. Lifecycle mapping

| Capability | Claude Code | Antigravity CLI |
|---|---|---|
| Preload and health banner | SessionStart, 8 parts | `SessionStart`, one hook. Emit `render_parts()` as several `injectSteps`, each at most 40 KB (the measured cap is about 49 KB per step). |
| Save nudge | UserPromptSubmit | `PreInvocation`, only when `invocationNum == 0`, on `lastUserInput`, via `_savesig.is_save_signal`. |
| Gate and audit row | Stop | `Stop`: read the turn from `transcriptPath`, check `is_save_promise` on the last model text and `count_save_events` plus `brain_save`/`brain_checkpoint` tool calls in the turn; write the `activity.md` row with account `antigravity`; return `{"decision": "continue", "reason": GATE_BLOCK_REASON}` only when `executionNum == 0`. |
| Checkpoints | PreCompact, SessionEnd | **No equivalent events.** The `Stop` hook writes a structural checkpoint when the turn ended normally, deduplicated on the last `step_index` (the pi extension's cadence checkpoint is the model: unchanged session, no write). A cadence knob (`BRAIN_AGY_CHECKPOINT_EVERY`, default every N turns) keeps it from writing every turn. |
| Subagent preload | SubagentStart | None. `rules/AGENTS.md` and the `brain_session_start` tool cover it. |

Every hook prints exactly one JSON object on stdout and sends diagnostics to stderr; an empty
object on any failure, so a broken Brain never blocks the agent.

### 3. Core changes

- `transcript.py`: `parse_antigravity_transcript(path)` on the shared `_iter_json_objects`
  reader, same return shape as the other parsers; `checkpoint_antigravity(...)`.
- `cli.py`: `brain checkpoint [project] --from-antigravity TRANSCRIPT`, with `from_antigravity`
  added to `RESTRICTED_OPTIONS`. `test_every_cli_option_is_classified` will fail until it is.
- Project key from `vault.project_basename(payload["cwd"])`.
- `test_malformed_input.py`'s "no parser goes uncovered" guard picks the new parser up.

### 4. Rules and skill

`rules/AGENTS.md` is rendered from `templates/global-CLAUDE.md`'s content adapted to the
`brain_*` MCP tools. Rule files are capped at 24 KB each and share a 20,000-token budget, so the
rendered file is size-tested. It keeps the fence section and joins
`test_the_templates_teach_the_convention`.

## Milestones

Each ends in something testable; the plan is revised after each before the next starts.

- **M0, probe. Done 2026-11-30.** Findings are the table above. Probe files:
  scratch only, not kept in the repo.
- **M0b, remaining probes. Done 2026-11-30**, including the Stop guard in an interactive
  session (live check below).
- **M1, core. Done 2026-11-30.** `parse_antigravity_transcript`, `checkpoint_antigravity`,
  `brain checkpoint <project> --from-antigravity`, gated on the agent surface. Fixtures are
  trimmed, scrubbed copies of the probe transcripts.
- **M2, plugin with MCP and rules. Done 2026-11-30.** `brain-setup.py --with-antigravity`
  (and the uninstaller's inverse) writes `<config>/plugins/ai-brain/` and seven
  `mcp(ai-brain_brain/brain_*)` allow rules; `agy plugin validate` passes on the output.
- **M3, hooks. Done 2026-11-30.** `antigravity/hooks/{session_start,pre_invocation,stop}.py`.
  Checkpoints come from the Stop hook every `BRAIN_AGY_CHECKPOINT_EVERY` turns (default 3, the
  pi extension's cadence; 0 disables).
- **Live check, 2026-11-30** (generated plugin in a scratch workspace, throwaway vault,
  `agy -p`): the preload arrived and was quoted back; a stated preference was nudged and saved
  through `brain_save`; the `activity.md` row was written with account `antigravity`; a promised
  but unmade save was caught by the Stop gate once, the model then saved, and the gate did not
  loop.
- **Live check on macOS, later 2026-11-30** (the real installer with `--with-antigravity`, the
  real install path under `~/.gemini`): `agy plugin list` showed `ai-brain` enabled with 1 skill,
  1 rule, 1 MCP server and 1 hook; in `agy -p` and an interactive session the preload arrived and
  `brain_stats`, `brain_recall` and `brain_save` worked; a stated preference was nudged and
  saved; one `activity.md` row per turn was written under account `antigravity`; a checkpoint
  was written on the third turn of an interactive session and not on the fourth; a
  promised-but-unmade save was caught by the Stop gate once and then saved, without looping, in
  print mode and interactive. Not exercised live: Windows, Linux.
- **M4, docs. Done 2026-11-30.** `ANTIGRAVITY-SETUP.md` (user guide), `CLAUDE.md` and
  `docs/ARCHITECTURE.md` (four frontends, the Antigravity section, `INDEX_MALFORMED_ROWS`),
  and a README entry.

## Found along the way

- `brain_prep.render_parts` puts the "Saved but not loaded" catalogue on the last part it
  filled and evicts that part's trailing items into it, even when unused parts remain. The
  Antigravity SessionStart hook works around it by re-rendering at a smaller cap; the proper fix
  is in `render_parts` and would also help Claude Code sessions that use fewer than 8 parts.
- A conversation shorter than the cadence (a one-shot `agy -p`, for instance) is never
  checkpointed, because Antigravity has no exit event.
- `brain_session_start` is not pre-approved (it is not in `AGENT_SUBCOMMANDS`); it is only the
  fallback when no preload arrived.

## Open decisions for Joe

1. **Checkpoint trigger.** With no compaction or exit event, checkpoints come from the Stop
   hook on a cadence. Alternative: no automatic checkpoints, rules-driven `brain_checkpoint`
   only.
2. **Global plugin or per-workspace `.agents/`.** This plan installs globally, matching how the
   Claude Code install is per config dir, not per project.
3. **Does Gemini CLI itself still need support?** If so it is a separate frontend with its own
   contract; this plan does not cover it.
4. **Order against the reinstall.** Resolved: PR #66 has since merged, so a reinstall installs
   the code this work builds on.
