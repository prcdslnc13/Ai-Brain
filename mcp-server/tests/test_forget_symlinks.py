"""`forget` acts on the file it validated, never on a link to it (S2, 2026-11-30).

`forget_memory_archived` validated `p.resolve()` and then unlinked the unresolved `p`.
A symlink outside Brain/ pointing at a real memory passed every check, an archive copy
was written, "forgot" was reported -- and only the link was deleted. `forget` is on the
pre-approved agent surface, so the caller is whoever got a model to run it.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from brain_mcp import vault

from conftest import _reset_module_state, memory

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="symlink creation needs privileges on Windows"
)


def _archive_files(brain: Path) -> list[Path]:
    versions = brain / "archive" / "versions"
    return sorted(versions.rglob("*.md")) if versions.exists() else []


def test_an_external_symlink_to_a_memory_is_refused(vault_dir: Path, tmp_path: Path) -> None:
    real = memory(vault_dir / "user" / "keep-me.md", "keep me", "user", "A real memory.")
    link = tmp_path / "outside" / "looks-like-a-memory.md"
    link.parent.mkdir()
    link.symlink_to(real)

    with pytest.raises(PermissionError, match="symlink"):
        vault.forget_memory_archived(str(link))

    assert link.is_symlink(), "the link must be left alone"
    assert real.read_text(encoding="utf-8").endswith("A real memory.\n")
    assert _archive_files(vault_dir) == [], "a refused forget archives nothing"


def test_a_symlink_inside_the_vault_is_refused_too(vault_dir: Path) -> None:
    real = memory(vault_dir / "user" / "target.md", "target", "user", "Real.")
    link = vault_dir / "user" / "alias.md"
    link.symlink_to(real)
    with pytest.raises(PermissionError, match="symlink"):
        vault.forget_memory_archived(str(link))
    assert link.is_symlink() and real.exists()


@pytest.mark.parametrize("spelling", ["user/rel.md", "Brain/user/rel.md"])
def test_a_relative_path_still_forgets(vault_dir: Path, spelling: str) -> None:
    real = memory(vault_dir / "user" / "rel.md", "rel", "user", "Bye.")
    deleted, version = vault.forget_memory_archived(spelling)
    assert not real.exists()
    assert deleted == vault_dir / "user" / "rel.md"
    assert version.exists()


def test_a_vault_reached_through_a_symlinked_parent_still_forgets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """macOS /tmp -> /private/tmp is the everyday case: BRAIN_VAULT names a path with
    a link in it, so neither the caller's path nor the root is in resolved form."""
    real_root = tmp_path / "real"
    brain = real_root / "vault" / "Brain"
    for sub in ("user", "feedback", "references", "projects"):
        (brain / sub).mkdir(parents=True)
    via = tmp_path / "via"
    via.symlink_to(real_root, target_is_directory=True)
    monkeypatch.setenv("BRAIN_VAULT", str(via / "vault"))
    monkeypatch.setenv("BRAIN_EMBED", "0")
    monkeypatch.setenv("BRAIN_MACHINE", "test-host")
    _reset_module_state()
    try:
        a = memory(brain / "user" / "a.md", "a", "user", "A.")
        b = memory(brain / "user" / "b.md", "b", "user", "B.")
        # Spelled through the link, as BRAIN_VAULT names it ...
        deleted, _ = vault.forget_memory_archived(str(via / "vault" / "Brain" / "user" / "a.md"))
        assert not a.exists()
        # vault_root() resolves BRAIN_VAULT, so the reported path is the real one.
        assert deleted == vault.vault_root() / "user" / "a.md"
        # ... and in resolved form.
        vault.forget_memory_archived(str(b))
        assert not b.exists()
        assert len(_archive_files(brain)) == 2
    finally:
        _reset_module_state()
