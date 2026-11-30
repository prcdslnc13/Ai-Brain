#!/usr/bin/env python3
"""Antigravity CLI Stop hook: turn analysis, audit row, save-promise gate, cadence checkpoint.

The agy counterpart of hooks/stop.py, plus the checkpoint job that agy has no
other event for. Four jobs, in order, each fault-isolated so one failing never
costs the others:

a. **Analyse the last turn** from `transcriptPath` (agy's payload carries no
   response text). The turn starts at the last `USER_INPUT` step; the model's
   text is every `PLANNER_RESPONSE` content after it. A save is the save-event
   record (`vault.count_save_events` since the USER_INPUT step's `created_at`,
   which the MCP server's brain_save / brain_checkpoint append to), or a
   brain_save / brain_checkpoint `call_mcp_tool` call in the turn whose result
   step did not fail. A call that the permission system refused is followed by
   a result step with status ERROR, and is not a save. Calls and their result
   steps appear in order, one result per call.

   `count_save_events` is asked with no session id: the MCP server agy spawns
   records events with no session (it has no CLAUDE_CODE_SESSION_ID), and if
   agy was started from a Claude Code shell it inherits *that* session's id,
   which never equals the conversation id. Matching any session can only
   credit another session's save -- a false pass of a nag gate, never a false
   block.

b. **Audit**: the same `activity.md` row as hooks/stop.py, through the same
   `_common.append_activity`, with account `antigravity`; `re=Y` on a Stop
   that follows a gate continuation (`executionNum > 0`).

c. **Gate**: a save promise (`_savesig.is_save_promise` on the turn's model
   text), no save, BRAIN_STOP_GATE on, a normal end (`terminationReason ==
   NO_TOOL_CALL`) and the loop guard -> `{"decision": "continue", "reason":
   AGY_GATE_REASON}`. LOOP GUARD: agy's docs say to check
   `continuationActive`, but in the live probe it stayed false on every call
   while `executionNum` counted 0..10 (the CLI stopped forcing after 10). So
   continue only when `executionNum == 0` exactly AND `continuationActive` is
   not true; a missing or non-int `executionNum` never blocks.

d. **Cadence checkpoint**: agy has no compaction or session-end event, so this
   is the only place a structural checkpoint can come from. Every
   BRAIN_AGY_CHECKPOINT_EVERY user turns (default 3, pi's
   BRAIN_PI_CHECKPOINT_EVERY default; 0 disables), on a normal end, never on a
   Stop that returned "continue". Stateless on our side: the turns are counted
   from the transcript as USER_INPUT steps after the step_index recorded by
   `checkpoint_antigravity`'s own dedup state, so "N turns since the last
   checkpoint" survives cancelled turns, and an unchanged conversation writes
   nothing. Each checkpoint is a new timestamped file in
   `projects/<p>/sessions/`, as pi's are; brain-compact rolls them up.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections import deque
from pathlib import Path

import _agy
from _agy import ACCOUNT, int_field, log, project_of, str_field

CHECKPOINT_EVERY_ENV = "BRAIN_AGY_CHECKPOINT_EVERY"
CHECKPOINT_EVERY_DEFAULT = 3
CHECKPOINT_SOURCE = "antigravity:stop"
NORMAL_END = "NO_TOOL_CALL"

USER_INPUT = "USER_INPUT"
PLANNER_RESPONSE = "PLANNER_RESPONSE"
SYSTEM_MESSAGE = "SYSTEM_MESSAGE"
# Cheap byte pre-filters so only lines that can matter are json-parsed. A
# `"type"` inside a string value is escaped (`\"type\"`), so it cannot match.
_USER_INPUT_HINT = re.compile(rb'"type"\s*:\s*"USER_INPUT"')
_STEP_HINT = re.compile(rb'"type"\s*:\s*"')


def _loads(raw: bytes) -> dict | None:
    try:
        obj = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def checkpoint_every() -> int:
    raw = os.environ.get(CHECKPOINT_EVERY_ENV)
    if raw is None or not raw.strip():
        return CHECKPOINT_EVERY_DEFAULT
    try:
        n = int(raw.strip())
    except ValueError:
        return CHECKPOINT_EVERY_DEFAULT
    return max(0, n)


# ---- a. the last turn ---------------------------------------------------------

def analyze_last_turn(transcript_path: str | None) -> dict:
    """The last turn of an agy transcript, read from the end.

    Returns user_text (wrapper removed), model_text, saved_calls (brain save
    calls whose result did not fail), denied_calls, turn_start (epoch seconds
    of the USER_INPUT step, or None) and found (a USER_INPUT step was seen).
    """
    from _common import iter_lines_backwards, parse_timestamp
    from brain_mcp.transcript import antigravity_user_text, is_brain_save_call

    out = {"user_text": "", "model_text": "", "saved_calls": 0, "denied_calls": 0,
           "turn_start": None, "found": False}
    if not transcript_path:
        return out
    p = Path(transcript_path)
    if not p.is_file():
        return out

    steps: list[tuple[str, str | None, object, object]] = []  # newest first
    try:
        for raw in iter_lines_backwards(p):
            raw = raw.strip()
            if not raw or not _STEP_HINT.search(raw):
                continue
            obj = _loads(raw)
            if obj is None:
                continue
            stype = obj.get("type")
            if not isinstance(stype, str):
                continue
            if stype == USER_INPUT:
                out["user_text"] = antigravity_user_text(obj.get("content"))
                out["turn_start"] = parse_timestamp(obj.get("created_at"))
                out["found"] = True
                break
            status = obj.get("status") if isinstance(obj.get("status"), str) else None
            if stype == PLANNER_RESPONSE:
                steps.append((stype, status, obj.get("content"), obj.get("tool_calls")))
            elif stype != SYSTEM_MESSAGE:
                steps.append((stype, status, None, None))  # a tool result
    except OSError as e:
        log(f"stop: cannot read transcript {p}: {e}")
        return out

    texts: list[str] = []
    pending: deque[bool] = deque()  # per issued call: is it a brain save?
    for stype, status, content, calls in reversed(steps):
        if stype == PLANNER_RESPONSE:
            if isinstance(content, str) and content.strip():
                texts.append(content)
            for call in calls if isinstance(calls, list) else []:
                pending.append(is_brain_save_call(call))
        elif pending:
            if pending.popleft():
                if status == "ERROR":
                    out["denied_calls"] += 1
                else:
                    out["saved_calls"] += 1
    out["model_text"] = "\n".join(texts).strip()
    return out


def saved_this_turn(turn: dict) -> bool:
    if turn["saved_calls"] > 0:
        return True
    if turn["turn_start"] is None:
        return False
    try:
        from brain_mcp.vault import count_save_events
    except Exception as e:
        log(f"stop: count_save_events unavailable: {e}")
        return False
    return count_save_events(since=turn["turn_start"], session_id=None) > 0


# ---- d. cadence checkpoint ----------------------------------------------------

def turns_since_checkpoint(transcript_path: str, limit: int) -> int:
    """USER_INPUT steps after the last checkpointed step_index, counted up to `limit`."""
    from _common import iter_lines_backwards
    from brain_mcp import transcript as T

    key = f"antigravity::{T.antigravity_conversation_id(Path(transcript_path))}"
    marker = T._load_state().get(key)  # checkpoint_antigravity's own dedup record
    if not isinstance(marker, int) or isinstance(marker, bool):
        marker = None
    count = 0
    for raw in iter_lines_backwards(Path(transcript_path)):
        if not _USER_INPUT_HINT.search(raw):
            continue
        obj = _loads(raw.strip())
        if obj is None or obj.get("type") != USER_INPUT:
            continue
        idx = obj.get("step_index")
        if (marker is not None and isinstance(idx, int) and not isinstance(idx, bool)
                and idx <= marker):
            break
        count += 1
        if count >= limit:
            break
    return count


def maybe_checkpoint(transcript_path: str | None, cwd: str | None) -> dict | None:
    every = checkpoint_every()
    if every <= 0 or not transcript_path or not cwd:
        return None
    if not Path(transcript_path).is_file():
        return None
    if turns_since_checkpoint(transcript_path, every) < every:
        return None
    from brain_mcp.transcript import checkpoint_antigravity
    return checkpoint_antigravity(Path(transcript_path), cwd=cwd, source=CHECKPOINT_SOURCE)


# ---- the hook -----------------------------------------------------------------

def _yn(flag: bool) -> str:
    return "Y" if flag else "N"


def _tools_available() -> bool:
    """`too`: the agy model reaches the Brain through the plugin's MCP server,
    which runs on this same venv; if brain_mcp imports here, it can run there."""
    try:
        import importlib.util
        return importlib.util.find_spec("brain_mcp.server") is not None
    except Exception:
        return False


def build(payload: dict) -> dict:
    cwd = str_field(payload, "cwd")
    transcript_path = str_field(payload, "transcriptPath")
    execution_num = int_field(payload, "executionNum")
    continuation = payload.get("continuationActive") is True
    reason = str_field(payload, "terminationReason")
    reentry = (execution_num is not None and execution_num > 0) or continuation
    guard_allows = execution_num == 0 and not continuation

    # a. the turn
    turn = {"user_text": "", "model_text": "", "saved_calls": 0, "denied_calls": 0,
            "turn_start": None, "found": False}
    try:
        turn = analyze_last_turn(transcript_path)
    except Exception as e:
        log(f"stop analyse: {type(e).__name__}: {e}")
    user_text = turn["user_text"] or str_field(payload, "lastUserInput") or ""
    try:
        saved = saved_this_turn(turn)
    except Exception as e:
        log(f"stop save events: {e}")
        saved = turn["saved_calls"] > 0

    from _savesig import AGY_GATE_REASON, gate_enabled, is_save_promise, is_save_signal, nudge_enabled
    promised = is_save_promise(turn["model_text"])
    signal = is_save_signal(user_text)

    # b. audit row
    try:
        from _common import append_activity, now_stamp
        try:
            from brain_mcp.transcript import is_system_turn
            system_turn = is_system_turn(user_text)
        except Exception:
            system_turn = False
        project = project_of(cwd) or "unknown"
        snippet = user_text.replace("\r", " ").replace("\n", " ")[:80]
        columns = (
            f"[sig={_yn(signal)} sav={_yn(saved)} nud={_yn(signal and nudge_enabled())} "
            f"pro={_yn(promised)} too={_yn(_tools_available())} sys={_yn(system_turn)} "
            f"re={_yn(reentry)}]"
        )
        append_activity(f"{now_stamp()} {ACCOUNT} {project} {columns} — {snippet}")
    except Exception as e:
        log(f"stop audit: {type(e).__name__}: {e}")

    # c. gate
    if (promised and not saved and gate_enabled() and reason == NORMAL_END
            and guard_allows):
        return {"decision": "continue", "reason": AGY_GATE_REASON}

    # d. checkpoint (normal end only; never on a gated Stop, returned above)
    if reason == NORMAL_END:
        try:
            result = maybe_checkpoint(transcript_path, cwd)
            if result and result.get("written"):
                log(f"stop: checkpoint written to {result['written']}")
        except Exception as e:
            log(f"stop checkpoint: {type(e).__name__}: {e}")
    return {}


if __name__ == "__main__":
    _agy.run(build)
    sys.exit(0)
