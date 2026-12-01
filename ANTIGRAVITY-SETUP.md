# Using the Brain with the Antigravity CLI (`agy`)

The Antigravity CLI customizes itself through **plugins**: a directory holding a `plugin.json`
plus any of an MCP config, hooks, rules and skills. `brain-setup.py --with-antigravity` writes
one such plugin, `ai-brain`, and pre-approves its MCP tools. After that an `agy` session gets
what a Claude Code session gets: the memory bundle preloaded, the `brain_*` tools, a nudge when
you state a preference, a gate on a promised-but-unmade save, an `activity.md` audit row per
turn, and automatic checkpoints.

The measured contract this is built on (hook payloads, injection caps, permission rules, the
Stop loop guard) is in `ANTIGRAVITY-CLI-PLAN.md`; this page is the user guide.

## What you get, and what is different from Claude Code

| Capability | Antigravity |
|---|---|
| Preload and `## Brain Health` banner | A `SessionStart` hook injects the bundle as up to 8 system messages, each at most 40,000 bytes (agy cuts a message at about 49 KB) and each fenced and safe alone |
| The `brain_*` tools | The plugin's MCP server `ai-brain_brain` (the plugin name, an underscore, the server key `brain`); `agy` calls the MCP server, not the `brain` CLI |
| Save nudge | A `PreInvocation` hook, on the first model call of a turn only, when your message reads as a save signal |
| Say-equals-do gate and audit row | A `Stop` hook: one `activity.md` row per turn under the account `antigravity`, and one forced continuation when the model promised a save it did not make |
| Rules and skill | `rules/AGENTS.md` (the memory directives, with the trust fence) and the `brain` skill, both inside the plugin |
| Checkpoints | From the `Stop` hook, every third turn by default (see Configuration) |

What is different:

- **No compaction event and no exit event.** Claude Code checkpoints on PreCompact and
  SessionEnd; `agy` has neither. Checkpoints come from the Stop hook on a cadence, so **a
  conversation shorter than the cadence is never checkpointed**: a one-shot `agy -p`, or an
  interactive session that ends after two turns, leaves no checkpoint. Save anything that
  matters with `brain_save` or ask the model to run `brain_checkpoint`.
- **No subagent preload.** There is no equivalent of the SubagentStart hook. The rules file and
  the `brain_session_start` tool are the substitute.
- **`brain_session_start` is not pre-approved.** It is not one of the tools the installer
  allows, so it prompts (or is denied headless). It is only a fallback for when no preload
  arrived.
- **The model uses MCP tools, not the CLI.** The Claude Code install is CLI-first and pays no
  schema tokens; here the plugin's MCP server is how the model reaches the Brain.

## Prerequisites

1. **The Antigravity CLI.** `agy` on PATH. The installer does not need it: with `agy` absent it
   still writes the plugin, prints `Antigravity CLI (agy) not found on PATH; the plugin is
   installed for when it is.` and succeeds.
2. **Python 3.11+** and the **vault synced down** to this machine, as for any other install.
   The installer builds the shared venv at `mcp-server/.venv` if it is not there.
3. **The repo checkout stays where it is.** The plugin's `hooks.json` and `mcp_config.json`
   name this checkout's venv and `antigravity/hooks/` by absolute path. Move the checkout and
   re-run setup.

## Install

Antigravity only:

```bash
python3 ~/src/Ai-Brain/brain-setup.py --non-interactive \
    --vault ~/Vaults/Ai-Brain \
    --with-antigravity
```

With `--with-antigravity` and `--non-interactive`, `--claude-dir` becomes optional; omit it and
nothing is installed for Claude Code.

Claude Code and Antigravity together:

```bash
python3 ~/src/Ai-Brain/brain-setup.py --non-interactive \
    --vault ~/Vaults/Ai-Brain \
    --claude-dir ~/.claude-personal --claude-dir ~/.claude-work \
    --with-antigravity
```

Without `--non-interactive` the wizard asks for the vault and the Claude config dirs as usual;
pass `--with-antigravity` to add the plugin to that run.

