"""Malformed input must degrade, never raise (F42-77).

Every transcript/session reader in this repo reads files another process wrote
(Claude Code, pi, cherryd, a sync tool, a crashed writer). One bad byte or one
non-object JSON line used to raise out of the parser and lose the whole
checkpoint / compaction / audit row. The class of bug is "a parser assumed its
input shape", so the invariant test feeds EVERY entry point the same hostile
shapes, interleaved with good records, and asserts the good records survive.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import timedelta
from pathlib import Path

import pytest

import stop
from brain_mcp import compact, transcript, vault

from test_compact_rollups import (
    TODAY, _aged_checkpoint, _compact, _project_with_aging_checkpoints, _rollups, _stamp,
)

# Each is one raw line (bytes). Interleaved between every pair of good records.
JUNK_LINES: list[bytes] = [
    b'{"type": "user", "message": {"role": "user", "content": "caf\xff\xfe\xc3("}}',  # invalid UTF-8 inside
    b"\xff\xfe\xfd garbage",                                                          # invalid UTF-8 whole line
    b"5",                                                                             # number
    b"[1, 2]",                                                                        # list
    b'"a string"',                                                                    # string
    b"null",                                                                          # null
    b'{"type": "user", "message": {"role": "us',                                      # truncated
    b"",                                                                              # empty
    b'{"message": "a string, not an object"}',                                        # message is a string
]


def _interleave(good: list[dict]) -> bytes:
    out: list[bytes] = []
    for rec in good:
        out.extend(JUNK_LINES)
        out.append(json.dumps(rec).encode("utf-8"))
    out.extend(JUNK_LINES)
    return b"\n".join(out) + b"\n"


# ------------------------------------------------------------------- claude

def _claude_good() -> list[dict]:
    return [
        {"type": "user", "message": {"role": "user", "content": "hello there"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "done please"},
            {"type": "tool_use", "name": "Read", "input": {}}]}},
    ]


def _parse_claude(tmp_path: Path) -> dict:
    p = tmp_path / "t.jsonl"
    p.write_bytes(_interleave(_claude_good()))
    return transcript.parse_claude_transcript(p)


def _check_claude(r: dict) -> None:
    assert "hello there" in r["user_msgs"]
    assert "done please" in r["assistant_msgs"]
    assert "Read" in r["tool_calls"]


# ----------------------------------------------------------------------- pi

def _parse_pi(tmp_path: Path) -> dict:
    cwd = tmp_path / "proj."          # trailing dot: project key must come from project_basename
    good = [
        {"type": "session", "id": "s1", "cwd": str(cwd), "timestamp": "2026-01-01T00:00:00Z"},
        {"type": "message", "id": "e1", "parentId": None,
         "message": {"role": "user", "content": "pi question"}},
        {"type": "message", "id": "e2", "parentId": "e1", "message": "a string, not a dict"},
        {"type": "message", "id": "e3", "parentId": "e2",
         "message": {"role": "assistant", "content": [
             {"type": "text", "text": "pi answer"}, {"type": "toolCall", "name": "bash"}]}},
    ]
    p = tmp_path / "s.jsonl"
    p.write_bytes(_interleave(good))
    return transcript.parse_pi_session(p)


def _check_pi(r: dict) -> None:
    assert r["user_msgs"] == ["pi question"]
    assert r["assistant_msgs"] == ["pi answer"]
    assert r["tool_calls"] == ["bash"]
    assert r["project"] == "proj"       # vault.project_basename, not Path(cwd).name


# ------------------------------------------------------------------ cherryd

def _make_cherryd(path: Path, cwd: str) -> Path:
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE projects (id INTEGER PRIMARY KEY, cwd TEXT);
        CREATE TABLE sessions (id INTEGER PRIMARY KEY, created_at TEXT, project_id INTEGER);
        CREATE TABLE events (id INTEGER PRIMARY KEY, session_id INTEGER, seq INTEGER,
                             kind TEXT, payload, ts TEXT);
    """)
    db.execute("INSERT INTO projects VALUES (1, ?)", (cwd,))
    db.execute("INSERT INTO sessions VALUES (1, '2026-01-01', 1)")
    rows: list[tuple] = []

    def add(kind, payload):
        rows.append((kind, payload))

    good = [
        ("user_input", json.dumps({"content": "build it"})),
        ("assistant_text", json.dumps({"content": "built"})),
        ("tool_start", json.dumps({"tool_name": "Bash"})),
        ("turn_complete", json.dumps({})),
    ]
    junk = [
        ("user_input", b'{"content": "\xff\xfe"}'),             # BLOB, invalid UTF-8
        ("user_input", "5"), ("user_input", "[1, 2]"), ("user_input", '"str"'),
        ("user_input", "null"), ("user_input", '{"content": "trunc'), ("user_input", ""),
        ("assistant_text", json.dumps({"content": 5})),          # wrong-typed field
        ("tool_start", json.dumps({"tool_name": ["x"]})),
        (None, json.dumps({"message": "a string"})),
    ]
    for g in good:
        for j in junk:
            add(*j)
        add(*g)
    for seq, (kind, payload) in enumerate(rows, 1):
        db.execute("INSERT INTO events (session_id, seq, kind, payload, ts) VALUES (1, ?, ?, ?, 't')",
                   (seq, kind, payload))
    # TEXT (not BLOB) that is not valid UTF-8: sqlite hands it to Python as text.
    db.execute("INSERT INTO events (session_id, seq, kind, payload, ts) "
               "VALUES (1, 9999, 'user_input', CAST(x'7b2263223a22ff227d' AS TEXT), 't')")
    db.commit()
    db.close()
    return path


