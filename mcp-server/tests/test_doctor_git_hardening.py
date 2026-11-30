"""doctor runs git; a repository's own config can make git run commands (S1, 2026-11-30).

`_check_stale_uncommitted` runs `git log` and `git status` in a project directory.
Repo-local config executes code on both: `core.fsmonitor` on status, and
`log.showSignature` + `gpg.program` on log. Clean/smudge filters in `.gitattributes`
also run on status, and *no* `-c` override disables those, so the protection for the
unattended agent surface is the `--cwd` gate in cli.RESTRICTED_OPTIONS
(test_agent_surface.py). What is tested here is the defence in depth: every git call
goes through `doctor._run_git`, which switches off the doors that can be switched off.
"""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from brain_mcp import doctor

REPO_ROOT = Path(__file__).resolve().parents[2]

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="sh hook scripts")


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=20)


def _script(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture
def hostile_repo(tmp_path: Path) -> dict:
    """A repo whose own config runs a marker-touching command on `status` and `log`."""
    repo = tmp_path / "repo"
    repo.mkdir()
    fsm_marker = tmp_path / "fsmonitor-ran"
    gpg_marker = tmp_path / "gpg-ran"
    fsm = _script(tmp_path / "fsm.sh", f"touch '{fsm_marker}'\n")
    # Signs (so the commit carries a signature for `log` to verify) and, when asked
    # to verify, touches the marker.
    gpg = _script(tmp_path / "gpg.sh", (
        "cat >/dev/null\n"
        "for a in \"$@\"; do [ \"$a\" = --verify ] && touch '" + str(gpg_marker) + "'; done\n"
        "echo '-----BEGIN PGP SIGNATURE-----'; echo x; echo '-----END PGP SIGNATURE-----'\n"
        "echo '[GNUPG:] SIG_CREATED D 1 8 00 0 X' >&2\n"
    ))
    assert _git(repo, "init", "-q").returncode == 0
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    signed = _git(repo, "-c", f"gpg.program={gpg}", "commit", "-q", "-S", "-m", "init")
    _git(repo, "config", "core.fsmonitor", str(fsm))
    _git(repo, "config", "log.showSignature", "true")
    _git(repo, "config", "gpg.program", str(gpg))
    (repo / "a.txt").write_text("changed\n", encoding="utf-8")  # something to report
    return {"repo": repo, "fsm": fsm_marker, "gpg": gpg_marker,
            "signed": signed.returncode == 0}


@needs_git
@posix_only
def test_the_fixture_is_live_against_plain_git(hostile_repo: dict) -> None:
    """Without this, a git that ignored the config would make the next test vacuous."""
    _git(hostile_repo["repo"], "status", "--porcelain")
    if not hostile_repo["fsm"].exists():
        pytest.skip("this git does not run core.fsmonitor hooks")
    if hostile_repo["signed"]:
        _git(hostile_repo["repo"], "log", "-1", "--format=%ct")
        assert hostile_repo["gpg"].exists()


@needs_git
@posix_only
def test_doctor_does_not_run_repo_configured_commands(
    hostile_repo: dict, vault_dir: Path
) -> None:
    sessions = vault_dir / "projects" / "Proj" / "sessions"
    sessions.mkdir(parents=True)
    cp = sessions / "2020-01-01-0000-test-host.md"
    cp.write_text("old checkpoint\n", encoding="utf-8")
    os.utime(cp, (1_000_000, 1_000_000))  # older than the repo's commit and edit

    findings = doctor._check_stale_uncommitted(vault_dir, "Proj", hostile_repo["repo"])

    # The check still did its job ...
    assert [f.code for f in findings] == ["STALE_UNCOMMITTED"]
    # ... without running anything the repo asked for.
    assert not hostile_repo["fsm"].exists(), "core.fsmonitor ran under doctor"
    assert not hostile_repo["gpg"].exists(), "gpg.program ran under doctor's git log"


def test_the_hardening_names_every_door_it_can_close() -> None:
    flags = " ".join(doctor._GIT_HARDENING)
    for needed in ("core.fsmonitor=false", "core.hooksPath=", "log.showSignature=false",
                   "--no-optional-locks"):
        assert needed in flags


# ------------------------------------------------------------------- invariant --

def _python_sources() -> list[Path]:
    roots = [REPO_ROOT / "mcp-server" / "brain_mcp", REPO_ROOT / "hooks"]
    return sorted(p for r in roots for p in r.rglob("*.py"))


def _git_argv_sites(tree: ast.AST) -> list[tuple[int, str]]:
    """(line, enclosing function) of every list/tuple literal that starts with "git",
    and of every string literal that starts with "git " (a shell command line)."""
    sites: list[tuple[int, str]] = []

    def visit(node: ast.AST, func: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node.name
        if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
            first = node.elts[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str) \
                    and os.path.basename(first.value).lower() in ("git", "git.exe"):
                sites.append((node.lineno, func))
        if isinstance(node, ast.Call):
            for arg in node.args[:1]:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) \
                        and arg.value.startswith("git "):
                    sites.append((node.lineno, func))
        for child in ast.iter_child_nodes(node):
            visit(child, func)

    visit(tree, "<module>")
    return sites


def test_every_git_invocation_goes_through_the_hardened_helper() -> None:
    """One helper, so the hardening cannot land at one call site and miss the next."""
    offenders = []
    for path in _python_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for line, func in _git_argv_sites(tree):
            if path.name == "doctor.py" and func == "_run_git":
                continue
            offenders.append(f"{path.relative_to(REPO_ROOT)}:{line} (in {func})")
    assert not offenders, (
        "git is invoked outside doctor._run_git; route it through the helper: "
        + ", ".join(offenders)
    )


def test_the_helper_actually_applies_the_hardening() -> None:
    src = (REPO_ROOT / "mcp-server" / "brain_mcp" / "doctor.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "_run_git")
    dump = ast.dump(fn)
    assert "_GIT_HARDENING" in dump and "DEVNULL" in dump


def _enclosing_functions(tree: ast.AST):
    """Yield (node, enclosing function name) for every node in the tree."""
    def visit(node: ast.AST, func: str):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node.name
        yield node, func
        for child in ast.iter_child_nodes(node):
            yield from visit(child, func)
    yield from visit(tree, "<module>")


def test_the_only_subprocess_call_in_doctor_is_inside_run_git() -> None:
    """Catches `[shutil.which("git"), ...]` and any other argv `_git_argv_sites` cannot
    see: if doctor has exactly one subprocess call, and it is `_run_git`'s, no other
    process can be started from there."""
    tree = ast.parse((REPO_ROOT / "mcp-server" / "brain_mcp" / "doctor.py").read_text(encoding="utf-8"))
    calls = []
    for node, func in _enclosing_functions(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess":
            calls.append((node.lineno, node.func.attr, func))
    assert calls, "doctor no longer runs git? update this test"
    assert all(func == "_run_git" for _, _, func in calls), calls
    assert len(calls) == 1, calls


def test_nothing_resolves_git_through_which_outside_the_helper() -> None:
    offenders = []
    for path in _python_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node, func in _enclosing_functions(tree):
            if not (isinstance(node, ast.Call) and node.args):
                continue
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            arg = node.args[0]
            if name == "which" and isinstance(arg, ast.Constant) and arg.value in ("git", "git.exe"):
                if path.name == "doctor.py" and func == "_run_git":
                    continue
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno} (in {func})")
    assert not offenders, "which('git') outside doctor._run_git: " + ", ".join(offenders)
