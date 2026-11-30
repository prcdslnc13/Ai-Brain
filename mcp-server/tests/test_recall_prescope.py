"""Project-scoped recall reads only the project's files, and says exactly what it said before (F42-81).

`search_memories(..., project=P)` used to parse every file the lexical search
matched across the whole vault and only then keep the ones under `projects/P/`:
measured on a 982-file vault, ~65 ms of a 92 ms recall was 980 `Memory.from_file`
calls on files thrown away. Now the path predicate runs before the parse, and when
no vector hit is in hand the lexical search itself is scoped to `projects/P/`.

Both are pure speed changes, so the first test compares the whole recall payload
(the JSON and the rendered text) against `_reference_search`, a copy of the
pre-change `search_memories` kept here, across a table of query / project / type /
include_sessions / top_k combinations, with and without stubbed vector hits. The
second proves the win so it cannot quietly regress: with a project filter,
`Memory.from_file` is only called for files inside the project.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from brain_mcp import render, vault


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _mem(path: Path, mtype: str, body: str, name: str | None = None) -> Path:
    name = name or path.stem
    return _write(path, f"---\nname: {name}\ndescription: {body[:60]}\ntype: {mtype}\n---\n\n{body}\n")


T0 = 1_700_000_000


def build_vault(brain: Path) -> None:
    for proj in ("Widget", "Gadget"):
        base = brain / "projects" / proj
        _mem(base / "overview.md", "project", f"{proj} overview. widget gadget shared words.")
        _mem(base / "notes" / "design.md", "project", f"{proj} design: widget widget widget.")
        _mem(base / "feedback" / "rule.md", "feedback", f"{proj} rule about widget.")
        for i in range(3):
            _write(base / "sessions" / f"2026-01-0{i + 1}-1200-test-host.md",
                   f"---\nproject: {proj}\ntype: session\n---\n\nwidget session {i} for {proj}.\n")
        # Not under sessions/, but typed session: render counts it as a checkpoint.
        _mem(base / "loose-checkpoint.md", "session", f"{proj} loose widget checkpoint.")
        _mem(base / "archive" / "old.md", "project", "archived widget note.")
        _write(base / "_draft.md", "---\ntype: project\n---\n\nwidget draft.\n")
        (base / "cp1252.md").write_bytes(b"widget caf\xe9 note\n")  # not UTF-8
        _write(base / "no-frontmatter.md", "Just a widget note without frontmatter.\n")
    # A project whose name differs from another only by case is a different project.
    _mem(brain / "projects" / "widgets" / "overview.md", "project", "widgets plural widget.")
    _mem(brain / "feedback" / "global-widget.md", "feedback", "Global widget rule widget.")
    _mem(brain / "user" / "widget-fan.md", "user", "User likes widget things.")
    _mem(brain / "references" / "widget-ref.md", "reference", "Widget dashboards.")
    _mem(brain / "archive" / "versions" / "x.md", "feedback", "versioned widget.")
    _write(brain / "activity.md", "widget activity log\n")
    for i, p in enumerate(sorted(brain.rglob("*.md"))):
        os.utime(p, (T0 + i * 60, T0 + i * 60))


def _reference_search(query, mtype=None, project=None):
    """`search_memories` as it stood before F42-81 (vector stage included)."""
    root = vault.vault_root()
    if project:
        vault.validate_project_name(project)
    use_embed = os.environ.get("BRAIN_EMBED", "1") != "0"
    ordered: list[Path] = []
    seen: set[Path] = set()
    if use_embed:
        try:
            from brain_mcp import embed as _embed
            _embed.EmbedIndex.sync()
            for path_str, _ in _embed.EmbedIndex.query(query, top_k=20, type_filter=mtype,
                                                        project_filter=project):
                p = Path(path_str)
                if p in seen or not p.exists() or not vault.is_memory_path(p, root):
                    continue
                ordered.append(p)
                seen.add(p)
        except Exception as e:
            print(f"brain embed unavailable, falling back to ripgrep: {e}", file=sys.stderr)
    rg_hits = vault._ripgrep_search(query, root)
    extras = sorted((p for p in rg_hits if p not in seen),
                    key=lambda p: (-rg_hits[p], -vault.safe_mtime(p)))
    ordered = vault._merge_lexical(ordered, extras[:vault.LEXICAL_MERGE_CAP])
    ordered.extend(extras[vault.LEXICAL_MERGE_CAP:])
    out = []
    for p in ordered:
        try:
            out.append(vault.Memory.from_file(p))
        except (OSError, ValueError):
            continue
    if mtype:
        out = [m for m in out if m.type == mtype]
    if project:
        out = [m for m in out if vault.path_in_project(m.path, project)]
    return out


def _stub_vectors(monkeypatch, brain: Path) -> None:
    """Vector hits that are all in-project, so out-of-project lexical extras would
    shift the woven positions if the lexical search were scoped while they exist."""
    from brain_mcp import embed

    def query(q, top_k=20, type_filter=None, project_filter=None):
        hits = sorted(brain.rglob("*.md"))
        if project_filter:
            hits = [p for p in hits if vault.path_in_project(p, project_filter)]
        return [(str(p), 1.0) for p in hits[:5]]

    monkeypatch.setenv("BRAIN_EMBED", "1")
    monkeypatch.setattr(embed.EmbedIndex, "sync", classmethod(lambda cls, *a, **k: None))
    monkeypatch.setattr(embed.EmbedIndex, "query", classmethod(lambda cls, *a, **k: query(*a, **k)))


QUERIES = ("widget", "Gadget", "design", "session", "nothing-matches-this", "caf")
PROJECTS = (None, "Widget", "Gadget", "widgets", "Missing")
COMBOS = [
    (q, p, t, s, k)
    for q in QUERIES for p in PROJECTS
    for t in (None, "project", "feedback", "session")
    for s in (False, True)
    for k in (3, 10)
]


def _payloads(query, project, mtype, sessions, top_k):
    payload = render.recall_payload(query, mtype=mtype, project=project, top_k=top_k,
                                    include_sessions=sessions, full_body=top_k == 10)
    return json.dumps(payload, default=str, sort_keys=True), render.render_recall(payload)


@pytest.mark.parametrize("vectors", [False, True], ids=["lexical", "with-vectors"])
def test_recall_payload_matches_pre_change_reference(vault_dir: Path, monkeypatch, vectors):
    build_vault(vault_dir)
    if vectors:
        _stub_vectors(monkeypatch, vault_dir)
    new = {c: _payloads(*c) for c in COMBOS}
    monkeypatch.setattr(vault, "search_memories", _reference_search)
    old = {c: _payloads(*c) for c in COMBOS}
    moved = [c for c in COMBOS if new[c] != old[c]]
    assert not moved, f"{len(moved)} of {len(COMBOS)} combinations changed, e.g. {moved[:3]}"
    # The table means something: project recalls found things, sessions were counted.
    assert any('"total_matches": 0' not in old[c][0] for c in COMBOS if c[1] == "Widget")
    assert any('"sessions_excluded": 0' not in old[c][0] for c in COMBOS if c[1] == "Widget")


def test_project_recall_parses_only_files_in_the_project(vault_dir: Path, monkeypatch):
    build_vault(vault_dir)
    in_project = {p for p in vault_dir.rglob("*.md") if vault.path_in_project(p, "Widget")}
    parsed: list[Path] = []
    real = vault.Memory.from_file.__func__

    def counting(cls, path):
        parsed.append(Path(path))
        return real(cls, path)

    monkeypatch.setattr(vault.Memory, "from_file", classmethod(counting))
    hits = vault.search_memories("widget", project="Widget")
    assert hits, "the query must match something in the project"
    assert parsed and set(parsed) <= in_project, sorted(set(parsed) - in_project)

    parsed.clear()
    vault.search_memories("widget")  # unscoped recall still reads everything it matched
    assert len({p for p in parsed if p not in in_project}) > 5


def test_lexical_search_is_scoped_to_the_project_dir_only_when_safe(vault_dir: Path):
    build_vault(vault_dir)
    root = vault.vault_root()
    scope = vault._project_search_scope(root, "Widget")
    assert scope == vault.project_dir("Widget", root=root)
    hits = vault._ripgrep_search("widget", root, scope=scope)
    assert hits and all(vault.path_in_project(p, "Widget", root) for p in hits)
    full = vault._ripgrep_search("widget", root)
    assert {p: n for p, n in full.items() if vault.path_in_project(p, "Widget", root)} == hits

    # Every case where a scoped walk could see something the whole-vault walk does not.
    assert vault._project_search_scope(root, "Missing") is None
    assert vault._project_search_scope(root, "WIDGET") is None  # case-insensitive FS alias
    hidden = vault.project_dir(".hidden", root=root)
    _mem(hidden / "x.md", "project", "widget hidden")
    assert vault._project_search_scope(root, ".hidden") is None  # rg skips hidden dirs
    outside = vault_dir.parent.parent / "outside-proj"
    _mem(outside / "y.md", "project", "widget outside")
    link = vault.projects_root(root) / "Linked"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create a symlink here")
    assert vault._project_search_scope(root, "Linked") is None  # rg does not follow it
