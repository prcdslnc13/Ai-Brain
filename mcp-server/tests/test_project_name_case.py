"""A project is one directory, however its name was typed.

macOS and Windows open `/src/Ai-brain` for a directory named `Ai-Brain`, and a
working directory keeps the spelling the caller used. On 2026-11-30 an agy session
started from the lower-case path wrote `Ai-brain` into its audit rows and its
checkpoint header while the project everywhere else was `Ai-Brain`. On a
case-sensitive machine the same slip would have made a second project directory.

The invariant: once a project directory exists, every surface that takes a project
name spelled with different case reads and writes THAT directory and labels its
output with THAT name.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from brain_mcp import vault

REAL = "Ai-Brain"
TYPED = "ai-brain"


def _project(vault_dir: Path, name: str = REAL) -> Path:
    d = vault_dir / "projects" / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def _project_dirs(vault_dir: Path) -> list[str]:
    return sorted(os.listdir(vault_dir / "projects"))


# --- the helper -------------------------------------------------------------


def test_an_exact_match_is_returned_unchanged(vault_dir: Path) -> None:
    _project(vault_dir)
    assert vault.canonical_project_name(REAL) == REAL


@pytest.mark.parametrize("typed", ["ai-brain", "AI-BRAIN", "Ai-brain", "aI-bRAIN"])
def test_a_single_case_variant_resolves_to_the_existing_name(vault_dir: Path, typed: str) -> None:
    _project(vault_dir)
    assert vault.canonical_project_name(typed) == REAL


def test_a_new_project_keeps_the_spelling_it_was_given(vault_dir: Path) -> None:
    _project(vault_dir)
    assert vault.canonical_project_name("Other-Thing") == "Other-Thing"


def test_two_case_variants_are_left_alone(vault_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a case-sensitive disk can hold both, so the listing is faked here.

    With two candidates there is no right one to pick, and an exact match among
    them must still win.
    """

    class _Entry:
        def __init__(self, name: str) -> None:
            self.name = name

        def is_dir(self) -> bool:
            return True

    monkeypatch.setattr(vault.os, "scandir", lambda _p: [_Entry("Ai-Brain"), _Entry("AI-BRAIN")])
    assert vault.canonical_project_name("ai-brain") == "ai-brain"
    assert vault.canonical_project_name("AI-BRAIN") == "AI-BRAIN"
    assert vault.canonical_project_name("Ai-Brain") == "Ai-Brain"


def test_a_file_with_the_name_is_not_a_project(vault_dir: Path) -> None:
    (vault_dir / "projects").mkdir(parents=True, exist_ok=True)
    (vault_dir / "projects" / REAL).write_text("not a directory", encoding="utf-8")
    assert vault.canonical_project_name(TYPED) == TYPED


@pytest.mark.parametrize("value", ["", None, 5])
def test_it_passes_non_names_through(vault_dir: Path, value: object) -> None:
    assert vault.canonical_project_name(value) == value  # type: ignore[arg-type]


def test_it_never_raises_without_a_vault(monkeypatch: pytest.MonkeyPatch) -> None:
    """It runs inside hooks: no BRAIN_VAULT, or one that is gone, changes nothing."""
    monkeypatch.delenv("BRAIN_VAULT", raising=False)
    assert vault.canonical_project_name(TYPED) == TYPED
    monkeypatch.setenv("BRAIN_VAULT", "/nonexistent/vault/for/this/test")
    assert vault.canonical_project_name(TYPED) == TYPED


def test_a_missing_projects_directory_changes_nothing(vault_dir: Path) -> None:
    projects = vault_dir / "projects"
    if projects.exists():
        projects.rmdir()
    assert vault.canonical_project_name(TYPED) == TYPED


# --- the name derived from a working directory --------------------------------


def test_project_basename_uses_the_vaults_spelling(vault_dir: Path, tmp_path: Path) -> None:
    """The 2026-11-30 case: the cwd was typed in lower case."""
    _project(vault_dir)
    cwd = tmp_path / "src" / TYPED
    cwd.mkdir(parents=True)
    assert vault.project_basename(str(cwd)) == REAL


def test_project_basename_keeps_a_new_projects_spelling(vault_dir: Path, tmp_path: Path) -> None:
    _project(vault_dir)
    cwd = tmp_path / "src" / "Brand-New"
    cwd.mkdir(parents=True)
    assert vault.project_basename(str(cwd)) == "Brand-New"


