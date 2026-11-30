"""Antigravity CLI (`agy`) transcripts become checkpoints like every other harness's.

The fixtures under `fixtures/antigravity/` are real `transcript_full.jsonl` files from
agy 1.5.20 probe sessions (2026-11-30), trimmed: each ~49 KB injected system message
keeps its real wrapper head and truncation tail, and the probe user's home directory is
replaced with `/home/agy-user/`.

- `stop-continuations.jsonl`: one user request, then ten Stop-hook continuations, each a
  SYSTEM_MESSAGE ("Stop hook blocked termination: ...") followed by a model reply.
- `denied-mcp-call.jsonl`: an MCP call refused by permissions; the session ends on a
  GENERIC step with status ERROR and no final model text.
- `mcp-calls.jsonl`: two successful `call_mcp_tool` calls and a final answer.

The property under test throughout: SYSTEM_MESSAGE steps (the Brain's own preload and
gate reasons arrive that way) are never quoted as what the user asked for.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from brain_mcp import cli, transcript

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "antigravity"
STOP = FIXTURES / "stop-continuations.jsonl"
DENIED = FIXTURES / "denied-mcp-call.jsonl"
MCP = FIXTURES / "mcp-calls.jsonl"

CONVERSATION = "5a36cc7e-96e0-421a-bd47-da03c28c4e76"


def _as_agy_layout(src: Path, root: Path, conversation: str = CONVERSATION) -> Path:
    """Copy a fixture to where agy writes it: brain/<id>/.system_generated/logs/."""
    dst = root / "brain" / conversation / ".system_generated" / "logs" / "transcript_full.jsonl"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    return dst


def _append_step(path: Path, step: dict) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(step) + "\n")


def _checkpoints(vault_dir: Path, project: str) -> list[Path]:
    sessions = vault_dir / "projects" / project / "sessions"
    return sorted(sessions.glob("*.md")) if sessions.is_dir() else []


# --------------------------------------------------------------------- parse --

def test_stop_continuations_are_not_user_turns() -> None:
    r = transcript.parse_antigravity_transcript(STOP)
    assert r["user_msgs"] == [
        "Reply in one short line: what are the first and the last secret words in your "
        "system messages? If you see none, say NONE."
    ]
    assert r["system_messages"] == 11          # the preload + ten gate reasons
    assert not any("Stop hook" in m or "SYSTEM_MESSAGE" in m for m in r["user_msgs"])
    assert len(r["assistant_msgs"]) == 11
    assert r["assistant_msgs"][0].startswith("First secret word: APRICOT")
    assert r["assistant_msgs"][-1] == "PINEAPPLE"
    assert r["tool_calls"] == []
    assert r["last_step_index"] == 22
    assert r["ended_in_error"] is False
    assert r["created_at"] == "2026-11-30T18:53:11Z"


def test_mcp_calls_are_named_by_their_tool() -> None:
    r = transcript.parse_antigravity_transcript(MCP)
    assert r["tool_calls"] == ["read_file", "read_file", "brain_stats", "brain_recall"]
    assert "call_mcp_tool" not in r["tool_calls"]
    assert len(r["user_msgs"]) == 1
    assert r["user_msgs"][0].startswith("Do two things.")
    assert "ADDITIONAL_METADATA" not in r["user_msgs"][0]
    assert "USER_SETTINGS_CHANGE" not in r["user_msgs"][0]
    assert r["assistant_msgs"][-1].startswith("1) **Visible codes:**")
    assert r["last_step_index"] == 11
    assert r["ended_in_error"] is False


def test_an_error_terminated_session_still_parses() -> None:
    r = transcript.parse_antigravity_transcript(DENIED)
    assert r["ended_in_error"] is True
    assert r["assistant_msgs"] == []           # it died before saying anything
    assert r["tool_calls"] == ["read_file", "read_file", "brain_stats"]
    assert r["last_step_index"] == 8
    assert transcript._worth_checkpointing(r)  # the calls are the work done


def test_the_fixtures_are_scrubbed() -> None:
    for f in FIXTURES.glob("*.jsonl"):
        text = f.read_text(encoding="utf-8")
        assert "/Users/" not in text and "/private/tmp" not in text, f.name
        assert len(text) < 16_000, f"{f.name} is not trimmed"


def test_a_missing_transcript_raises_like_the_pi_parser(tmp_path: Path) -> None:
    with pytest.raises(transcript.PiSessionError):
        transcript.parse_pi_session(tmp_path / "nope.jsonl")
    with pytest.raises(transcript.AntigravityTranscriptError, match="no such transcript"):
        transcript.parse_antigravity_transcript(tmp_path / "nope.jsonl")


@pytest.mark.parametrize("content", [b"", b"\n\n", b"5\n[1]\n\xff\xfe\n"],
                         ids=["empty", "blank-lines", "no-objects"])
def test_a_file_with_no_steps_raises_like_the_pi_parser(tmp_path: Path, content: bytes) -> None:
    p = tmp_path / "t.jsonl"
    p.write_bytes(content)
    with pytest.raises(transcript.PiSessionError):
        transcript.parse_pi_session(p)
    with pytest.raises(transcript.AntigravityTranscriptError, match="no steps"):
        transcript.parse_antigravity_transcript(p)


def test_a_directory_is_refused_with_a_pointer(tmp_path: Path) -> None:
    with pytest.raises(transcript.AntigravityTranscriptError, match="transcript_full.jsonl"):
        transcript.parse_antigravity_transcript(tmp_path)


# ------------------------------------------------------------------- helpers --

@pytest.mark.parametrize("content, expected", [
    ("<USER_REQUEST>\nhello\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nt\n</ADDITIONAL_METADATA>",
     "hello"),
    ("<USER_REQUEST>\nfirst\n</USER_REQUEST>\n<USER_REQUEST>second</USER_REQUEST>",
     "first\n\nsecond"),
    ("<USER_REQUEST>\ncut off by a truncated write", "cut off by a truncated write"),
    ("bare text\n<USER_SETTINGS_CHANGE>\nmodel\n</USER_SETTINGS_CHANGE>", "bare text"),
    ("<ADDITIONAL_METADATA>\nonly metadata\n</ADDITIONAL_METADATA>", ""),
    ("<USER_REQUEST>\n   \n</USER_REQUEST>", ""),
    (None, ""),
    (5, ""),
], ids=["wrapped", "two-requests", "unclosed", "no-wrapper", "metadata-only", "blank",
        "none", "int"])
def test_the_user_request_wrapper_is_stripped(content, expected) -> None:
    assert transcript.antigravity_user_text(content) == expected


@pytest.mark.parametrize("call, name", [
    ({"name": "call_mcp_tool", "args": {"ServerName": "ai-brain_brain",
                                        "ToolName": "brain_save", "Arguments": {}}}, "brain_save"),
    ({"name": "read_file", "args": {"Path": "/x"}}, "read_file"),
    ({"name": "call_mcp_tool", "args": {"ServerName": "s"}}, "call_mcp_tool"),
    ({"name": "call_mcp_tool", "args": {"ToolName": ""}}, "call_mcp_tool"),
    ({"name": "call_mcp_tool", "args": "not a dict"}, "call_mcp_tool"),
    ({"name": ""}, "?"),
    ({"name": ["x"]}, "?"),
    ("a string", "?"),
    (None, "?"),
], ids=["mcp", "builtin", "mcp-no-tool", "mcp-empty-tool", "mcp-bad-args", "empty", "list",
        "str", "none"])
def test_antigravity_tool_name(call, name) -> None:
    assert transcript.antigravity_tool_name(call) == name


def test_is_brain_save_call() -> None:
    def mcp(tool):
        return {"name": "call_mcp_tool", "args": {"ServerName": "ai-brain_brain", "ToolName": tool}}
    assert transcript.is_brain_save_call(mcp("brain_save"))
    assert transcript.is_brain_save_call(mcp("brain_checkpoint"))
    assert not transcript.is_brain_save_call(mcp("brain_recall"))
    assert not transcript.is_brain_save_call({"name": "call_mcp_tool", "args": {}})
    assert not transcript.is_brain_save_call(None)


def test_the_conversation_id_comes_from_agys_directory(tmp_path: Path) -> None:
    p = _as_agy_layout(MCP, tmp_path)
    assert transcript.antigravity_conversation_id(p) == CONVERSATION
    assert transcript.parse_antigravity_transcript(p)["session_id"] == CONVERSATION
    # Any other location falls back to the file stem.
    assert transcript.antigravity_conversation_id(MCP) == "mcp-calls"
    assert transcript.antigravity_conversation_id(Path("/x/logs/t.jsonl")) == "t"


# ---------------------------------------------------------------- checkpoint --

def test_checkpoint_writes_then_dedups_on_the_last_step(vault_dir: Path, tmp_path: Path) -> None:
    p = _as_agy_layout(MCP, tmp_path)

    first = transcript.checkpoint_antigravity(p, project="demo")
    assert first["written"] and first["reason"] is None
    assert first["session_id"] == CONVERSATION
    assert first["last_step_index"] == 11
    assert first["source"] == "antigravity"
    assert set(first) == {"session_id", "session_file", "source", "project",
                          "last_step_index", "written", "reason"}
    assert len(_checkpoints(vault_dir, "demo")) == 1

    again = transcript.checkpoint_antigravity(p, project="demo")
    assert again["written"] is None
    assert again["reason"] == "no new steps since last checkpoint"
    assert len(_checkpoints(vault_dir, "demo")) == 1

    forced = transcript.checkpoint_antigravity(p, project="demo", force=True)
    assert forced["written"]
    assert len(_checkpoints(vault_dir, "demo")) == 2

    _append_step(p, {"step_index": 12, "source": "MODEL", "type": "PLANNER_RESPONSE",
                     "status": "DONE", "content": "one more thing"})
    newer = transcript.checkpoint_antigravity(p, project="demo")
    assert newer["written"] and newer["last_step_index"] == 12
    assert len(_checkpoints(vault_dir, "demo")) == 3

    state = json.loads(transcript._state_path().read_text(encoding="utf-8"))
    assert state[f"antigravity::{CONVERSATION}"] == 12


def test_conversations_dedup_independently(vault_dir: Path, tmp_path: Path) -> None:
    a = _as_agy_layout(MCP, tmp_path, "conv-a")
    b = _as_agy_layout(MCP, tmp_path, "conv-b")
    assert transcript.checkpoint_antigravity(a, project="demo")["written"]
    assert transcript.checkpoint_antigravity(b, project="demo")["written"]


def test_the_checkpoint_renders_through_the_shared_renderer(vault_dir: Path,
                                                            tmp_path: Path) -> None:
    p = _as_agy_layout(STOP, tmp_path)
    r = transcript.checkpoint_antigravity(p, project="demo", source="antigravity:stop")
    body = Path(r["written"]).read_text(encoding="utf-8")
    assert "# Session checkpoint (antigravity:stop)" in body
    assert "- project: demo" in body
    assert "- user turns: 1" in body
    assert "- assistant turns: 11" in body
    assert "1. Reply in one short line" in body
    assert "Stop hook blocked" not in body     # gate reasons are not user turns
    assert "filler line of preload" not in body
    assert body.rstrip().endswith("PINEAPPLE")


def test_tool_summary_reports_mcp_tools_by_name(vault_dir: Path, tmp_path: Path) -> None:
    r = transcript.checkpoint_antigravity(_as_agy_layout(MCP, tmp_path), project="demo")
    body = Path(r["written"]).read_text(encoding="utf-8")
    assert "- tool calls: 4 (2xread_file, 1xbrain_stats, 1xbrain_recall)" in body


def test_an_error_terminated_session_is_checkpointed(vault_dir: Path, tmp_path: Path) -> None:
    r = transcript.checkpoint_antigravity(_as_agy_layout(DENIED, tmp_path), project="demo")
    assert r["written"]


def test_a_user_turn_with_no_response_is_not_worth_a_checkpoint(vault_dir: Path,
                                                                tmp_path: Path) -> None:
    p = tmp_path / "t.jsonl"
    _append_step(p, {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                     "status": "DONE", "content": "<USER_REQUEST>\nhi\n</USER_REQUEST>"})
    r = transcript.checkpoint_antigravity(p, project="demo")
    assert r["written"] is None and r["reason"] == "no completed exchange yet"


def test_steps_without_an_index_are_never_called_unchanged(vault_dir: Path,
                                                           tmp_path: Path) -> None:
    """No marker means no dedup: the first run's `state.get` is None too."""
    p = tmp_path / "t.jsonl"
    _append_step(p, {"type": "USER_INPUT", "content": "<USER_REQUEST>q</USER_REQUEST>"})
    _append_step(p, {"type": "PLANNER_RESPONSE", "content": "a"})
    assert transcript.checkpoint_antigravity(p, project="demo")["written"]


