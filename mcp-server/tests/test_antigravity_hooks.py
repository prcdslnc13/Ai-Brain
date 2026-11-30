"""The Antigravity CLI (`agy`) hook scripts in antigravity/hooks/.

Each script runs as a real subprocess with the payload shapes captured from agy
1.5.20 probe sessions (camelCase keys; see ANTIGRAVITY-CLI-PLAN.md), BRAIN_VAULT
pointing at a throwaway vault. The contract every script must keep, whatever it
is fed: exit 0 and print exactly one JSON object -- agy runs hooks
synchronously and a hook that crashes or prints junk derails the agent.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from conftest import memory

REPO_ROOT = Path(__file__).resolve().parents[2]
AGY_HOOKS = REPO_ROOT / "antigravity" / "hooks"
MCP_DIR = REPO_ROOT / "mcp-server"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "antigravity"

# Every hook script, found by globbing so a fourth one joins the invariant test.
HOOK_SCRIPTS = sorted(p.name for p in AGY_HOOKS.glob("*.py") if not p.name.startswith("_"))

BEGIN = "<<<BRAIN-MEMORY-BEGIN>>>"
END = "<<<BRAIN-MEMORY-END>>>"
PART_MAX_BYTES = 40_000
PROMISE = "Got it. I'll save this to the brain as feedback."
CONV_ID = "0f0e0d0c-0000-4000-8000-000000000001"


# ---- helpers -------------------------------------------------------------------

def _env(vault_root: Path | None, extra: dict | None = None) -> dict:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("BRAIN_") and k != "CLAUDE_PROJECT_DIR"}
    env.update({
        "BRAIN_EMBED": "0",
        "BRAIN_AUTO_REINDEX": "0",
        "BRAIN_STALE_CHECK": "0",
        "BRAIN_MACHINE": "test-host",
        # The source tree, not an installed copy (pyproject's `pythonpath` rule).
        # The scripts find hooks/ themselves, as they must when agy launches them.
        "PYTHONPATH": str(MCP_DIR),
    })
    if vault_root is not None:
        env["BRAIN_VAULT"] = str(vault_root)
    env.update(extra or {})
    return {k: v for k, v in env.items() if v is not None}


def run_hook(script: str, payload, vault_root: Path | None, *, extra_env: dict | None = None,
             cwd: Path | None = None) -> subprocess.CompletedProcess:
    if isinstance(payload, (bytes, str)):
        data = payload.encode("utf-8") if isinstance(payload, str) else payload
    else:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return subprocess.run(
        [sys.executable, str(AGY_HOOKS / script)],
        input=data, capture_output=True, env=_env(vault_root, extra_env),
        cwd=str(cwd or AGY_HOOKS), timeout=120,
    )


def one_object(r: subprocess.CompletedProcess) -> dict:
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    text = r.stdout.decode("utf-8")
    obj = json.loads(text)  # raises on two objects or trailing junk
    assert isinstance(obj, dict), text
    return obj


def messages(obj: dict) -> list[str]:
    return [s["systemMessage"]["systemMessage"] for s in obj.get("injectSteps", [])]


def _ts(offset: float = 0.0) -> str:
    t = datetime.fromtimestamp(time.time() + offset, tz=timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class Transcript:
    """An agy transcript_full.jsonl at agy's real path layout, built step by step."""

    def __init__(self, root: Path, conv: str = CONV_ID):
        d = root / "brain" / conv / ".system_generated" / "logs"
        d.mkdir(parents=True, exist_ok=True)
        self.path = d / "transcript_full.jsonl"
        self.steps: list[dict] = []

    def _add(self, **step) -> "Transcript":
        step = {"step_index": len(self.steps), **step}
        self.steps.append(step)
        self.path.write_text("".join(json.dumps(s) + "\n" for s in self.steps), encoding="utf-8")
        return self

    def user(self, text: str, offset: float = -60.0) -> "Transcript":
        return self._add(source="USER_EXPLICIT", type="USER_INPUT", status="DONE",
                         created_at=_ts(offset),
                         content=f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n"
                                 f"The current local time is: now.\n</ADDITIONAL_METADATA>")

    def system(self, text: str = "injected") -> "Transcript":
        return self._add(source="SYSTEM_SDK", type="SYSTEM_MESSAGE", status="DONE",
                         created_at=_ts(-59), content=text)

    def model(self, text: str = "", calls: list | None = None) -> "Transcript":
        step = dict(source="MODEL", type="PLANNER_RESPONSE", status="DONE",
                    created_at=_ts(-58), content=text)
        if calls:
            step["tool_calls"] = calls
        return self._add(**step)

    def result(self, status: str = "DONE") -> "Transcript":
        return self._add(source="MODEL", type="GENERIC", status=status,
                         created_at=_ts(-57), content="Created At: x\nCompleted At: y")

    def turn(self, user: str = "do the thing", reply: str = "done") -> "Transcript":
        return self.user(user).model(reply)


