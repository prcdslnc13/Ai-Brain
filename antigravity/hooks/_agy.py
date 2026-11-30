"""Shared plumbing for the Antigravity CLI (`agy`) hook scripts.

The hooks are thin adapters over the Claude Code hooks' helpers in the repo's
`hooks/` directory (`_common`, `_savesig`). They are launched as
`"<venv python>" "<repo>/antigravity/hooks/<name>.py"`, so `hooks/` is found
relative to this file -- that is importing sibling code, not locating the
vault, which still comes only from BRAIN_VAULT.

agy's hook contract (measured against agy 1.5.20, ANTIGRAVITY-CLI-PLAN.md):
stdin is one JSON object with camelCase keys; stdout must be exactly one JSON
object; hooks run synchronously and block the agent. So every script here goes
through `run()`, which reads stdin defensively, catches everything, prints one
object (`{}` on any failure) and exits 0. A broken Brain must never block or
derail an agy session.
"""

from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CLAUDE_HOOKS_DIR = REPO_ROOT / "hooks"
# Position 1, after this script's own directory: the scripts here share names
# with hooks/ (session_start, stop), and neither side imports a script by name.
if str(CLAUDE_HOOKS_DIR) not in sys.path:
    sys.path.insert(1, str(CLAUDE_HOOKS_DIR))

# The account column of the activity.md audit row for every agy turn. Fixed
# rather than read from BRAIN_ACCOUNT: that variable labels the Claude Code
# rows, and a shell that exports it would make agy turns indistinguishable.
ACCOUNT = "antigravity"

_emitted = False


def log(msg: str) -> None:
    try:
        sys.stderr.write(f"brain agy hook: {msg}\n")
        sys.stderr.flush()
    except Exception:
        pass


def _force_utf8() -> None:
    try:
        from _common import force_utf8_stdio
        force_utf8_stdio()
        return
    except Exception:
        pass
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def read_payload() -> dict:
    """The stdin payload as a dict; {} for empty, non-JSON or non-object input."""
    try:
        raw = sys.stdin.read()
    except Exception as e:
        log(f"cannot read stdin: {e}")
        return {}
    if not raw or not raw.strip():
        return {}
    try:
        obj = json.loads(raw)
    except ValueError as e:
        log(f"ignoring unparseable payload ({e})")
        return {}
    if not isinstance(obj, dict):
        log(f"ignoring a {type(obj).__name__} payload; expected an object")
        return {}
    return obj


def emit(obj: dict) -> None:
    """Print exactly one JSON object, once."""
    global _emitted
    if _emitted:
        return
    _emitted = True
    try:
        text = json.dumps(obj if isinstance(obj, dict) else {})
    except (TypeError, ValueError) as e:
        log(f"unserialisable output ({e}); emitting {{}}")
        text = "{}"
    sys.stdout.write(text)
    sys.stdout.flush()


def run(build) -> None:
    """Read the payload, call `build(payload) -> dict`, emit its result, exit 0."""
    result: dict = {}
    try:
        _force_utf8()
        payload = read_payload()
        out = build(payload)
        if isinstance(out, dict):
            result = out
    except BaseException as e:  # noqa: BLE001 -- the contract is "always one object, exit 0"
        if isinstance(e, KeyboardInterrupt):
            log("interrupted")
        else:
            log(f"{type(e).__name__}: {e}\n{traceback.format_exc()}")
        result = {}
    try:
        emit(result)
    except Exception as e:
        log(f"cannot write stdout: {e}")
    sys.exit(0)


# ---- payload accessors: wrong types read as absent ----------------------------

def str_field(payload: dict, key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) and value else None


def int_field(payload: dict, key: str) -> int | None:
    value = payload.get(key)
    # bool is an int subclass; `"executionNum": true` is not a count.
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def project_of(cwd: str | None) -> str | None:
    """The project key for the agent's working directory, or None. Never raises.

    The payload's `cwd` (the agent's working dir), never CLAUDE_PROJECT_DIR: an
    agy started from a Claude Code shell inherits that variable, and it names
    the Claude session's project, not this one.
    """
    if not cwd:
        return None
    try:
        from brain_mcp import vault
        return vault.project_basename(cwd)
    except Exception as e:
        log(f"project: {e}")
        return None


def inject(texts: list[str]) -> dict:
    """agy's context-injection output: one systemMessage step per text."""
    steps = [{"systemMessage": {"systemMessage": t}} for t in texts if t and t.strip()]
    return {"injectSteps": steps} if steps else {}