def test_the_project_is_required(vault_dir: Path) -> None:
    with pytest.raises(transcript.AntigravityTranscriptError, match="no working directory"):
        transcript.checkpoint_antigravity(MCP)
    assert not (vault_dir / "projects" / "unknown").exists()


def test_the_hook_passes_cwd_and_gets_project_basename(vault_dir: Path, tmp_path: Path) -> None:
    cwd = tmp_path / "proj."        # trailing dot: the key must come from project_basename
    cwd.mkdir()
    r = transcript.checkpoint_antigravity(_as_agy_layout(MCP, tmp_path), cwd=str(cwd))
    assert r["project"] == "proj"
    body = Path(r["written"]).read_text(encoding="utf-8")
    assert f"- cwd: {cwd}" in body


# ------------------------------------------------------------------------ CLI --

def _cli(argv: list[str]) -> int:
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    return exc.value.code


def test_cli_checkpoints_from_antigravity(vault_dir: Path, tmp_path: Path, capsys,
                                          monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(cli.AGENT_SURFACE_ENV, raising=False)
    p = _as_agy_layout(MCP, tmp_path)
    assert _cli(["checkpoint", "demo", "--from-antigravity", str(p), "--json"]) in (0, None)
    out = json.loads(capsys.readouterr().out)
    assert out["written"] and out["project"] == "demo" and out["source"] == "antigravity"

    assert _cli(["checkpoint", "demo", "--from-antigravity", str(p)]) in (0, None)
    assert "skipped: no new steps since last checkpoint" in capsys.readouterr().out

    assert _cli(["checkpoint", "demo", "--from-antigravity", str(p), "--force",
                 "--source", "antigravity:manual"]) in (0, None)
    assert "agy conversation " + CONVERSATION in capsys.readouterr().out
    assert len(_checkpoints(vault_dir, "demo")) == 2


def test_cli_requires_the_project_for_antigravity(vault_dir: Path, capsys) -> None:
    code = _cli(["checkpoint", "--from-antigravity", str(MCP)])
    assert isinstance(code, str) and "needs the project" in code
    assert not list((vault_dir / "projects").rglob("*.md"))


def test_cli_reports_a_missing_transcript_cleanly(vault_dir: Path, tmp_path: Path) -> None:
    code = _cli(["checkpoint", "demo", "--from-antigravity", str(tmp_path / "nope.jsonl")])
    assert isinstance(code, str) and code.startswith("error: no such transcript")


def test_cli_import_flags_are_mutually_exclusive(vault_dir: Path) -> None:
    code = _cli(["checkpoint", "demo", "--from-pi", str(MCP), "--from-antigravity", str(MCP)])
    assert code == "error: --from-pi and --from-antigravity are mutually exclusive"


def test_cli_refuses_from_antigravity_on_the_agent_surface(
        vault_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setenv(cli.AGENT_SURFACE_ENV, "1")
    assert _cli(["checkpoint", "demo", "--from-antigravity", str(MCP)]) == 2
    err = capsys.readouterr().err
    assert "--from-antigravity is not available on the agent surface" in err
    assert not list((vault_dir / "projects").rglob("*.md"))