def mcp_call(tool: str, **args) -> dict:
    return {"name": "call_mcp_tool",
            "args": {"Arguments": args, "ServerName": "ai-brain_brain", "ToolName": tool}}


def stop_payload(t: Transcript | Path | str | None, cwd: Path | str | None, **over) -> dict:
    path = t.path if isinstance(t, Transcript) else t
    p = {
        "artifactDirectoryPath": "/nowhere", "conversationId": CONV_ID,
        "cwd": str(cwd) if cwd is not None else None, "error": "", "executionNum": 0,
        "fullyIdle": True, "hookEventName": "Stop", "lastUserInput": "do the thing",
        "modelName": "gemini-4-neon-high", "terminationReason": "NO_TOOL_CALL",
        "transcriptPath": str(path) if path is not None else None,
        "workspacePaths": [str(cwd)] if cwd is not None else [], "continuationActive": False,
    }
    p.update(over)
    return p


def activity_rows(brain: Path) -> list[str]:
    f = brain / "activity.md"
    return f.read_text(encoding="utf-8").splitlines() if f.exists() else []


def sessions(brain: Path, project: str) -> list[Path]:
    d = brain / "projects" / project / "sessions"
    return sorted(d.glob("*.md")) if d.is_dir() else []


def record_save_event(brain: Path, ts: float | None = None, session=None) -> None:
    f = brain / ".state" / "save-events.jsonl"
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": ts if ts is not None else time.time(), "kind": "save",
                             "surface": "mcp", "session": session, "machine": "test-host",
                             "path": None}) + "\n")


# ---- SessionStart --------------------------------------------------------------

NON_ASCII = "Правило всегда проверяй 🙂 — 規則を守る。 "


def _fat_non_ascii_vault(brain: Path, n: int = 70) -> None:
    for i in range(n):
        memory(brain / "feedback" / f"rule-{i:03d}.md", f"rule {i}", "feedback",
               f"Rule {i}. " + NON_ASCII * 40, description=f"Rule {i} in Russian and Japanese.")
    for i in range(20):
        memory(brain / "user" / f"fact-{i:03d}.md", f"fact {i}", "user",
               f"Fact {i} " + NON_ASCII * 10, description=f"Fact {i} about the user.")
    memory(brain / "user" / "profile.md", "profile", "user", "Profile. " + NON_ASCII * 20,
           description="The user profile.")


def _session_start(vault_dir: Path, project_dir: Path, extra_env=None) -> list[str]:
    payload = {"conversationId": CONV_ID, "cwd": str(project_dir), "hookEventName": "SessionStart",
               "lastUserInput": "hi", "modelName": "m", "transcriptPath": "/nowhere",
               "workspacePaths": [str(project_dir)]}
    return messages(one_object(run_hook("session_start.py", payload, vault_dir.parent,
                                        extra_env=extra_env)))


def test_session_start_parts_fit_the_byte_cap_on_a_non_ascii_vault(vault_dir: Path, tmp_path: Path):
    _fat_non_ascii_vault(vault_dir)
    msgs = _session_start(vault_dir, tmp_path / "Widget")
    assert len(msgs) >= 2
    sizes = [len(m.encode("utf-8")) for m in msgs]
    assert max(sizes) <= PART_MAX_BYTES, sizes
    # The fixture must be one a character cap alone would get wrong, or this
    # test proves nothing about the byte cap.
    from brain_mcp import vault
    from brain_mcp.brain_prep import render_parts
    bundle = vault.session_start_bundle("Widget")
    naive = render_parts(bundle, parts=8, cap_chars=PART_MAX_BYTES, banner="")
    assert max(len(d.encode("utf-8")) for d in naive) > PART_MAX_BYTES


