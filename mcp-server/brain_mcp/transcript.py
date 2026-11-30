"""Transcript readers and the structural checkpoint renderer.

This lives in the package rather than in `hooks/` because two very different
callers need the same output format:

* Claude Code's PreCompact / SessionEnd hooks, which read a transcript JSONL
  (`hooks/_checkpoint.py` is now a thin wrapper over this module);
* harnesses with no hook system at all -- `brain checkpoint --from-cherryd`
  reads cherryd's SQLite event log directly, and `brain checkpoint --from-pi`
  reads a pi (pi.dev) session JSONL. The pi extension in `pi/extensions/`
  decides *when* to checkpoint and shells out to that flag rather than
  rendering anything itself, so there is still exactly one renderer.
  `brain checkpoint --from-antigravity` reads the Antigravity CLI's (`agy`)
  `transcript_full.jsonl`; agy has no compaction or exit event, so its Stop
  hook is the caller there.

The second case is why this module exists. A harness that cannot call us back
loses everything when the model hits its context ceiling, and the local-model
sessions where that happens most are exactly the ones least likely to have
remembered to checkpoint themselves. Reading the harness's own on-disk log
after the fact needs no cooperation from the model and no code in the harness.

No LLM call is made here: a checkpoint is a structural extract (user turns,
tool-call histogram, final assistant message). The next session's model
summarizes it when the preload surfaces it.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from . import vault as _vault

# Prefixes that mark a Claude Code transcript "user" entry as system-generated
# rather than typed by the user: background-task notifications, skill/command
# expansions, local-command output, and system reminders. THE list -- both
# consumers read it from here. `hooks/stop.py` tags such turns `sys=Y` in the
# activity audit (a skill body matches save-signal phrases like "remember", so
# `sig` measured on it says nothing about the user), and `parse_claude_transcript`
# keeps them out of a checkpoint's "What the user asked for". Until 2026-09-01
# each consumer kept its own list and they disagreed: the checkpoint renderer
# knew only the two command wrappers, so 9 of 249 checkpoints in the vault
# carried subagent output where the user's request should have been.
SYSTEM_TURN_PREFIXES = (
    "<task-notification>",
    "[SYSTEM NOTIFICATION",
    "<command-",          # <command-name>, <command-message>, <command-args>
    "<local-command-",    # <local-command-stdout>, <local-command-caveat>
    "Base directory for this skill:",
    "<system-reminder>",
    # A subagent's or peer session's hand-back, delivered as a user entry. Missing
    # until 2026-09-29, so every such report that quoted a phrase like "I want"
    # was audited as a user save-signal and the SAVE_GAP banner fired on it.
    "Another Claude session sent a message:",
    "<agent-message",
    "<bash-",             # ! bash mode: <bash-input>, <bash-stdout>, <bash-stderr>
)

# A system reminder can be *prepended* to a genuine prompt in the same user entry
# (Claude Code attaches them as a leading content block). Those are stripped
# before the prefix test so the prompt behind them is neither dropped from a
# checkpoint nor mis-tagged as a system turn.
_SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)

# How many newest sessions to look at when picking a default one to checkpoint.
_DEFAULT_SCAN_LIMIT = 25


# ---------- Claude Code transcript JSONL ----------

def user_authored_text(text: str) -> str:
    """The part of a transcript user entry the user actually typed, or ''.

    Strips attached system-reminder blocks, then returns '' when what remains
    starts with any SYSTEM_TURN_PREFIXES marker.
    """
    if not text:
        return ""
    stripped = _SYSTEM_REMINDER_RE.sub("", text).strip()
    if not stripped or stripped.startswith(SYSTEM_TURN_PREFIXES):
        return ""
    return stripped


def is_system_turn(text: str) -> bool:
    """True when a non-empty user entry carries no user-authored text."""
    return bool(text and text.strip()) and not user_authored_text(text)


def _iter_json_objects(path: Path):
    """Yield each JSON *object* line of a JSONL file; skip everything else.

    One shared guard for every JSONL reader here. Opened with errors="replace"
    (an invalid byte in one line must not lose the whole session), and a line
    that is empty, truncated, or valid JSON but not an object (`5`, `[1]`,
    `"s"`, `null`) is skipped rather than reaching a caller that calls `.get`.
    """
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                yield obj


def _as_text(value) -> str:
    """A stripped string from a field that should be one, else ''."""
    return value.strip() if isinstance(value, str) else ""


def _project_key(cwd) -> str | None:
    """The project name for a cwd: `vault.project_basename`, the single definition."""
    return _vault.project_basename(cwd) if isinstance(cwd, str) and cwd else None


def _extract_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict):
                if c.get("type") == "text" and isinstance(c.get("text"), str) and c["text"]:
                    parts.append(c["text"])
                elif c.get("type") == "tool_use":
                    parts.append(f"[tool_use: {c.get('name', '?')}]")
                elif c.get("type") == "tool_result":
                    parts.append("[tool_result]")
        return " ".join(parts)
    return ""


def parse_claude_transcript(path: Path) -> dict:
    user_msgs: list[str] = []
    assistant_msgs: list[str] = []
    tool_calls: list[str] = []

    if not path.exists():
        return {"user_msgs": [], "assistant_msgs": [], "tool_calls": []}

    try:
        objects = list(_iter_json_objects(path))
    except OSError:
        objects = []
    for obj in objects:
        raw_msg = obj.get("message")
        msg = raw_msg if isinstance(raw_msg, (dict, str)) and raw_msg else obj
        role = (obj.get("type")
                or (msg.get("role") if isinstance(msg, dict) else None)
                or obj.get("role"))

        if role == "user":
            text = _extract_text(msg.get("content") if isinstance(msg, dict) else msg)
            if text and not text.startswith("[tool_result"):
                authored = user_authored_text(text)
                if authored:
                    user_msgs.append(authored)
        elif role == "assistant":
            content = msg.get("content") if isinstance(msg, dict) else msg
            if isinstance(content, list):
                for c in content:
                    if isinstance(c, dict):
                        if c.get("type") == "text" and isinstance(c.get("text"), str) and c["text"]:
                            assistant_msgs.append(c["text"].strip())
                        elif c.get("type") == "tool_use":
                            tool_calls.append(str(c.get("name", "?")))
            elif isinstance(content, str):
                assistant_msgs.append(content.strip())

    return {
        "user_msgs": user_msgs,
        "assistant_msgs": assistant_msgs,
        "tool_calls": tool_calls,
    }


# ---------- cherryd SQLite event log ----------

class CherrydError(RuntimeError):
    """The database is missing, unreadable, or not a cherryd event log."""


def _connect(db_path: Path) -> sqlite3.Connection:
    if not db_path.exists():
        raise CherrydError(f"no such database: {db_path}")
    # Read-only URI: the daemon may be mid-write, and a checkpoint run must
    # never be the thing that damages the operator's session history. The path
    # is percent-encoded — a `#`, `?` or `%` in it would otherwise truncate the
    # URI and open some other file (same bug class as embed.index_uri).
    try:
        conn = sqlite3.connect(
            "file:" + quote(db_path.as_posix(), safe="/:") + "?mode=ro", uri=True
        )
    except sqlite3.Error as e:
        raise CherrydError(f"{db_path} cannot be opened: {e}") from e
    conn.row_factory = sqlite3.Row
    # A TEXT value that is not valid UTF-8 must degrade to U+FFFD, not raise
    # OperationalError out of fetchall() and lose the whole session.
    conn.text_factory = lambda b: b.decode("utf-8", errors="replace")
    try:
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.DatabaseError as e:
        conn.close()
        raise CherrydError(f"{db_path} is not a readable SQLite database: {e}") from e
    missing = {"sessions", "events", "projects"} - names
    if missing:
        conn.close()
        raise CherrydError(
            f"{db_path} has no {', '.join(sorted(missing))} table(s) -- not a cherryd event log")
    return conn


def cherryd_sessions(db_path: Path) -> list[dict]:
    """Every session in the log, most recently active first."""
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT s.id AS id,
                   s.created_at AS created_at,
                   p.cwd AS cwd,
                   COUNT(e.id) AS event_count,
                   MAX(e.id) AS last_event_id,
                   MAX(e.ts) AS last_ts
              FROM sessions s
              JOIN projects p ON p.id = s.project_id
              LEFT JOIN events e ON e.session_id = s.id
             GROUP BY s.id
             ORDER BY last_event_id IS NULL, last_event_id DESC, s.id DESC
            """
        ).fetchall()
    except sqlite3.DatabaseError as e:
        raise CherrydError(f"{db_path} is not a cherryd event log: {e}") from e
    finally:
        conn.close()
    return [dict(r) for r in rows]


