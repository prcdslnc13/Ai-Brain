"""brain-setup.py ensure_venv: look before you delete (F42-79).

`shutil.rmtree(VENV_DIR)` used to run before the interpreter lookup, so a
failed lookup left a machine with no venv; and pip was upgraded by running
pip.exe, which cannot replace itself on Windows.
"""

from __future__ import annotations

import ast
from pathlib import Path

SETUP = Path(__file__).resolve().parents[2] / "brain-setup.py"
TREE = ast.parse(SETUP.read_text(encoding="utf-8"))


def _func(name: str) -> ast.FunctionDef:
    return next(n for n in ast.walk(TREE) if isinstance(n, ast.FunctionDef) and n.name == name)


def _calls(fn: ast.FunctionDef) -> list[ast.Call]:
    return sorted((n for n in ast.walk(fn) if isinstance(n, ast.Call)),
                  key=lambda c: (c.lineno, c.col_offset))


def _name(call: ast.Call) -> str:
    f = call.func
    return f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")


def test_interpreter_lookup_and_lock_check_precede_the_rmtree() -> None:
    calls = _calls(_func("ensure_venv"))
    lines = {n: [c.lineno for c in calls if _name(c) == n] for n in
             ("find_python3", "locked_venv_scripts", "rmtree")}
    assert all(lines.values()), lines
    assert min(lines["find_python3"]) < min(lines["rmtree"])
    assert min(lines["locked_venv_scripts"]) < min(lines["rmtree"])


def test_the_refusal_message_is_shared_with_install() -> None:
    assert "refuse_if_locked" in {_name(c) for c in _calls(_func("install_brain_mcp"))}
    assert "refuse_if_locked" in {_name(c) for c in _calls(_func("ensure_venv"))}


def test_pip_self_upgrade_goes_through_the_interpreter() -> None:
    """No subprocess call in ensure_venv may start with the pip executable."""
    for c in _calls(_func("ensure_venv")):
        if _name(c) != "run" or not c.args or not isinstance(c.args[0], ast.List):
            continue
        first = ast.unparse(c.args[0].elts[0])
        assert "VENV_PIP" not in first, ast.unparse(c)
    src = ast.unparse(_func("ensure_venv"))
    assert "'-m', 'pip', 'install'" in src and "VENV_PY" in src
