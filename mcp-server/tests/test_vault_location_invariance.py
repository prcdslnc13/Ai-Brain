"""Where the vault lives must not change what is in it (F42-76).

Several predicates tested the components of the *absolute* path: `search_memories`'
vector branch (`archive`/`.index`/`_setup` anywhere), doctor's sync-conflict scan
(`archive`/`.index` anywhere), `path_in_project` (`projects/<name>` anywhere) and
`is_session_path` (`sessions` anywhere). So a vault kept under a folder named
`archive` lost every vector hit and hid every conflict file, one under `sessions`
made every memory a checkpoint, and one under `projects/x` put every memory in
project x. Every path predicate now works on components relative to the Brain root.

The invariant: build the same small vault under each hostile parent and under a
neutral one; every surface gives the same answers.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from brain_mcp import doctor, vault

from conftest import _reset_module_state, memory

HOSTILE_PARENTS = ["archive", "sessions", "projects/x", ".index", "_setup", "Brain"]
TOKEN = "wombat"


def _build(base: Path) -> Path:
    brain = base / "vault" / "Brain"
    for sub in ("user", "feedback", "references", "projects"):
        (brain / sub).mkdir(parents=True, exist_ok=True)
    memory(brain / "user" / "u.md", "u", "user", f"User fact {TOKEN}.")
    memory(brain / "feedback" / "f.md", "f", "feedback", f"Rule {TOKEN}.")
    memory(brain / "projects" / "x" / "feedback" / "pf.md", "pf", "feedback", f"Proj rule {TOKEN}.")
    memory(brain / "projects" / "x" / "overview.md", "overview", "project", f"Overview {TOKEN}.")
    memory(brain / "projects" / "y" / "notes.md", "notes", "project", f"Other {TOKEN}.")
    memory(brain / "projects" / "x" / "sessions" / "2026-11-30-120000-h.md", "cp", "session",
           f"Checkpoint {TOKEN}.")
    memory(brain / "archive" / "old.md", "old", "user", f"Archived {TOKEN}.")
    memory(brain / "feedback" / "f (conflict 1).md", "f", "feedback", f"Conflict {TOKEN}.")
    return brain


def _rel(paths, brain: Path) -> list[str]:
    return sorted(Path(p).relative_to(brain).as_posix() for p in paths)


def _observe(base: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    brain = _build(base)
    monkeypatch.setenv("BRAIN_VAULT", str(brain.parent))
    monkeypatch.setenv("BRAIN_EMBED", "0")
    monkeypatch.setenv("BRAIN_MACHINE", "test-host")
    _reset_module_state()
    brain = vault.vault_root()
    every = sorted(p for p in brain.rglob("*.md"))

    out: dict = {
        "list": _rel((m.path for m in vault.list_memories()), brain),
        "list_project_x": _rel((m.path for m in vault.list_memories("project", "x")), brain),
        "list_feedback_x": _rel((m.path for m in vault.list_memories("feedback", "x")), brain),
        "recall_lexical": _rel((m.path for m in vault.search_memories(TOKEN)), brain),
        "recall_lexical_x": _rel((m.path for m in vault.search_memories(TOKEN, project="x")), brain),
        "path_in_project_x": _rel((p for p in every if vault.path_in_project(p, "x")), brain),
        "is_session_path": _rel((p for p in every if vault.is_session_path(p)), brain),
        "is_session_path_rooted": _rel((p for p in every if vault.is_session_path(p, brain)), brain),
        "sync_conflicts": [f.code for f in doctor._check_sync_conflicts(brain)],
        "sync_conflicts_via_check": sorted(
            f["code"] for f in doctor.check(None) if f["code"].startswith("SYNC_CONFLICT")),
    }

    # The vector branch, with the index stubbed: it hands back every file, and
    # search_memories must keep exactly the memories.
    from brain_mcp import embed

    monkeypatch.setenv("BRAIN_EMBED", "1")
    monkeypatch.setattr(embed.EmbedIndex, "sync", classmethod(lambda cls, *a, **k: 0))
    monkeypatch.setattr(embed.EmbedIndex, "query", classmethod(
        lambda cls, q, top_k=20, type_filter=None, project_filter=None:
        [(str(p), 1.0) for p in every]))
    out["recall_vector"] = _rel(
        (m.path for m in vault.search_memories("no-lexical-match-qqq")), brain)
    monkeypatch.setenv("BRAIN_EMBED", "0")
    return out


@pytest.fixture
def neutral(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    return _observe(tmp_path / "neutral", monkeypatch)


def test_the_neutral_answers_are_the_right_ones(neutral: dict):
    """Pin the baseline so the comparison below is against something correct."""
    assert "archive/old.md" not in neutral["list"]
    assert "archive/old.md" not in neutral["recall_vector"]
    assert "user/u.md" in neutral["recall_vector"]
    assert neutral["path_in_project_x"] == [
        "projects/x/feedback/pf.md", "projects/x/overview.md",
        "projects/x/sessions/2026-11-30-120000-h.md",
    ]
    assert neutral["is_session_path"] == ["projects/x/sessions/2026-11-30-120000-h.md"]
    assert neutral["sync_conflicts"] == ["SYNC_CONFLICTS"]
    assert neutral["sync_conflicts_via_check"] == ["SYNC_CONFLICTS"]


@pytest.mark.parametrize("parent", HOSTILE_PARENTS)
def test_every_surface_answers_the_same_under_any_parent(
    neutral: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parent: str
):
    hostile = _observe(tmp_path / "h" / parent, monkeypatch)
    for key in neutral:
        assert hostile[key] == neutral[key], (parent, key, hostile[key], neutral[key])


def test_relative_paths_keep_working():
    """Callers that hold a vault- or Brain-relative path (Memory.to_dict paths, tests)."""
    assert vault.path_in_project(Path("Brain/projects/x/feedback/a.md"), "x")
    assert vault.path_in_project(Path("projects/x/a.md"), "x")
    assert not vault.path_in_project(Path("user/projects/x/a.md"), "x")
    assert vault.is_session_path(Path("projects/x/sessions/a.md"))
    assert not vault.is_session_path(Path("user/a.md"))


def test_a_path_outside_the_vault_is_in_no_project(vault_dir: Path, tmp_path: Path):
    stray = tmp_path / "elsewhere" / "projects" / "x" / "sessions" / "a.md"
    assert not vault.path_in_project(stray, "x")
    assert not vault.is_session_path(stray)