def parse_cherryd_session(db_path: Path, session_id: int) -> dict:
    """Same shape parse_claude_transcript returns, plus cherryd metadata.

    Tool *starts* drive the histogram, not tool results: a result row exists
    only when the call completed, and a session killed by a context overflow is
    precisely one where the last calls did not.
    """
    conn = _connect(db_path)
    try:
        meta = conn.execute(
            """
            SELECT s.id AS id, s.created_at AS created_at, p.cwd AS cwd
              FROM sessions s JOIN projects p ON p.id = s.project_id
             WHERE s.id = ?
            """,
            (session_id,),
        ).fetchone()
        if meta is None:
            raise CherrydError(f"no session {session_id} in {db_path}")
        rows = conn.execute(
            "SELECT id, kind, payload, ts FROM events WHERE session_id = ? ORDER BY seq ASC",
            (session_id,),
        ).fetchall()
    except sqlite3.DatabaseError as e:
        raise CherrydError(f"{db_path} is not a cherryd event log: {e}") from e
    finally:
        conn.close()

    user_msgs: list[str] = []
    assistant_msgs: list[str] = []
    tool_calls: list[str] = []
    turns = 0
    last_event_id = 0
    last_ts = None
    for r in rows:
        last_event_id = max(last_event_id, r["id"])
        last_ts = r["ts"] or last_ts
        try:
            payload = json.loads(r["payload"])
        except (ValueError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        kind = r["kind"] or payload.get("kind")
        if kind == "user_input":
            text = _as_text(payload.get("content"))
            if text:
                user_msgs.append(text)
        elif kind == "assistant_text":
            text = _as_text(payload.get("content"))
            if text:
                assistant_msgs.append(text)
        elif kind == "tool_start":
            name = payload.get("tool_name")
            tool_calls.append(name if isinstance(name, str) and name else "?")
        elif kind == "turn_complete":
            turns += 1

    cwd = meta["cwd"] or ""
    return {
        "user_msgs": user_msgs,
        "assistant_msgs": assistant_msgs,
        "tool_calls": tool_calls,
        "session_id": meta["id"],
        "created_at": meta["created_at"],
        "cwd": cwd,
        "project": _project_key(cwd),
        "turns_completed": turns,
        "last_event_id": last_event_id,
        "last_ts": last_ts,
    }


# ---------- pi (pi.dev) session JSONL ----------

class PiSessionError(RuntimeError):
    """The session file is missing, unreadable, or not a pi session log."""


def _pi_text(content) -> str:
    """pi content is either a bare string or a list of typed blocks."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [c["text"] for c in content
                 if isinstance(c, dict) and c.get("type") == "text"
                 and isinstance(c.get("text"), str) and c["text"]]
        return " ".join(parts).strip()
    return ""


def pi_session_file(path: Path) -> Path:
    """Resolve a session file, a session *directory*, or pi's sessions root.

    A directory argument picks its newest .jsonl by mtime (recursively), which
    is what a timer or an operator typing the sessions dir actually means.
    """
    path = path.expanduser()
    if path.is_dir():
        # safe_mtime, not p.stat(): pi writes and rotates session files while a
        # timer or shutdown hook runs this, and one vanishing mid-sort raised
        # FileNotFoundError and lost that checkpoint.
        candidates = sorted(path.rglob("*.jsonl"), key=_vault.safe_mtime, reverse=True)
        if not candidates:
            raise PiSessionError(f"no .jsonl session files under {path}")
        return candidates[0]
    if not path.exists():
        raise PiSessionError(f"no such session file: {path}")
    return path


def parse_pi_session(path: Path) -> dict:
    """Same shape parse_claude_transcript returns, plus pi session metadata.

    pi stores entries as a *tree* (`id`/`parentId`), so the active conversation
    is the parent chain of the last entry in the file, not the file order --
    after a `/tree` navigation the file still holds the abandoned branch. Tool
    *calls* drive the histogram rather than toolResult entries, for the same
    reason as cherryd: a session killed mid-call has the call but no result.
    """
    path = pi_session_file(path)
    header: dict = {}
    entries: dict[str, dict] = {}
    last_id: str | None = None

    try:
        objects = list(_iter_json_objects(path))
    except OSError as e:
        raise PiSessionError(f"cannot read {path}: {e}") from e
    for obj in objects:
        if obj.get("type") == "session":
            header = obj
            continue
        eid = obj.get("id")
        if not isinstance(eid, str):
            continue
        entries[eid] = obj
        last_id = eid

    if not header and not entries:
        raise PiSessionError(f"{path} is not a pi session log (no entries)")

    # Walk the parent chain back from the leaf, then reverse into time order.
    branch: list[dict] = []
    seen: set[str] = set()
    cursor = last_id
    while cursor and cursor in entries and cursor not in seen:
        seen.add(cursor)
        entry = entries[cursor]
        branch.append(entry)
        parent = entry.get("parentId")
        cursor = parent if isinstance(parent, str) else None
    branch.reverse()

    user_msgs: list[str] = []
    assistant_msgs: list[str] = []
    tool_calls: list[str] = []
    for entry in branch:
        if entry.get("type") != "message":
            continue
        msg = entry.get("message")
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "user":
            text = _pi_text(msg.get("content"))
            if text:
                user_msgs.append(text)
        elif role == "assistant":
            blocks = msg.get("content")
            for c in blocks if isinstance(blocks, list) else []:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "text" and isinstance(c.get("text"), str) and c["text"]:
                    assistant_msgs.append(c["text"].strip())
                elif c.get("type") == "toolCall":
                    name = c.get("name")
                    tool_calls.append(name if isinstance(name, str) and name else "?")
        elif role == "bashExecution":
            # The operator's own `!command`, not a model tool call -- kept in
            # the histogram under a distinct name so the two never blur.
            tool_calls.append("bash!")

    cwd = header.get("cwd")
    cwd = cwd if isinstance(cwd, str) else ""
    return {
        "user_msgs": user_msgs,
        "assistant_msgs": assistant_msgs,
        "tool_calls": tool_calls,
        "session_id": header.get("id"),
        "created_at": header.get("timestamp"),
        "cwd": cwd,
        "project": _project_key(cwd),
        "session_file": str(path),
        "last_entry_id": last_id,
        "entry_count": len(branch),
    }


# ---------- Antigravity CLI (agy) transcript JSONL ----------
#
# Measured against agy 1.5.20 (ANTIGRAVITY-CLI-PLAN.md). One *step* per line:
# `step_index` (int), `source` (USER_EXPLICIT, MODEL, SYSTEM, SYSTEM_SDK),
# `type` (USER_INPUT, PLANNER_RESPONSE, SYSTEM_MESSAGE, GENERIC, ...), `status`
# (DONE, ERROR), `created_at`, `content` (str, absent or null), and on a
# PLANNER_RESPONSE `tool_calls: [{"name", "args"}]`. GENERIC steps are tool
# results. SYSTEM_MESSAGE steps are hook and system injections -- the Brain
# preload, a Stop-hook gate reason -- and are never user turns: quoting the
# gate reason as "what the user asked for" would put the Brain's own words in
# the user's mouth in the next session's preload.

class AntigravityTranscriptError(RuntimeError):
    """The transcript is missing, unreadable, or holds no agy steps."""


ANTIGRAVITY_USER_INPUT = "USER_INPUT"
ANTIGRAVITY_PLANNER_RESPONSE = "PLANNER_RESPONSE"
# How agy records a call to *any* MCP tool; the real tool is in args.ToolName.
ANTIGRAVITY_MCP_CALL = "call_mcp_tool"
# The tool names that count as "the model saved to the Brain" -- what stop.py's
# BRAIN_SAVE_TOOL_NAMES holds in bare form.
BRAIN_SAVE_TOOLS = frozenset({"brain_save", "brain_checkpoint"})

# agy wraps what the user typed in <USER_REQUEST> and appends its own blocks
# after it (<ADDITIONAL_METADATA> with the local time, <USER_SETTINGS_CHANGE>
# on a model switch). A wrapper cut off by a truncated write keeps its text.
_AGY_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>(.*?)(?:</USER_REQUEST>|\Z)", re.DOTALL)
# Without a wrapper, those trailing blocks are still agy's, not the user's.
_AGY_TRAILING_BLOCK_RE = re.compile(
    r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?(?:</\1>|\Z)", re.DOTALL)


def antigravity_user_text(content) -> str:
    """The user's own text from a USER_INPUT step's content, or ''."""
    if not isinstance(content, str):
        return ""
    requests = _AGY_USER_REQUEST_RE.findall(content)
    if requests:
        return "\n\n".join(r.strip() for r in requests if r.strip())
    return _AGY_TRAILING_BLOCK_RE.sub("", content).strip()


def antigravity_tool_name(call) -> str:
    """The name a checkpoint and the save gate should see for one agy tool call.

    An MCP call is recorded as `call_mcp_tool` with the real tool in
    `args.ToolName` (server in `args.ServerName`, e.g. `ai-brain_brain`), so it
    is reported by that ToolName: `brain_save`, not `call_mcp_tool`. Anything
    malformed is '?', like the other parsers. THE definition -- the agy hooks
    import it rather than re-reading `args` themselves.
    """
    if not isinstance(call, dict):
        return "?"
    name = call.get("name")
    if not isinstance(name, str) or not name:
        return "?"
    if name == ANTIGRAVITY_MCP_CALL:
        args = call.get("args")
        tool = args.get("ToolName") if isinstance(args, dict) else None
        if isinstance(tool, str) and tool:
            return tool
    return name


def is_brain_save_call(call) -> bool:
    """True when one agy tool call is a brain_save / brain_checkpoint call."""
    return antigravity_tool_name(call) in BRAIN_SAVE_TOOLS


def antigravity_conversation_id(path: Path) -> str:
    """The conversation id for a transcript path.

    agy writes `.../brain/<conversationId>/.system_generated/logs/<file>.jsonl`;
    for that shape the id is the `<conversationId>` directory. Any other path
    (a copy, a fixture) falls back to the file stem.
    """
    parts = Path(path).parts
    if len(parts) >= 4 and parts[-2] == "logs" and parts[-3] == ".system_generated":
        return parts[-4]
    return Path(path).stem


def _int_or_none(value):
    # bool is an int subclass; `"step_index": true` is not a step index.
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse_antigravity_transcript(path: Path) -> dict:
    """Same shape parse_claude_transcript returns, plus agy metadata.

    The transcript has no cwd, so `cwd` is '' and `project` is None: the caller
    (the Stop hook, from its payload's `cwd`; the CLI, from its positional
    argument) supplies the project. Tool *calls* drive the histogram, as for pi
    and cherryd; a denied call stays in it, and `ended_in_error` says whether
    the last step failed.
    """
    path = Path(path).expanduser()
    if not path.exists():
        raise AntigravityTranscriptError(f"no such transcript: {path}")
    if path.is_dir():
        raise AntigravityTranscriptError(
            f"{path} is a directory; pass its .system_generated/logs/transcript_full.jsonl")
    try:
        objects = list(_iter_json_objects(path))
    except OSError as e:
        raise AntigravityTranscriptError(f"cannot read {path}: {e}") from e

    user_msgs: list[str] = []
    assistant_msgs: list[str] = []
    tool_calls: list[str] = []
    steps = 0
    system_messages = 0
    last_step_index = None
    created_at = None
    last_status = None
    for obj in objects:
        stype = obj.get("type")
        if not isinstance(stype, str) or not stype:
            continue  # not a step
        steps += 1
        idx = _int_or_none(obj.get("step_index"))
        if idx is not None and (last_step_index is None or idx > last_step_index):
            last_step_index = idx
        if created_at is None and isinstance(obj.get("created_at"), str):
            created_at = obj["created_at"]
        status = obj.get("status")
        last_status = status if isinstance(status, str) else None

        if stype == ANTIGRAVITY_USER_INPUT:
            text = antigravity_user_text(obj.get("content"))
            if text:
                user_msgs.append(text)
        elif stype == ANTIGRAVITY_PLANNER_RESPONSE:
            text = _as_text(obj.get("content"))
            if text:
                assistant_msgs.append(text)
            calls = obj.get("tool_calls")
            for call in calls if isinstance(calls, list) else []:
                tool_calls.append(antigravity_tool_name(call))
        elif stype == "SYSTEM_MESSAGE":
            system_messages += 1
        # GENERIC (tool results) and unknown types carry nothing a checkpoint uses.

    if not steps:
        raise AntigravityTranscriptError(f"{path} is not an agy transcript (no steps)")

    return {
        "user_msgs": user_msgs,
        "assistant_msgs": assistant_msgs,
        "tool_calls": tool_calls,
        "session_id": antigravity_conversation_id(path),
        "created_at": created_at,
        "cwd": "",
        "project": None,
        "transcript_file": str(path),
        "last_step_index": last_step_index,
        "step_count": steps,
        "system_messages": system_messages,
        "ended_in_error": last_status == "ERROR",
    }


# ---------- checkpoint rendering ----------

def render_checkpoint(parsed: dict, *, source: str, project: str | None) -> str:
    user_msgs = parsed["user_msgs"]
    assistant_msgs = parsed["assistant_msgs"]
    tool_counts = Counter(parsed["tool_calls"])

    lines: list[str] = []
    lines.append(f"# Session checkpoint ({source})")
    lines.append("")
    lines.append(f"- project: {project or 'unknown'}")
    lines.append(f"- machine: {_vault.machine_name()}")
    lines.append(f"- captured: {datetime.now().isoformat(timespec='seconds')}")
    if parsed.get("cwd"):
        lines.append(f"- cwd: {parsed['cwd']}")
    if parsed.get("created_at"):
        lines.append(f"- session started: {parsed['created_at']}")
    lines.append(f"- user turns: {len(user_msgs)}")
    lines.append(f"- assistant turns: {len(assistant_msgs)}")
    if tool_counts:
        top = ", ".join(f"{n}x{name}" for name, n in tool_counts.most_common(8))
        lines.append(f"- tool calls: {sum(tool_counts.values())} ({top})")
    lines.append("")

    lines.append("## What the user asked for")
    lines.append("")
    for i, msg in enumerate(user_msgs[:8], 1):
        snippet = msg.replace("\n", " ")[:300]
        lines.append(f"{i}. {snippet}")
    if len(user_msgs) > 8:
        lines.append(f"... and {len(user_msgs) - 8} more user turns")
    lines.append("")

    lines.append("## Final assistant message")
    lines.append("")
    if assistant_msgs:
        lines.append(assistant_msgs[-1][:2000])
    lines.append("")

    return "\n".join(lines)


def _worth_checkpointing(parsed: dict) -> bool:
    if len(parsed["user_msgs"]) < 1:
        return False  # nothing meaningful happened
    # user typed but the model never did anything -- not worth a checkpoint
    return bool(parsed["assistant_msgs"] or parsed["tool_calls"])


def write_session_checkpoint(transcript_path: str | None, project: str | None,
                             source: str) -> Path | None:
    """Claude Code hook path: parse a transcript JSONL and write a checkpoint."""
    if not project:
        project = "unknown"
    if not transcript_path:
        return None
    parsed = parse_claude_transcript(Path(transcript_path))
    if not _worth_checkpointing(parsed):
        return None
    body = render_checkpoint(parsed, source=source, project=project)
    return _vault.write_checkpoint(project, body)


# ---------- cherryd checkpoint state (dedup across timer runs) ----------

def _state_path() -> Path:
    return _vault.vault_root() / ".state" / "harness-checkpoints.json"


def _load_state() -> dict:
    try:
        state = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):  # UnicodeDecodeError and JSONDecodeError are ValueErrors
        return {}
    return state if isinstance(state, dict) else {}


def _save_state(state: dict) -> None:
    p = _state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    # Through vault's writer, not a hand-rolled `<name>.tmp`: two harness timers
    # firing at once (a cadence checkpoint and a shutdown checkpoint) shared that
    # fixed temp name and could interleave their JSON into it.
    _vault._atomic_write(p, json.dumps(state, indent=1, sort_keys=True))


def checkpoint_cherryd(db_path: Path, *, session_id: int | None = None,
                       project: str | None = None, all_sessions: bool = False,
                       force: bool = False) -> list[dict]:
    """Write a checkpoint for one or all cherryd sessions that have new activity.

    Returns one result dict per session considered, each carrying `written`
    (the checkpoint path, or None) and a `reason` when skipped -- a timer wants
    a quiet no-op, not an error, when nothing has happened since the last run.
    """
    sessions = cherryd_sessions(db_path)
    if not sessions:
        raise CherrydError(f"no sessions in {db_path}")
    parsed_cache: dict[int, dict] = {}
    if session_id is not None:
        sessions = [s for s in sessions if s["id"] == session_id]
        if not sessions:
            raise CherrydError(f"no session {session_id} in {db_path}")
    elif not all_sessions:
        # Newest-first, but skip past sessions with nothing in them yet: opening
        # a fresh session in the TUI must not shadow the long-running one that
        # actually holds the work. Bounded so a big log stays cheap to scan.
        chosen = sessions[0]
        for s in sessions[:_DEFAULT_SCAN_LIMIT]:
            parsed_cache[s["id"]] = parse_cherryd_session(db_path, s["id"])
            if _worth_checkpointing(parsed_cache[s["id"]]):
                chosen = s
                break
        sessions = [chosen]

    state = _load_state()
    db_key = str(db_path.resolve())
    results: list[dict] = []
    for s in sessions:
        key = f"{db_key}::{s['id']}"
        parsed = parsed_cache.get(s["id"]) or parse_cherryd_session(db_path, s["id"])
        result = {
            "session_id": s["id"],
            "project": project or parsed["project"] or "unknown",
            "last_event_id": parsed["last_event_id"],
            "written": None,
            "reason": None,
        }
        if not force and state.get(key) == parsed["last_event_id"]:
            result["reason"] = "no new events since last checkpoint"
        elif not _worth_checkpointing(parsed):
            result["reason"] = "no completed exchange yet"
        else:
            body = render_checkpoint(parsed, source=f"cherryd:session-{s['id']}",
                                     project=result["project"])
            result["written"] = _vault.write_checkpoint(result["project"], body)
            state[key] = parsed["last_event_id"]
        results.append(result)
    _save_state(state)
    return results


def checkpoint_pi(session_path: Path, *, project: str | None = None,
                  source: str = "pi", force: bool = False) -> dict:
    """Write a checkpoint for one pi session, skipping when nothing is new.

    Shares `harness-checkpoints.json` with the cherryd path: both are the same
    problem (a timer or a lifecycle event firing more often than work happens),
    and one state file keeps that answer in one place. The dedup key is the
    leaf entry id -- pi appends entries, so an unchanged leaf means an
    unchanged conversation.
    """
    parsed = parse_pi_session(session_path)
    state = _load_state()
    key = f"pi::{Path(parsed['session_file']).resolve()}"
    result = {
        "session_id": parsed["session_id"],
        "session_file": parsed["session_file"],
        "source": source,
        "project": project or parsed["project"] or "unknown",
        "last_entry_id": parsed["last_entry_id"],
        "written": None,
        "reason": None,
    }
    if not force and state.get(key) == parsed["last_entry_id"]:
        result["reason"] = "no new entries since last checkpoint"
        return result
    if not _worth_checkpointing(parsed):
        result["reason"] = "no completed exchange yet"
        return result
    body = render_checkpoint(parsed, source=source, project=result["project"])
    result["written"] = _vault.write_checkpoint(result["project"], body)
    state[key] = parsed["last_entry_id"]
    _save_state(state)
    return result


def checkpoint_antigravity(transcript_path: Path, *, project: str | None = None,
                           cwd: str | None = None, source: str = "antigravity",
                           force: bool = False) -> dict:
    """Write a checkpoint for one agy conversation, skipping when nothing is new.

    The transcript carries no cwd, so the project is the caller's: `project` (a
    basename, the CLI's positional) or `cwd` (the hook payload's, keyed through
    `vault.project_basename` like every other harness). With neither there is
    no honest project to file it under, and a silent "unknown" would hide the
    checkpoint from the session that needs it, so it raises instead.

    Same state file and result shape as `checkpoint_pi`. The dedup key is the
    conversation id and the value the last `step_index`: agy appends steps, so
    an unchanged last step means an unchanged conversation.
    """
    name = project or _project_key(cwd)
    if not name:
        raise AntigravityTranscriptError(
            "an agy transcript records no working directory: pass the project "
            "(the CLI's positional argument, or the hook payload's cwd)")
    parsed = parse_antigravity_transcript(transcript_path)
    if isinstance(cwd, str) and cwd:
        parsed["cwd"] = cwd
        parsed["project"] = _project_key(cwd)
    state = _load_state()
    key = f"antigravity::{parsed['session_id']}"
    marker = parsed["last_step_index"]
    result = {
        "session_id": parsed["session_id"],
        "session_file": parsed["transcript_file"],
        "source": source,
        "project": name,
        "last_step_index": marker,
        "written": None,
        "reason": None,
    }
    # A transcript with no step_index at all has no marker; never call that
    # "unchanged", or the first run (state.get -> None) would match it.
    if not force and marker is not None and state.get(key) == marker:
        result["reason"] = "no new steps since last checkpoint"
        return result
    if not _worth_checkpointing(parsed):
        result["reason"] = "no completed exchange yet"
        return result
    body = render_checkpoint(parsed, source=source, project=name)
    result["written"] = _vault.write_checkpoint(name, body)
    state[key] = marker
    _save_state(state)
    return result