def test_project_basename_still_works_without_a_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BRAIN_VAULT", raising=False)
    cwd = tmp_path / TYPED
    cwd.mkdir()
    assert vault.project_basename(str(cwd)) == TYPED


# --- the invariant, across every surface that takes a project -------------------


def _write_checkpoint(vault_dir: Path) -> Path:
    return vault.write_checkpoint(TYPED, "did a thing")


def _save_project_memory(vault_dir: Path) -> Path:
    return vault.save_memory("project", "a decision", "We decided the thing.", project=TYPED).path


def _save_project_feedback(vault_dir: Path) -> Path:
    return vault.save_memory("feedback", "a rule", "Always do the thing.", project=TYPED).path


def _write_stub(vault_dir: Path) -> Path:
    vault.write_project_overview_stub(TYPED, "/src/" + TYPED)
    return vault.project_dir(TYPED, "overview.md")


WRITERS = {
    "write_checkpoint": _write_checkpoint,
    "save_memory-project": _save_project_memory,
    "save_memory-feedback": _save_project_feedback,
    "overview-stub": _write_stub,
}


@pytest.mark.parametrize("surface", sorted(WRITERS))
def test_every_writer_lands_in_the_existing_directory(vault_dir: Path, surface: str) -> None:
    _project(vault_dir)
    written = WRITERS[surface](vault_dir)

    # One project directory, under its original name. On a case-sensitive disk a
    # second one would appear here; on a case-insensitive one the path spelling is
    # what gives the slip away.
    assert _project_dirs(vault_dir) == [REAL]
    rel = Path(written).resolve().relative_to(vault_dir.resolve())
    assert rel.parts[:2] == ("projects", REAL), rel

    text = Path(written).read_text(encoding="utf-8")
    assert f"project: {TYPED}" not in text
    if "project:" in text.split("---")[1]:
        assert f"project: {REAL}" in text


def test_project_dir_returns_the_existing_spelling(vault_dir: Path) -> None:
    _project(vault_dir)
    assert vault.project_dir(TYPED).name == REAL
    assert vault.project_dir(TYPED, "sessions").parts[-2:] == (REAL, "sessions")


def test_readers_find_the_project_under_any_spelling(vault_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRAIN_EMBED", "0")
    _project(vault_dir)
    vault.save_memory("project", "a decision", "We decided the zebra thing.", project=REAL)

    listed = vault.list_memories(project=TYPED)
    assert [m.path.name for m in listed] == ["a-decision.md"]

    found = vault.search_memories("zebra", project=TYPED)
    assert [m.path.name for m in found] == ["a-decision.md"]

    vault.save_memory("feedback", "a rule", "Always do the zebra thing.", project=REAL)
    bundle = vault.session_start_bundle(TYPED)
    paths = [i["path"] for s in bundle["sections"] for i in s["items"]]
    assert any(f"projects/{REAL}/" in p.replace(os.sep, "/") for p in paths), paths


def test_no_entry_point_takes_a_project_without_canonicalising_it() -> None:
    """Source pin: each public function with a `project` parameter either calls the
    helper or hands the value straight to one that does. A new entry point that
    filters or labels by the raw spelling fails here until it is classified.
    """
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(vault))
    # Reviewed: these pass `project` on unchanged to a function listed as covered,
    # or only build a path through `project_dir`.
    delegates = {
        "session_start_bundle",          # -> collect_preload_candidates
        "_collect_preload_candidates",   # called only by collect_preload_candidates
        "ensure_project_overview_stub",  # -> project_dir
        "write_project_overview_stub",   # -> project_dir
        "path_in_project",               # a predicate on an already-canonical name
        "_render_memory",                # labels with the name save_memory canonicalised
        "applies_to_project",            # a glob match on the lower-cased name
        "canonical_project_name",
        "validate_project_name",
    }
    missing = []
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        params = {a.arg for a in node.args.args + node.args.kwonlyargs}
        if "project" not in params or node.name in delegates:
            continue
        calls = {
            c.func.id for c in ast.walk(node)
            if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
        }
        if not calls & {"canonical_project_name", "project_dir"}:
            missing.append(node.name)
    assert not missing, f"take `project` but never canonicalise it: {missing}"