Overrides, both of which need `--with-antigravity`:

| Flag | Default | Meaning |
|---|---|---|
| `--antigravity-config-dir` | `~/.gemini/config` | Antigravity's customization root; the plugin goes in `<dir>/plugins/ai-brain` |
| `--antigravity-cli-dir` | `~/.gemini/antigravity-cli` | The directory whose `settings.json` receives the allow rules |

Exit codes you may see: `0` success; `1` a Claude Code `settings.json` was refused (unparseable);
`4` the self-test suite failed (the wiring still installed); `5` a `--with-mcp` registration
failed; `6` the Antigravity plugin or its allow rules were not installed. Code `6` is the one
specific to this guide: the output says which half failed and why, and a re-run after fixing it
completes the install.

## What the installer writes

**The plugin directory**, `<config dir>/plugins/ai-brain/`:

| File | Purpose |
|---|---|
| `plugin.json` | The plugin manifest (name `ai-brain`) |
| `mcp_config.json` | Server `brain`: the venv python running `-m brain_mcp`, with `BRAIN_VAULT` set in its `env` |
| `hooks.json` | `SessionStart`, `PreInvocation` and `Stop` commands: the venv python, the repo's `antigravity/hooks/<name>.py` by absolute path, and `BRAIN_VAULT` set in the command (on Windows, `hooks.json` names `brain-launch.cmd` instead) |
| `rules/AGENTS.md` | The memory directives, rendered for the `brain_*` tools; it carries the trust-fence section |
| `skills/brain/SKILL.md` | The `brain` skill |
| `.managed-by-ai-brain.json` | A sidecar that claims the directory as the installer's; written first |
| `brain-launch.cmd` | Windows only |

`hooks.json` is written **only when all three hook scripts exist** in this checkout
(`session_start.py`, `pre_invocation.py`, `stop.py`). Without them the plugin ships as MCP,
rules and skill only, because a hook pointing at a missing script would fail before every model
call. If you re-run setup once the scripts exist, `hooks.json` appears.

**The allow rules**, merged into `<cli dir>/settings.json` under `permissions.allow`. Headless
`agy -p` denies an MCP tool that has no matching rule, and interactive mode prompts; the rules
make the Brain tools unattended. Each has the form `mcp(ai-brain_brain/<tool>)`, for seven
tools:

`brain_recall`, `brain_save`, `brain_list`, `brain_forget`, `brain_checkpoint`, `brain_stats`,
`brain_doctor`.

The list is derived from the same `AGENT_SUBCOMMANDS` that pre-approves the `brain` CLI in
Claude Code, so the two cannot drift. `brain_session_start` is not in it. The merge keeps your
own rules in place and order, adds only what is missing, and writes only when something
changed. When it does write, it first saves a `.brain-backup-*` copy of the previous
`settings.json` (owner-only, 0600) and reports its path. An unparseable `settings.json` is
refused and left byte-identical; fix the JSON and re-run.

Re-running setup is idempotent: an unchanged file is not rewritten.

## Verify it works

```bash
agy plugin list
```

`ai-brain` should show as enabled with 1 skill, 1 rule, 1 MCP server and 1 hook. (If it shows no
hook, `hooks.json` was not written; see Troubleshooting.)

Then open a new `agy` session in a real project and look for:

1. **The preload.** Ask the model what it knows about you or the project; it should answer from
   the bundle without calling a tool. The messages start with the Brain's trust-boundary notice.
   If the vault has a `## Brain Health` finding, the banner is on top.
2. **The tools.** Ask it to run `brain_stats`; it should answer without a permission prompt.
3. **The nudge and a save.** Say "I prefer X over Y". A new file should appear under
   `Brain/user/` in the vault.
4. **The audit row.** Each turn appends one line to `Brain/activity.md`, with the account
   column `antigravity`:

   ```bash
   tail -3 ~/Vaults/Ai-Brain/Brain/activity.md
   ```

   The bracketed columns are `sig` (your message looked like a save signal), `sav` (a save
   happened this turn), `nud` (a nudge was due), `pro` (the model promised a save), `too` (the
   Brain tools are available), `sys` (a system turn) and `re` (this Stop followed a gate
   continuation).