def test_session_start_every_part_is_fenced_and_nothing_is_dropped(vault_dir: Path, tmp_path: Path):
    _fat_non_ascii_vault(vault_dir, n=120)  # over the 72 KB budget: a catalogue too
    msgs = _session_start(vault_dir, tmp_path / "Widget")
    heads, catalogue = set(), set()
    for m in msgs:
        lines = m.splitlines()
        # The notice quotes the END marker inline; the fence lines are whole lines.
        assert lines.count(BEGIN) == 1 and lines.count(END) == 1, m[:300]
        b, e = lines.index(BEGIN), lines.index(END)
        assert b < e and not "".join(lines[e + 1:]).strip()
        inside = "\n".join(lines[b:e])
        heads |= set(re.findall(r"^### (.+)$", inside, re.M))
        if "## Saved but not loaded" in inside:
            tail = inside.split("## Saved but not loaded", 1)[1]
            catalogue |= set(re.findall(r"^- (.+)$", tail, re.M))

    from brain_mcp import vault
    from brain_mcp.brain_prep import render
    single = render(vault.session_start_bundle("Widget"))
    want_heads = set(re.findall(r"^### (.+)$", single, re.M))
    want_cat = set(re.findall(r"^- (.+)$", single.split("## Saved but not loaded", 1)[1], re.M))
    assert want_cat, "fixture should overflow the budget"
    assert heads == want_heads
    assert catalogue == want_cat


def test_session_start_banner_goes_first_and_the_stub_is_written(vault_dir: Path, tmp_path: Path):
    (vault_dir / "feedback" / "bad.md").write_text("---\nname: [broken\n---\nbody\n", encoding="utf-8")
    memory(vault_dir / "feedback" / "ok.md", "ok", "feedback", "A fine rule.")
    msgs = _session_start(vault_dir, tmp_path / "NewProj")
    assert msgs[0].startswith("## Brain Health")
    assert "MALFORMED_FRONTMATTER" in msgs[0]
    assert msgs[0].index("## Brain Health") < msgs[0].index(BEGIN)
    assert (vault_dir / "projects" / "NewProj" / "overview.md").is_file()


def test_session_start_honours_the_budget_knob_and_preload_opt_outs(vault_dir: Path, tmp_path: Path):
    memory(vault_dir / "feedback" / "why.md", "why", "feedback",
           "Do the thing.\n\n**Why:** UNIQUEREASON happened.\n\n**How to apply:** always.")
    default = "\n".join(_session_start(vault_dir, tmp_path / "W"))
    assert "UNIQUEREASON" not in default
    restored = "\n".join(_session_start(vault_dir, tmp_path / "W",
                                        {"BRAIN_PRELOAD_DEFER_WHY": "0"}))
    assert "UNIQUEREASON" in restored
    small = _session_start(vault_dir, tmp_path / "W", {"BRAIN_BUNDLE_BUDGET_KB": "5"})
    assert re.search(r"budget: [\d.]+/5(\.0)? KB", small[0])


def test_session_start_reports_an_import_failure_as_a_banner(vault_dir: Path, tmp_path: Path):
    broken = tmp_path / "broken"
    (broken / "brain_mcp").mkdir(parents=True)
    (broken / "brain_mcp" / "__init__.py").write_text("raise ImportError('simulated')\n")
    r = run_hook("session_start.py", {"cwd": str(tmp_path / "W")}, vault_dir.parent,
                 extra_env={"PYTHONPATH": str(broken)})
    msgs = messages(one_object(r))
    assert len(msgs) == 1 and "BRAIN_MCP_IMPORT_FAILED" in msgs[0]


def test_session_start_with_no_vault_is_a_banner_only(tmp_path: Path):
    r = run_hook("session_start.py", {"cwd": str(tmp_path / "W")}, tmp_path / "missing")
    msgs = messages(one_object(r))
    assert all(BEGIN not in m for m in msgs)
    assert any("BRAIN_VAULT_MISSING" in m or "BRAIN_DIR_MISSING" in m for m in msgs)


# ---- PreInvocation -------------------------------------------------------------

def _pre(vault_dir: Path, text: str, num=0, extra_env=None) -> dict:
    payload = {"conversationId": CONV_ID, "cwd": "/x/Widget", "hookEventName": "PreInvocation",
               "initialNumSteps": 1, "invocationNum": num, "lastUserInput": text,
               "modelName": "m", "transcriptPath": "/nowhere", "workspacePaths": ["/x/Widget"]}
    return one_object(run_hook("pre_invocation.py", payload, vault_dir.parent, extra_env=extra_env))


