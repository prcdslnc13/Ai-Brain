"""Source pins for pi/extensions/brain.ts (F42-78).

The extension is TypeScript and pytest cannot run it, so these pin the properties
whose loss is a security or correctness regression, in the same style as the
regex pins in test_agent_surface.py. They match on tokens, not formatting.
"""

from __future__ import annotations

import re
from pathlib import Path

SRC = (Path(__file__).resolve().parents[2] / "pi" / "extensions" / "brain.ts").read_text(encoding="utf-8")


def _body(start_pat: str, length: int = 2500) -> str:
    m = re.search(start_pat, SRC)
    assert m, start_pat
    return SRC[m.start(): m.start() + length]


def test_no_two_token_option_forms_remain() -> None:
    """`"--project", name` lets a value starting with "-" be read as an option.
    Glued `--name=value` forms only, for every option that takes a value."""
    for opt in ("project", "from-pi", "source", "budget-kb", "type", "top-k"):
        assert not re.search(rf'"--{opt}"\s*,', SRC), f'bare two-token "--{opt}" argv entry'
    assert "--project=" in SRC and "--from-pi=" in SRC and "--source=" in SRC


def test_checkpoint_argv_puts_the_positional_project_after_double_dash() -> None:
    m = re.search(r'\[\s*"checkpoint"\s*,[^\]]*\]', SRC)
    assert m, "checkpoint argv not found"
    argv = m.group(0)
    assert argv.index("--from-pi=") < argv.index('"--"') < argv.index("projectOf(ctx)")


def test_checkpoint_spawns_use_the_operator_env_not_toolenv() -> None:
    """--from-pi is refused under BRAIN_AGENT_SURFACE=1, which toolEnv sets."""
    start = SRC.index("async function runCheckpoint")
    end = SRC.index("function startCheckpoint")
    code = re.sub(r"//[^\n]*", "", SRC[start:end])
    assert "toolEnv" not in code


def test_the_recall_command_passes_double_dash_and_list_does_not() -> None:
    handler = _body(r'pi\.registerCommand\("brain"', 3500)
    assert re.search(r'\[\s*"recall"\s*,\s*"--"\s*,', handler), "recall query must follow --"
    assert re.search(r'\[\s*"list"\s*,\s*\.\.\.rest\s*\]', handler), "list passes user flags through"
    assert "usage" in handler.lower(), "empty recall shows usage instead of spawning"


def test_only_an_abort_resets_the_preload_flag() -> None:
    hook = _body(r'pi\.on\("before_agent_start"', 2500)
    assert "preloaded = true" in hook
    reset = [m.start() for m in re.finditer(r"preloaded\s*=\s*false", hook)]
    assert reset, "an aborted first turn must be able to retry"
    for pos in reset:   # each reset sits under an abort test, never under !res.ok
        conds = re.findall(r"if\s*\(([^\n]*)\)\s*\{", hook[:pos])
        assert conds and "aborted" in conds[-1] and "res.ok" not in conds[-1], conds[-1:]


def test_an_abort_is_not_warned_about() -> None:
    assert "ABORT_ERR" in SRC
    run_fn = _body(r"async function run\(", 2500)
    assert run_fn.index("res.aborted") < run_fn.index("warnOnce")


def test_a_second_checkpoint_caller_queues_one_follow_up() -> None:
    """Joining the in-flight promise returned a snapshot older than the caller's
    request. The caller waits, then one coalesced follow-up runs."""
    fn = _body(r"function checkpoint\(ctx", 1500)
    assert "queuedCheckpoint" in fn
    assert not re.search(r"return\s+checkpointInFlight\s*;", fn)