5. **A checkpoint.** On the third user turn of one conversation a file appears in
   `Brain/projects/<project>/sessions/`, headed `# Session checkpoint (antigravity:stop)`. Not
   on turns one and two, and not again until three more turns have passed.

To write a checkpoint by hand from a transcript, run the venv's `brain` directly, not the
model-facing launcher (which refuses the option):

```bash
BRAIN_VAULT=~/Vaults/Ai-Brain ~/src/Ai-Brain/mcp-server/.venv/bin/brain \
    checkpoint <project> --from-antigravity <transcript_full.jsonl>
```

The transcript is `~/.gemini/antigravity-cli/brain/<conversationId>/.system_generated/logs/transcript_full.jsonl`.
Use `transcript_full.jsonl`; the `transcript.jsonl` beside it clips long fields.

## Configuration

Every hook script prints exactly one JSON object and exits 0, so a broken Brain never blocks an
`agy` session. The knobs are environment variables read by the hook processes. They are set in
the environment `agy` is started from; that `agy` passes its environment on to hook commands is
not something this guide has tested.

| Variable | Default | Effect here |
|---|---|---|
| `BRAIN_VAULT` | written into the plugin at install | Set by the installer in `hooks.json` and `mcp_config.json`; change it by re-running setup |
| `BRAIN_AGY_CHECKPOINT_EVERY` | `3` | User turns between checkpoints; `0` disables automatic checkpoints. A non-integer falls back to `3` |
| `BRAIN_NUDGE` | on | `0`, `false`, `no` or `off` disables the save nudge (and the `nud` audit column) |
| `BRAIN_STOP_GATE` | on | The same values disable the gate; the audit row still records `pro=Y` |
| `BRAIN_BUNDLE_BUDGET_KB` | `72` | Size of the preloaded bundle; whatever does not fit is listed as "Saved but not loaded" |
| `BRAIN_STALE_CHECK` | on | `0` silences the `STALE_UNCOMMITTED` banner finding |
| `BRAIN_AUTO_REINDEX`, `BRAIN_EMBED` | on | `0` stops the detached vector-index catch-up at session start, or vector search entirely |

`BRAIN_ACCOUNT` is **not** honoured: the account column is always `antigravity`, so a shell that
exports it for Claude Code cannot relabel `agy` rows.

The project name comes from the `cwd` in the hook payload, never from `CLAUDE_PROJECT_DIR`
(an `agy` started from a Claude Code shell would otherwise inherit the wrong one).

## Updating

Pull the repo, then re-run the same setup command. It re-renders the plugin, refreshes the allow
rules, and leaves unchanged files alone. The hook scripts run from this checkout, so a pull
updates them even before you re-run setup; re-running is what picks up new templates, a new
rules file, or a hook script that did not exist before.

## Uninstall

Antigravity only:

```bash
python3 ~/src/Ai-Brain/brain-uninstall.py --non-interactive --with-antigravity
```

For Claude Code as well, add `--claude-dir <dir>` (repeatable). The same two overrides apply.

It removes the files the installer wrote (only while `.managed-by-ai-brain.json` is present; the
Markdown files must also still carry their marker), then the plugin directory if it is empty,
and prunes exactly the seven allow rules from `settings.json`, saving a backup first. A rule you
added yourself, such as an approval for `brain_session_start`, is yours and stays.

It leaves: your vault, anything in the plugin directory the installer did not write (and so the
directory), a `settings.json` it cannot parse, and the fastembed model cache.

**The shared venv is kept while anything still uses it.** The plugin's `mcp_config.json` runs the
venv's python, so the venv is not deleted while an Antigravity plugin (the default location, any
recorded by setup, or the one this run pointed at) or another Claude config dir still names it.
If the uninstaller refused to remove the plugin directory, it still counts as a user.

## Troubleshooting