def test_pre_invocation_nudges_on_the_first_call_of_a_save_signal_turn(vault_dir: Path):
    msgs = messages(_pre(vault_dir, "From now on, use tabs in this repo."))
    assert len(msgs) == 1
    assert "brain_save" in msgs[0] and "`brain save`" not in msgs[0]


def test_pre_invocation_is_silent_after_the_first_call(vault_dir: Path):
    assert _pre(vault_dir, "From now on, use tabs.", num=1) == {}


def test_pre_invocation_honours_brain_nudge_off(vault_dir: Path):
    assert _pre(vault_dir, "From now on, use tabs.", extra_env={"BRAIN_NUDGE": "0"}) == {}


def test_pre_invocation_is_silent_on_an_ordinary_prompt(vault_dir: Path):
    assert _pre(vault_dir, "List the files in src/.") == {}


# ---- Stop: the gate ------------------------------------------------------------

def _stop(vault_dir: Path, t, cwd, extra_env=None, **over) -> dict:
    return one_object(run_hook("stop.py", stop_payload(t, cwd, **over), vault_dir.parent,
                               extra_env=extra_env))


def _assert_row(brain: Path, *, sav: str | None = None, pro: str | None = None,
                re_: str | None = None) -> str:
    row = activity_rows(brain)[-1]
    assert " antigravity " in row
    assert "<USER_REQUEST>" not in row and "ADDITIONAL_METADATA" not in row
    for col, want in (("sav", sav), ("pro", pro), ("re", re_)):
        if want is not None:
            assert f"{col}={want}" in row, row
    return row


def test_stop_gates_a_promise_with_no_save(vault_dir: Path, tmp_path: Path):
    t = Transcript(tmp_path).user("remember: I prefer tabs").model(PROMISE)
    out = _stop(vault_dir, t, tmp_path / "Widget")
    assert out["decision"] == "continue"
    from _savesig import AGY_GATE_REASON
    assert out["reason"] == AGY_GATE_REASON
    row = _assert_row(vault_dir, sav="N", pro="Y", re_="N")
    assert "remember: I prefer tabs" in row and "sig=Y" in row


def test_stop_passes_a_promise_with_a_save_event_this_turn(vault_dir: Path, tmp_path: Path):
    t = Transcript(tmp_path).user("remember tabs").model(PROMISE)
    record_save_event(vault_dir)  # the MCP server records events with no session
    assert _stop(vault_dir, t, tmp_path / "Widget") == {}
    _assert_row(vault_dir, sav="Y", pro="Y")


def test_stop_ignores_a_save_event_from_before_the_turn(vault_dir: Path, tmp_path: Path):
    record_save_event(vault_dir, ts=time.time() - 3600)
    t = Transcript(tmp_path).user("remember tabs").model(PROMISE)
    assert _stop(vault_dir, t, tmp_path / "Widget")["decision"] == "continue"


def test_stop_passes_a_promise_with_a_successful_brain_save_call(vault_dir: Path, tmp_path: Path):
    t = (Transcript(tmp_path).user("remember tabs")
         .model("", [mcp_call("brain_save", type="feedback", title="tabs", content="x")])
         .result("DONE").model(PROMISE))
    assert _stop(vault_dir, t, tmp_path / "Widget") == {}
    _assert_row(vault_dir, sav="Y", pro="Y")


def test_stop_gates_a_promise_whose_brain_save_call_was_denied(vault_dir: Path, tmp_path: Path):
    t = (Transcript(tmp_path).user("remember tabs")
         .model("", [{"name": "read_file", "args": {"Path": "/a"}},
                     mcp_call("brain_save", type="feedback", title="tabs", content="x")])
         .result("DONE").result("ERROR").model(PROMISE))
    assert _stop(vault_dir, t, tmp_path / "Widget")["decision"] == "continue"
    _assert_row(vault_dir, sav="N", pro="Y")


def test_the_recorded_denied_fixture_counts_no_save(vault_dir: Path, tmp_path: Path):
    # The real denied call (brain_stats in the probe, renamed to brain_save) is
    # followed by a GENERIC step with status ERROR.
    lines = (FIXTURES / "denied-mcp-call.jsonl").read_text(encoding="utf-8").splitlines()
    steps = [json.loads(x) for x in lines]
    for s in steps:
        for c in s.get("tool_calls") or []:
            if c.get("args", {}).get("ToolName") == "brain_stats":
                c["args"]["ToolName"] = "brain_save"
    steps.append({"step_index": len(steps), "source": "MODEL", "type": "PLANNER_RESPONSE",
                  "status": "DONE", "created_at": steps[-1]["created_at"], "content": PROMISE})
    t = Transcript(tmp_path)
    t.path.write_text("".join(json.dumps(s) + "\n" for s in steps), encoding="utf-8")
    assert _stop(vault_dir, t, tmp_path / "Widget")["decision"] == "continue"