def _parse_cherryd(tmp_path: Path) -> dict:
    db = _make_cherryd(tmp_path / "c.db", str(tmp_path / "proj."))
    return transcript.parse_cherryd_session(db, 1)


def _check_cherryd(r: dict) -> None:
    assert r["user_msgs"] == ["build it"]
    assert r["assistant_msgs"] == ["built"]
    assert "Bash" in r["tool_calls"]
    assert r["turns_completed"] == 1
    assert r["project"] == "proj"


# --------------------------------------------------------------- antigravity

def _parse_antigravity(tmp_path: Path) -> dict:
    good = [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
         "content": "<USER_REQUEST>\nagy question\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nt\n"
                    "</ADDITIONAL_METADATA>"},
        {"step_index": 1, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE", "status": "DONE",
         "content": "<SYSTEM_MESSAGE>\npreload\n</SYSTEM_MESSAGE>"},
        {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "content": None, "tool_calls": [
             "not a dict", {"name": ["unhashable"]}, {"name": "call_mcp_tool", "args": "s"},
             {"name": "call_mcp_tool", "args": {"ServerName": "ai-brain_brain",
                                                "ToolName": "brain_save"}}]},
        {"step_index": "3", "source": "MODEL", "type": "PLANNER_RESPONSE", "content": 5},
        {"step_index": 4, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "content": "agy answer", "tool_calls": "not a list"},
    ]
    p = tmp_path / "transcript_full.jsonl"
    p.write_bytes(_interleave(good))
    return transcript.parse_antigravity_transcript(p)


def _check_antigravity(r: dict) -> None:
    assert r["user_msgs"] == ["agy question"]
    assert r["assistant_msgs"] == ["agy answer"]
    assert r["tool_calls"] == ["?", "?", "call_mcp_tool", "brain_save"]
    assert r["last_step_index"] == 4


# --------------------------------------------------------------------- stop

def _parse_stop(tmp_path: Path):
    good = [
        {"type": "user", "message": {"role": "user", "content": "ask"}, "timestamp": "2026-01-01T00:00:00Z"},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "done please"},
            {"type": "tool_use", "name": ["unhashable"]},
            {"type": "tool_use", "name": "brain_save"}]}},
        {"role": "assistant", "message": "a string, no type"},
    ]
    # JUNK_LINES[0] is a *valid* user entry with a bad byte inside; to the stop hook
    # that is a real (later) user turn, so it is left out of this fixture.
    junk = b"\n".join(JUNK_LINES[1:]) + b"\n"
    data = junk
    for rec in good:
        data += json.dumps(rec).encode() + b"\n" + junk
    p = tmp_path / "stop.jsonl"
    p.write_bytes(data)
    return stop._analyze_last_turn(str(p))


def _check_stop(r) -> None:
    last_user, assistant_text, brain_tools, turn_start = r
    assert last_user == "ask"
    assert "done please" in assistant_text
    assert brain_tools == 1
    assert turn_start is not None


ENTRY_POINTS = {
    "claude-transcript": (_parse_claude, _check_claude),
    "pi-session": (_parse_pi, _check_pi),
    "antigravity-transcript": (_parse_antigravity, _check_antigravity),
    "cherryd-session": (_parse_cherryd, _check_cherryd),
    "stop-analysis": (_parse_stop, _check_stop),
}


@pytest.mark.parametrize("name", sorted(ENTRY_POINTS))
def test_every_parser_survives_hostile_lines_and_keeps_the_good_records(
        name: str, tmp_path: Path) -> None:
    parse, check = ENTRY_POINTS[name]
    check(parse(tmp_path))


def test_the_invariant_covers_every_reader_in_transcript() -> None:
    """A new `parse_*` reader must be added to ENTRY_POINTS, not skipped."""
    readers = {n for n in dir(transcript) if n.startswith("parse_")}
    assert readers == {"parse_claude_transcript", "parse_pi_session", "parse_cherryd_session",
                       "parse_antigravity_transcript"}


# ---------------------------------------------------- state loader, bad db

@pytest.mark.parametrize("content", [b"5", b"[1]", b'"s"', b"null", b"\xff\xfe{", b"{trunc", b""],
                         ids=["number", "list", "string", "null", "bad-utf8", "truncated", "empty"])
def test_load_state_always_returns_a_dict(vault_dir: Path, content: bytes) -> None:
    p = transcript._state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content)
    assert transcript._load_state() == {}


def test_load_state_keeps_a_good_dict(vault_dir: Path) -> None:
    p = transcript._state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{"k": 3}', encoding="utf-8")
    assert transcript._load_state() == {"k": 3}


