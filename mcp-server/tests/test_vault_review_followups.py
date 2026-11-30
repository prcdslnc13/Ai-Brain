"""Three path-predicate fixes from the 2026-11-30 review of the Phase 2 diff.

1. A project named after a bookkeeping directory (`Archive`, `.Index`, `_SETUP`, in
   any case) saved fine and was then invisible: `is_memory_path` excludes every path
   through an EXCLUDE_DIRS name, case-folded. `validate_project_name` now refuses
   such names, so every write surface refuses them and `project_basename` degrades
   to None as it does for any other unusable directory name.
2. `_rel_parts`' resolve fallback returned `_comparable`'s case-folded parts (Windows
   normcase lowercases), so `path_in_project(p, "Ai-Brain")` failed whenever it ran.
3. `_env_brain_root` cached a relative BRAIN_VAULT on the raw string, so after a
   chdir the predicates kept the old root while `vault_root()` moved.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from brain_mcp import vault

RESERVED = ["Archive", "archive", "ARCHIVE", ".Index", ".index", "_SETUP", "_setup"]


@pytest.mark.parametrize("name", RESERVED)
def test_bookkeeping_directory_names_are_not_project_names(name: str):
    with pytest.raises(vault.ProjectNameError, match="reserved"):
        vault.validate_project_name(name)


@pytest.mark.parametrize("name", ["Archive", "archive", ".Index", "_SETUP"])
def test_every_write_surface_refuses_them(vault_dir: Path, tmp_path: Path, name: str):
    with pytest.raises(vault.ProjectNameError, match="reserved"):
        vault.save_memory("project", "note", "body", project=name)
    with pytest.raises(vault.ProjectNameError, match="reserved"):
        vault.save_memory("feedback", "rule", "body", project=name)
    with pytest.raises(vault.ProjectNameError, match="reserved"):
        vault.write_checkpoint(name, "summary")
    with pytest.raises(vault.ProjectNameError, match="reserved"):
        vault.write_project_overview_stub(name, str(tmp_path))
    with pytest.raises(vault.ProjectNameError, match="reserved"):
        vault.ensure_project_overview_stub(name, str(tmp_path))
    assert not (vault.projects_root(vault_dir) / name).exists()


@pytest.mark.parametrize("name", ["Archive", ".index", "_Setup"])
def test_a_cwd_with_a_reserved_basename_degrades_to_no_project(tmp_path: Path, name: str):
    """The hooks take their project from here: None, never a raise."""
    assert vault.project_basename(str(tmp_path / name)) is None


def test_names_that_merely_contain_a_reserved_word_still_pass():
    for ok in ("archive-tools", "my_archive", "index", "setup", "Archived"):
        assert vault.validate_project_name(ok) == ok


def test_resolve_fallback_keeps_the_real_spelling(vault_dir: Path, tmp_path: Path, monkeypatch):
    """Force the fallback (the path reaches the root only through a symlink) and fold
    case the way Windows' normcase does; the project test must still match."""
    note = vault_dir / "projects" / "Ai-Brain" / "notes" / "x.md"
    note.parent.mkdir(parents=True)
    note.write_text("x\n", encoding="utf-8")
    link = tmp_path / "linked-vault"
    try:
        link.symlink_to(vault_dir.parent, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create a symlink here")
    via_link = link / "Brain" / "projects" / "Ai-Brain" / "notes" / "x.md"
    root = vault_dir.resolve()
    monkeypatch.setattr(vault, "_comparable", lambda p: Path(str(p).lower()))

    assert vault.brain_rel_parts(via_link, root) == ("projects", "Ai-Brain", "notes", "x.md")
    assert vault.path_in_project(via_link, "Ai-Brain", root)
    assert not vault.path_in_project(via_link, "ai-brain", root)


def test_relative_brain_vault_follows_the_cwd(tmp_path: Path, monkeypatch):
    for d in ("a", "b"):
        (tmp_path / d / "v" / "Brain").mkdir(parents=True)
    monkeypatch.setattr(vault, "_ENV_ROOT_CACHE", None)
    monkeypatch.setenv("BRAIN_VAULT", "v")
    monkeypatch.chdir(tmp_path / "a")
    assert vault._env_brain_root() == vault.vault_root()
    assert vault._env_brain_root() == (tmp_path / "a" / "v" / "Brain").resolve()
    monkeypatch.chdir(tmp_path / "b")
    assert vault._env_brain_root() == vault.vault_root()
    assert vault._env_brain_root() == (tmp_path / "b" / "v" / "Brain").resolve()
    # The predicates follow: a file in b's vault is a memory there, a's is not.
    b_note = (tmp_path / "b" / "v" / "Brain" / "projects" / "P" / "n.md").resolve()
    assert vault.path_in_project(b_note, "P")
    assert not vault.path_in_project((tmp_path / "a" / "v" / "Brain" / "projects" / "P"
                                      / "n.md").resolve(), "P")


def test_absolute_brain_vault_is_still_cached(vault_dir: Path, monkeypatch):
    monkeypatch.setattr(vault, "_ENV_ROOT_CACHE", None)
    first = vault._env_brain_root()
    assert vault._ENV_ROOT_CACHE is not None and vault._env_brain_root() is first


def test_indexed_at_current_mtime_reads_the_index(vault_dir: Path):
    """The guard that keeps part 1 from re-embedding a lingering stub every session."""
    import os

    from brain_mcp import embed

    note = vault_dir / "projects" / "P" / "overview.md"
    note.parent.mkdir(parents=True)
    note.write_text("---\nstub: true\n---\n\nx\n", encoding="utf-8")
    assert not vault._indexed_at_current_mtime(note)  # no index at all
    conn = embed._connect()
    try:
        conn.execute("INSERT INTO embeddings(path, mtime, vector, recipe) VALUES (?, ?, ?, ?)",
                     (embed._index_key(note, vault_dir), note.stat().st_mtime, b"", "r"))
        conn.commit()
    finally:
        conn.close()
    assert vault._indexed_at_current_mtime(note)
    os.utime(note, (1_600_000_000, 1_600_000_000))
    assert not vault._indexed_at_current_mtime(note)