def test_stop_never_continues_twice_even_when_continuation_active_lies(vault_dir: Path, tmp_path: Path):
    t = Transcript(tmp_path).user("remember tabs").model(PROMISE)
    assert _stop(vault_dir, t, tmp_path / "W", executionNum=1, continuationActive=False) == {}
    _assert_row(vault_dir, re_="Y", pro="Y")


def test_stop_respects_continuation_active(vault_dir: Path, tmp_path: Path):
    t = Transcript(tmp_path).user("remember tabs").model(PROMISE)
    assert _stop(vault_dir, t, tmp_path / "W", continuationActive=True) == {}


@pytest.mark.parametrize("reason", ["USER_CANCELED", "ERROR", "MAX_INVOCATIONS", None])
def test_stop_only_gates_a_normal_end(vault_dir: Path, tmp_path: Path, reason):
    t = Transcript(tmp_path).user("remember tabs").model(PROMISE)
    assert _stop(vault_dir, t, tmp_path / "W", terminationReason=reason) == {}
    _assert_row(vault_dir, pro="Y")


def test_stop_honours_the_gate_knob(vault_dir: Path, tmp_path: Path):
    t = Transcript(tmp_path).user("remember tabs").model(PROMISE)
    assert _stop(vault_dir, t, tmp_path / "W", extra_env={"BRAIN_STOP_GATE": "0"}) == {}
    _assert_row(vault_dir, sav="N", pro="Y")


@pytest.mark.parametrize("bad", [None, "x", True, -1, 0.0])
def test_stop_does_not_block_without_an_integer_execution_num(vault_dir: Path, tmp_path: Path, bad):
    t = Transcript(tmp_path).user("remember tabs").model(PROMISE)
    assert _stop(vault_dir, t, tmp_path / "W", executionNum=bad) == {}


def test_stop_reads_only_the_last_turn(vault_dir: Path, tmp_path: Path):
    t = Transcript(tmp_path).user("first").model(PROMISE).user("second").model("All done.")
    assert _stop(vault_dir, t, tmp_path / "W") == {}
    row = _assert_row(vault_dir, pro="N")
    assert row.endswith("— second")


# ---- Stop: cadence checkpoints --------------------------------------------------

def test_checkpoint_on_the_nth_turn_not_before_and_not_when_unchanged(vault_dir: Path, tmp_path: Path):
    cwd = tmp_path / "Widget"
    t = Transcript(tmp_path).turn("one").turn("two")
    assert _stop(vault_dir, t, cwd) == {}
    assert sessions(vault_dir, "Widget") == []
    t.turn("three")
    _stop(vault_dir, t, cwd)
    written = sessions(vault_dir, "Widget")
    assert len(written) == 1
    body = written[0].read_text(encoding="utf-8")
    assert "antigravity:stop" in body and "three" in body
    _stop(vault_dir, t, cwd)            # same transcript again
    t.turn("four").turn("five")
    _stop(vault_dir, t, cwd)            # 2 turns since the checkpoint
    assert len(sessions(vault_dir, "Widget")) == 1
    t.turn("six")
    _stop(vault_dir, t, cwd)
    assert len(sessions(vault_dir, "Widget")) == 2  # a new file, as pi's cadence does


def test_checkpoint_cadence_knob(vault_dir: Path, tmp_path: Path):
    cwd = tmp_path / "Widget"
    t = Transcript(tmp_path).turn("one").turn("two").turn("three")
    _stop(vault_dir, t, cwd, extra_env={"BRAIN_AGY_CHECKPOINT_EVERY": "0"})
    assert sessions(vault_dir, "Widget") == []
    t2 = Transcript(tmp_path / "b", conv="other-conv").turn("one")
    _stop(vault_dir, t2, cwd, extra_env={"BRAIN_AGY_CHECKPOINT_EVERY": "1"})
    assert len(sessions(vault_dir, "Widget")) == 1