**No preload in the session.**
- `agy plugin list`: is `ai-brain` enabled, and does it show a hook? No hook means no
  `hooks.json`; check that `antigravity/hooks/` holds `session_start.py`, `pre_invocation.py`
  and `stop.py`, then re-run setup.
- Run the doctor: `BRAIN_VAULT=<vault> ~/src/Ai-Brain/mcp-server/.venv/bin/brain doctor`. A
  missing or unsynced vault shows as a finding. The hook reports a fatal vault problem as a
  one-message banner instead of a bundle.
- As a last resort the model can call `brain_session_start` (it will prompt: it is not
  pre-approved).

**The `brain_*` tools prompt or are denied.** The allow rules are missing from
`<cli dir>/settings.json`: look for `mcp(ai-brain_brain/brain_recall)` and its six siblings
under `permissions.allow`. Headless `agy -p` denies a tool with no rule, where interactive mode
only prompts. Re-run setup. If it exited `6`, read the reason it printed (an unparseable
`settings.json` is the usual one). If you installed with a non-default `--antigravity-cli-dir`,
`agy` must be reading that same directory.

**Hooks do not fire.** `hooks.json` is only written when all three hook scripts exist in the
checkout; see the plugin listing above. Hook commands run with the plugin directory as their
working directory and report problems on stderr as `brain agy hook: ...`; a hook that fails
prints `{}` and the session carries on, so a silent failure looks like a missing feature.

**`<config dir>/plugins/ai-brain already exists and has no .managed-by-ai-brain.json`.** The
installer refuses to write into a plugin directory it did not create, and does not back it up
beside itself, because a renamed copy inside `plugins/` would be discovered as a second
`ai-brain` plugin. Move it out of the `plugins/` directory and re-run. Uninstall refuses the
same directory the same way.

**The installer stops on a path.** A path embedded in a generated command (the vault, the venv
python, the repo's `antigravity/hooks/` directory, the plugin directory) may not contain `$`, a
backtick, `"` or `\` on macOS and Linux, or `!` on Windows; on Windows the launcher path may not
contain `%` either. The installer rejects such a path before it writes anything and names it.
Move or rename the directory and re-run.

**The project name is spelled differently from the vault's** (`Ai-brain` against `Ai-Brain`).
An `agy` started from a path typed in another case would otherwise key a second project. The
vault's spelling wins: `canonical_project_name` in `mcp-server/brain_mcp/vault.py` returns the
one existing spelling that differs only by case. See `docs/GOTCHAS.md` for the case history.

**A checkpoint is missing.** Fewer turns than `BRAIN_AGY_CHECKPOINT_EVERY` (the cadence counts
user turns since the last checkpoint), no completed exchange
yet, or an unchanged conversation. None of these write a file.

The gotcha entries for the transcript parser, the sidecar and allow-rule rules, and the hooks'
exit-0 contract are in `docs/GOTCHAS.md`, under the Antigravity entries of 2026-11-30.

## What is verified and what is not

Verified by live use on macOS on 2026-11-30:

- The installer ran for real with `--with-antigravity`; `agy plugin list` showed `ai-brain`
  enabled with 1 skill, 1 rule, 1 MCP server and 1 hook.
- In `agy -p` and in an interactive session the preload arrived, and `brain_stats`,
  `brain_recall` and `brain_save` worked.
- A stated preference was nudged and saved.
- One `activity.md` row per turn was written, under the account `antigravity`.
- In an interactive session a checkpoint was written on the third turn and not on the fourth.
- A promised-but-unmade save was caught by the Stop gate once and then saved, without looping,
  in both print mode and interactive mode.

Not verified:

- **Windows**, including how `agy` passes the hook command to `cmd /c`, the generated
  `hooks.json` that names `brain-launch.cmd`, and the `%` and `!` path rules.
- **Linux.**
- The installer's behaviour when `agy` is absent, beyond what the code and its tests show.
- That `agy` passes its own environment on to hook commands, so a knob set in your shell
  reaching the hooks.
