"""Bookkeeping names are excluded at the Brain root only, and case-blind.

F42-75: `is_memory_path` applied EXCLUDE_FILES at any depth, so a memory titled
"activity" (`user/activity.md`) or "readme" was invisible to list, recall and the
index, and `brain forget` refused it. Only the root-level `Brain/activity.md`,
`Brain/README.md` and `Brain/_index.md` are bookkeeping.

2026-11-30 review: the exclusions were matched case-sensitively while the filesystem
may not be. On APFS/NTFS `brain forget Brain/ACTIVITY.md` (pre-approved agent
surface) deleted the audit log, `readme.md` the vault README, and `Archive/...` a file
in the archive store. The predicate folds case for its exclusions.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from brain_mcp import vault

from conftest import memory


def _case_insensitive_fs(d: Path) -> bool:
    probe = d / "CaseProbe.tmp"
    probe.write_text("x", encoding="utf-8")
    try:
        return (d / "caseprobe.tmp").exists()
    finally:
        probe.unlink()


@pytest.mark.parametrize("title", ["activity", "readme"])
def test_a_memory_titled_like_a_bookkeeping_file_is_a_memory(vault_dir: Path, title: str):
    res = vault.save_memory("user", title, f"The {title} memory mentions quokka.")
    assert res.path.parent == vault_dir / "user"
    assert vault.is_memory_path(res.path, vault_dir)
    assert res.path in {m.path for m in vault.list_memories()}
    assert res.path in {m.path for m in vault.list_memories("user")}
    assert res.path in {m.path for m in vault.search_memories("quokka")}
    assert res.path in set(vault.iter_indexable_md(vault_dir))
    deleted, version = vault.forget_memory_archived(str(res.path.relative_to(vault_dir.parent)))
    assert deleted == res.path and not res.path.exists() and version.exists()


@pytest.mark.parametrize("name", sorted(vault.EXCLUDE_FILES))
def test_root_bookkeeping_files_stay_excluded_and_unforgettable(vault_dir: Path, name: str):
    f = vault_dir / name
    f.write_text("quokka bookkeeping\n", encoding="utf-8")
    assert not vault.is_memory_path(f, vault_dir)
    assert f not in {m.path for m in vault.list_memories()}
    assert f not in {m.path for m in vault.search_memories("quokka")}
    with pytest.raises(PermissionError):
        vault.forget_memory_archived(f"Brain/{name}")
    assert f.exists()


@pytest.mark.parametrize("real, spelled", [
    ("activity.md", "ACTIVITY.md"),
    ("README.md", "readme.md"),
    ("_index.md", "_INDEX.md"),
    ("archive/versions/old.md", "Archive/versions/old.md"),
    (".index/notes.md", ".INDEX/notes.md"),
    ("_setup/notes.md", "_SETUP/notes.md"),
])
def test_forget_refuses_a_case_changed_bookkeeping_path(vault_dir: Path, real: str, spelled: str):
    target = vault_dir / real
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("must survive\n", encoding="utf-8")
    # The predicate refuses the other spelling on every filesystem ...
    assert not vault.is_memory_path(vault_dir / spelled, vault_dir)
    # ... and forget never reaches the real file through it.
    if _case_insensitive_fs(vault_dir):
        with pytest.raises(PermissionError):
            vault.forget_memory_archived(f"Brain/{spelled}")
    else:
        with pytest.raises((PermissionError, FileNotFoundError)):
            vault.forget_memory_archived(f"Brain/{spelled}")
    assert target.read_text(encoding="utf-8") == "must survive\n"


def test_forget_refuses_a_path_through_a_directory_symlink_out_of_the_vault(
    vault_dir: Path, tmp_path: Path
):
    outside = tmp_path / "outside"
    victim = memory(outside / "victim.md", "victim", "user", "Outside the vault.")
    try:
        os.symlink(outside, vault_dir / "user" / "linked", target_is_directory=True)
    except (OSError, NotImplementedError):  # pragma: no cover - Windows without privilege
        pytest.skip("cannot create a directory symlink here")
    with pytest.raises(PermissionError):
        vault.forget_memory_archived("Brain/user/linked/victim.md")
    assert victim.exists()