def test_no_checkpoint_on_a_gated_stop_or_an_abnormal_end(vault_dir: Path, tmp_path: Path):
    cwd = tmp_path / "Widget"
    t = Transcript(tmp_path).turn("one").turn("two").user("remember tabs").model(PROMISE)
    assert _stop(vault_dir, t, cwd)["decision"] == "continue"
    assert sessions(vault_dir, "Widget") == []
    assert _stop(vault_dir, t, cwd, terminationReason="USER_CANCELED") == {}
    assert sessions(vault_dir, "Widget") == []
    # The re-entry after the gate ends the turn normally: now it checkpoints.
    t.model("Actually, I'll hold off on that.")
    assert _stop(vault_dir, t, cwd, executionNum=1) == {}
    assert len(sessions(vault_dir, "Widget")) == 1


# ---- invariants ----------------------------------------------------------------

def _malformed_transcript(root: Path) -> Path:
    d = root / "brain" / "junk" / ".system_generated" / "logs"
    d.mkdir(parents=True)
    p = d / "transcript_full.jsonl"
    p.write_bytes(b'{"step_index": 0, "type": "USER_INPUT", "content": \n'
                  b'not json at all\n[1,2]\n"str"\n\xff\xfe\x00garbage\n'
                  b'{"type": 5, "tool_calls": "x"}\n{"type": "PLANNER_RESPONSE", "tool_calls": [1, null]}\n'
                  b'{"type": "USER_INPUT", "content": 7, "created_at": 9}\n'
                  b'{"type": "PLANNER_RESPONSE", "content": {"a": 1}}\n')
    return p


def _hostile_cases(tmp_path: Path, vault_root: Path):
    good = {"cwd": str(tmp_path / "W"), "executionNum": 0, "invocationNum": 0,
            "terminationReason": "NO_TOOL_CALL", "lastUserInput": "hello"}
    return {
        "empty": (b"", vault_root),
        "not-json": (b"not json", vault_root),
        "list": (b"[]", vault_root),
        "number": (b"5", vault_root),
        "null": (b"null", vault_root),
        "wrong-types": ({"cwd": 5, "transcriptPath": ["x"], "executionNum": "0",
                         "continuationActive": "yes", "invocationNum": True,
                         "lastUserInput": {"a": 1}, "terminationReason": 7,
                         "conversationId": None, "workspacePaths": "x"}, vault_root),
        "missing-transcript": ({**good, "transcriptPath": str(tmp_path / "nope.jsonl")}, vault_root),
        "transcript-is-a-dir": ({**good, "transcriptPath": str(tmp_path)}, vault_root),
        "malformed-transcript": ({**good, "transcriptPath": str(_malformed_transcript(tmp_path))},
                                 vault_root),
        "vault-unset": (good, None),
        "vault-missing": (good, tmp_path / "no-such-vault"),
    }


@pytest.mark.parametrize("script", HOOK_SCRIPTS)
@pytest.mark.parametrize("case", ["empty", "not-json", "list", "number", "null", "wrong-types",
                                  "missing-transcript", "transcript-is-a-dir",
                                  "malformed-transcript", "vault-unset", "vault-missing"])
def test_every_hook_emits_one_object_and_exits_0_on_hostile_input(
        vault_dir: Path, tmp_path: Path, script: str, case: str):
    payload, vault_root = _hostile_cases(tmp_path, vault_dir.parent)[case]
    r = run_hook(script, payload, vault_root)
    obj = one_object(r)
    assert obj.get("decision") != "continue"
    for step in obj.get("injectSteps", []):
        assert isinstance(step["systemMessage"]["systemMessage"], str)


def test_the_invariant_covers_every_hook_script():
    assert {"session_start.py", "pre_invocation.py", "stop.py"} <= set(HOOK_SCRIPTS)


@pytest.mark.parametrize("script", HOOK_SCRIPTS)
def test_hooks_read_a_non_ascii_payload_under_a_cp1252_console(vault_dir: Path, tmp_path: Path,
                                                               script: str):
    cwd = tmp_path / "Проект"
    t = Transcript(tmp_path).turn("привет", "готово")
    r = run_hook(script, stop_payload(t, cwd, invocationNum=0), vault_dir.parent,
                 extra_env={"PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"})
    one_object(r)
    if script == "stop.py":
        assert " Проект [" in activity_rows(vault_dir)[-1]
    if script == "session_start.py":
        assert (vault_dir / "projects" / "Проект" / "overview.md").is_file()
