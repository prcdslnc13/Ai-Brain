"""MCP tool arguments are read the way the client meant them (F42-79).

The schemas say boolean and integer, but MCP clients — local models above all —
send strings. `bool("false")` is True, so `full_body: "false"` turned full bodies
on and `include_sessions: "false"` let checkpoints in; `int(args.get("top_k", 3))`
raised on an explicit null. Every bool argument now goes through `server._as_bool`
and `top_k` through `server._top_k_arg`; the invariant test below fails the build
if a raw `bool(args...)` comes back.
"""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path

import pytest

from brain_mcp import server
from conftest import memory

SERVER_SRC = Path(server.__file__).resolve()
TAIL = "ZQXTAILMARKER"


def _call(name: str, **args) -> str:
    return asyncio.run(server.call_tool(name, args))[0].text


# ---------- invariant ----------

def _reads_args(node: ast.AST) -> bool:
    """True for `args.get(...)`, `args[...]`, `arguments.get(...)` and the like."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id in ("args", "arguments"):
            return True
    return False


def test_no_bool_call_reads_a_tool_argument() -> None:
    tree = ast.parse(SERVER_SRC.read_text(encoding="utf-8"))
    offenders = [
        f"line {node.lineno}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "bool"
        and any(_reads_args(a) for a in node.args)
    ]
    assert not offenders, (
        "bool() on a tool argument makes the string 'false' True; use _as_bool(): "
        + ", ".join(offenders)
    )


def test_every_boolean_schema_property_is_read_through_as_bool() -> None:
    """Each boolean declared in a tool schema appears as `_as_bool(args.get("<name>"))`."""
    tools = asyncio.run(server.list_tools())
    names = {
        prop
        for t in tools
        for prop, spec in (t.inputSchema.get("properties") or {}).items()
        if spec.get("type") == "boolean"
    }
    assert names, "no boolean properties found; the schema walk is broken"
    src = SERVER_SRC.read_text(encoding="utf-8")
    for prop in names:
        assert f'_as_bool(args.get("{prop}"))' in src, f"{prop} is not read through _as_bool"


# ---------- _as_bool ----------

@pytest.mark.parametrize("val", [False, 0, 0.0, "false", "False", " FALSE ", "0", "no", "off", ""])
def test_falsey_values_are_false(val) -> None:
    assert server._as_bool(val, default=True) is False


@pytest.mark.parametrize("val", [True, 1, "true", "TRUE", "1", "yes", "on"])
def test_truthy_values_are_true(val) -> None:
    assert server._as_bool(val) is True


@pytest.mark.parametrize("val", [None, "maybe", [], {}])
def test_unknown_values_fall_back_to_the_default(val) -> None:
    assert server._as_bool(val) is False
    assert server._as_bool(val, default=True) is True


# ---------- through the real tool-call path ----------

@pytest.fixture
def long_memory(populated_vault: Path) -> Path:
    body = "Gizmo calibration notes. " + ("filler text. " * 150) + TAIL
    memory(populated_vault / "user" / "gizmo.md", "gizmo", "user", body,
           description="Gizmo calibration notes.")
    return populated_vault


def test_full_body_string_false_is_false(long_memory: Path) -> None:
    assert TAIL not in _call("brain_recall", query="Gizmo calibration", full_body="false")
    assert TAIL not in _call("brain_recall", query="Gizmo calibration", full_body="0")
    assert TAIL in _call("brain_recall", query="Gizmo calibration", full_body="true")
    assert TAIL in _call("brain_recall", query="Gizmo calibration", full_body=True)


def test_include_sessions_string_false_is_false(populated_vault: Path) -> None:
    session = "2026-01-01-1200-test-host"
    assert session not in _call("brain_list", include_sessions="false")
    assert session in _call("brain_list", include_sessions="true")
    assert session not in _call("brain_recall", query="Did some Widget work",
                                include_sessions="no")
    assert session in _call("brain_recall", query="Did some Widget work",
                            include_sessions="yes")


def test_slim_string_false_is_false(populated_vault: Path) -> None:
    def labels(**a) -> list[str]:
        out = json.loads(_call("brain_session_start", project="Widget", **a))
        return [s["label"] for s in out["sections"]]

    assert labels(slim="false") == labels()
    assert labels(slim="true") == labels(slim=True)
    assert labels(slim="true") != labels(), "slim made no difference; this test proves nothing"


# ---------- top_k ----------

@pytest.fixture
def many(populated_vault: Path) -> Path:
    for i in range(6):
        memory(populated_vault / "user" / f"sprocket-{i}.md", f"sprocket {i}", "user",
               f"Sprocket fact number {i}.")
    return populated_vault


def test_top_k_null_uses_the_default(many: Path) -> None:
    out = _call("brain_recall", query="Sprocket fact", top_k=None)
    assert "error" not in out[:40]
    assert out == _call("brain_recall", query="Sprocket fact")


def test_top_k_numeric_string_still_works(many: Path) -> None:
    assert _call("brain_recall", query="Sprocket fact", top_k="5") == \
        _call("brain_recall", query="Sprocket fact", top_k=5)
    assert _call("brain_recall", query="Sprocket fact", top_k="5") != \
        _call("brain_recall", query="Sprocket fact", top_k=1)


@pytest.mark.parametrize("bad", ["lots", "2.5", 2.5, [3], {"n": 3}, True])
def test_top_k_garbage_is_a_clean_error(populated_vault: Path, bad) -> None:
    out = json.loads(_call("brain_recall", query="Widget", top_k=bad))
    assert out == {"error": "top_k must be an integer"}