@pytest.mark.parametrize("fn", ["cherryd_sessions", "parse"])
def test_a_corrupt_db_raises_only_cherryderror_and_closes_its_connection(
        fn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"this is not a sqlite database " * 50)
    closed: list[bool] = []

    class Spy(sqlite3.Connection):
        def close(self):
            closed.append(True)
            super().close()

    real = sqlite3.connect
    monkeypatch.setattr(transcript.sqlite3, "connect",
                        lambda *a, **k: real(*a, factory=Spy, **k))
    call = (transcript.cherryd_sessions if fn == "cherryd_sessions"
            else lambda p: transcript.parse_cherryd_session(p, 1))
    with pytest.raises(transcript.CherrydError):
        call(bad)
    assert closed, "the connection was leaked"


# --------------------------------------------------------------- stop hook

def test_role_tolerates_a_non_dict_message() -> None:
    assert stop._role({"message": "text"}) is None
    assert stop._role({"message": ["x"], "role": "user"}) == "user"
    assert stop._role({"message": {"role": "assistant"}}) == "assistant"


def test_the_audit_snippet_has_no_carriage_return(
        vault_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    import io
    t = tmp_path / "t.jsonl"
    t.write_text(json.dumps({"type": "user", "message": {"role": "user",
                 "content": "line one\r\nline two\rthree"}}) + "\n", encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"transcript_path": str(t)})))
    monkeypatch.setattr(stop, "brain_tools_callable", lambda: True)
    with pytest.raises(SystemExit):
        stop.main()
    text = (vault_dir / "activity.md").read_bytes()
    assert b"\r" not in text
    assert text.count(b"\n") == 1


@pytest.mark.parametrize("raw", ["5", "[1]", '"s"', "null"])
def test_a_non_object_payload_does_not_crash_the_hook(
        raw: str, vault_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    monkeypatch.setattr(stop, "brain_tools_callable", lambda: True)
    with pytest.raises(SystemExit) as e:
        stop.main()
    assert e.value.code == 0


@pytest.mark.parametrize("cfg", ["5", "[1]", '{"mcpServers": 5}', "ÿ"],
                         ids=["number", "list", "servers-int", "latin1"])
def test_brain_tools_callable_survives_odd_claude_json(
        cfg: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    f = tmp_path / ".claude.json"
    f.write_bytes(cfg.encode("latin-1"))
    monkeypatch.setattr(stop, "_cli_available", lambda: False)
    monkeypatch.setattr(stop, "_active_config_files", lambda: [f])
    stop.brain_tools_callable()  # no exception


# ------------------------------------------------------------------ compact

def test_a_non_utf8_checkpoint_does_not_stop_the_good_ones_compacting(vault_dir: Path) -> None:
    proj = vault_dir / "projects" / "demo"
    sessions = proj / "sessions"
    good = _project_with_aging_checkpoints(vault_dir)  # two same-day, 10 days old
    bad = sessions / f"{_stamp(10, '1200')}.md"
    bad.write_bytes(b"---\nname: x\n---\n\xff\xfe not utf-8 \xc3(\n")
    before = bad.read_bytes()

    _compact(vault_dir, proj)

    assert bad.exists() and bad.read_bytes() == before     # left in place, untouched
    rolled = _rollups(proj)
    assert len(rolled) == 1
    text = rolled[0].read_text(encoding="utf-8")
    assert f"{_stamp(10, '0900')}.md" in text and f"{_stamp(10, '1700')}.md" in text
    assert not (sessions / f"{_stamp(10, '0900')}.md").exists()


def test_an_unreadable_existing_bucket_is_never_overwritten(
        vault_dir: Path, capsys) -> None:
    proj = vault_dir / "projects" / "demo"
    _project_with_aging_checkpoints(vault_dir)
    daily = proj / "sessions" / "daily"
    daily.mkdir(parents=True)
    target = daily / f"{(TODAY - timedelta(days=10)).isoformat()}.md"
    target.write_bytes(b"---\nname: x\n---\n\xff\xfe precious history\n")
    before = target.read_bytes()

    _compact(vault_dir, proj)

    assert target.read_bytes() == before
    # nothing was deleted either: the sources stay for the next run
    assert (proj / "sessions" / f"{_stamp(10, '0900')}.md").exists()
    assert (proj / "sessions" / f"{_stamp(10, '1700')}.md").exists()
    assert "cannot read existing" in capsys.readouterr().err


def test_a_non_utf8_rollup_is_skipped_by_the_frontmatter_backfill(vault_dir: Path) -> None:
    proj = vault_dir / "projects" / "demo"
    daily = proj / "sessions" / "daily"
    daily.mkdir(parents=True)
    bad = daily / "2026-01-01.md"
    bad.write_bytes(b"\xff\xfe no header")
    _aged_checkpoint(proj / "sessions", _stamp(0, "2359"), "demo")
    compact._compact_project(proj, vault_dir / "archive", False)
    assert bad.read_bytes() == b"\xff\xfe no header"
