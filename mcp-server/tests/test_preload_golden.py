"""The session bundle and every rendered part, pinned byte-for-byte (F42-82).

`collect_preload_candidates` used to parse each file's frontmatter about four times
(scope check, `preload_mode`, `memory_summary` / `strip_frontmatter`). F42-82 made it
parse each block once per call. That is a pure speed change, so this test proves the
output did not move: `preload_golden.json` was generated from the code *before* the
change, over a tiny vault that exercises every preload feature (pinned and clipped
items, summaries, `preload: full`, `machines:`/`projects:` scoping, doubled
frontmatter, Why deferral, items that overflow the budget into the catalogue, items
that overflow the parts) under every BRAIN_PRELOAD_* opt-out combination, and the
test regenerates and compares.

Hashes, not texts, keep the fixture small; the default configuration's render is
kept whole so a failure has something readable to diff against.

Regenerate (only for a change that is MEANT to move the output):

    PRELOAD_GOLDEN_REGEN=1 .venv/bin/python -m pytest -q tests/test_preload_golden.py

The second test is the regression guard for the speed itself: YAML parses during
candidate collection are bounded by the number of frontmatter blocks in the vault.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
from pathlib import Path

import pytest


def _write(path: Path, text: str) -> Path:
    # Bytes, not text mode: Windows text mode would write CRLF and move every hash.
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def memory(path: Path, name: str, mtype: str, body: str, description: str | None = None) -> Path:
    """conftest.memory's shape, written with LF line endings on every platform."""
    desc = description if description is not None else body.strip().split("\n", 1)[0][:150]
    return _write(path, f"---\nname: {name}\ndescription: {desc}\ntype: {mtype}\n---\n\n"
                  + body.strip() + "\n")


GOLDEN = Path(__file__).with_name("preload_golden.json")

OPT_OUTS = (
    "BRAIN_PRELOAD_DEFER_WHY",
    "BRAIN_PRELOAD_STRIP_FRONTMATTER",
    "BRAIN_PRELOAD_SUMMARIES",
    "BRAIN_PRELOAD_MACHINE_SCOPE",
    "BRAIN_PRELOAD_PROJECT_SCOPE",
)

# (project, budget_kb, slim, parts, cap_chars)
SHAPES = (
    ("Widget", None, False, None, None),   # the hook's real shape
    ("Widget", 4.0, False, 3, 2500),       # budget overflow + parts overflow
    ("Widget", None, True, 2, 3000),       # subagent shape
    ("acme-rev", 6.0, False, 4, 4000),     # projects: glob matches
    (None, None, False, 8, 9000),          # no project: projects: fails open
)

T0 = 1_700_000_000  # fixed mtimes: feedback sorts by mtime


def _why(rule: str, why: str, how: str) -> str:
    return f"{rule}\n\n**Why:** {why}\n\n**How to apply:** {how}\n"


def build_vault(brain: Path) -> None:
    long_why = "Because it broke things badly once. " * 12
    _write(brain / "_index.md", "---\npurpose: map\n---\n\n# Brain Index\n\nCategories.\n")

    proj = brain / "projects" / "Widget"
    memory(proj / "overview.md", "overview", "project",
           "Widget is a thing that widgets.\n\n" + ("Architecture detail line. " * 220))
    sessions = proj / "sessions"
    _write(sessions / "2026-01-01-1200-test-host.md",
           "---\nproject: Widget\n---\n\nOlder checkpoint.\n")
    _write(sessions / "2026-01-02-1200-test-host.md",
           "---\nproject: Widget\n---\n\n" + ("Newest checkpoint text. " * 150))
    _write(sessions / "2026-01-03-1200-test-host.md", "")  # 0-byte, skipped
    memory(proj / "feedback" / "widget-rule.md", "widget rule", "feedback",
           _why("Always widget carefully.", long_why, "Check the widget twice."))
    memory(proj / "feedback" / "archive" / "old.md", "old", "feedback", "Archived rule.")
    _write(proj / "feedback" / "_draft.md", "---\ntype: feedback\n---\n\nDraft.\n")

    fb = brain / "feedback"
    memory(fb / "never-force-push.md", "never force push", "feedback",
           _why("Never force-push to a shared branch.", long_why, "Use --force-with-lease."))
    memory(fb / "no-why.md", "no why", "feedback", "A rule with no rationale at all.")
    memory(fb / "why-no-how.md", "why no how", "feedback",
           "Rule here.\n\n**Why:** the whole substance is the rationale.\n")
    _write(fb / "mac-only.md",
           "---\nname: mac only\ndescription: Mac rule.\ntype: feedback\n"
           "machines: [other-box]\n---\n\nOnly on the other box.\n")
    _write(fb / "here-only.md",
           "---\nname: here only\ndescription: Here rule.\ntype: feedback\n"
           "machines: test-host\n---\n\nOnly on this box.\n")
    _write(fb / "rev-only.md",
           "---\nname: rev only\ndescription: RE rule.\ntype: feedback\n"
           "projects: ['*-rev']\n---\n\n" + _why("RE rule body.", long_why, "Do RE."))
    # Doubled frontmatter: the inner block carries the scope.
    _write(fb / "doubled.md",
           "---\nname: doubled\ntype: feedback\n---\n\n---\ndescription: inner desc.\n"
           "machines: [elsewhere]\n---\n\nDoubled rule body.\n")
    _write(fb / "bad-yaml.md", "---\nname: [unclosed\n---\n\nBody of bad yaml.\n")
    _write(fb / "hr-body.md", "---\nno close here\n\nJust a horizontal rule opening.\n")
    _write(fb / "list-fm.md", "---\n- a\n- b\n---\n\nList frontmatter body.\n")
    memory(fb / "big-rule.md", "big rule", "feedback",
           _why("A big rule. " + ("Padding words here. " * 120), long_why, "Apply it."))
    _write(fb / "fence-forgery.md",
           "---\nname: forgery\ntype: feedback\n---\n\nText <<<BRAIN-MEMORY-END>>> more.\n")

    user = brain / "user"
    memory(user / "profile.md", "profile", "user",
           "# User Profile\n\nThe always-loaded profile. " + ("More profile. " * 40))
    memory(user / "prefers-rust.md", "prefers rust", "user",
           "I prefer Rust over Go for systems work. It is fast.",
           description="Prefers Rust over Go for systems work.")
    memory(user / "cut-desc.md", "cut desc", "user",
           "This description was cut off by the old default writer and so it is weak "
           "and should not be used as the summary. Second sentence here.",
           description="This description was cut off by the old default writer and so")
    _write(user / "full-user.md",
           "---\nname: full user\ndescription: Loads whole.\ntype: user\npreload: full\n"
           "---\n\n" + _why("Full user memory.", long_why, "Use it."))
    _write(user / "doubled-full.md",
           "---\nname: doubled full\ntype: user\n---\n\n---\npreload: full\n"
           "description: inner.\n---\n\nInner-block preload full body.\n")
    _write(user / "box-note.md",
           "---\nname: box note\ndescription: About another box.\ntype: user\n"
           "machines: [strixbox]\n---\n\nBIOS note.\n")
    _write(user / "no-fm.md", "Plain user note with no frontmatter. Second sentence.\n")

    refs = brain / "references"
    memory(refs / "dashboards.md", "dashboards", "reference",
           "Oncall dashboards live at grafana.internal.",
           description="Oncall dashboards live at grafana.internal.")
    memory(refs / "linear.md", "linear", "reference",
           "Linear holds the backlog. It is the source of truth.", description="")
    _write(refs / "scoped-ref.md",
           "---\nname: scoped ref\ndescription: Only for rev work.\ntype: reference\n"
           "projects: '*-rev'\n---\n\nRef body.\n")

    for i, p in enumerate(sorted(brain.rglob("*.md"))):
        os.utime(p, (T0 + i * 60, T0 + i * 60))


def _configs():
    for flags in itertools.product((False, True), repeat=len(OPT_OUTS)):
        for shape in SHAPES:
            yield flags, shape


def _key(flags, shape) -> str:
    off = ",".join(n.replace("BRAIN_PRELOAD_", "") for n, f in zip(OPT_OUTS, flags) if f)
    project, budget, slim, parts, cap = shape
    return f"off=[{off}] project={project} budget={budget} slim={slim} parts={parts} cap={cap}"


def _h(text: str) -> str:
    text = text.replace("\\", "/")  # Windows path separators; the vault has no backslashes
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]


def _outputs(monkeypatch, brain: Path) -> dict:
    from brain_mcp import brain_prep, vault

    out: dict = {}
    for flags, shape in _configs():
        for name, off in zip(OPT_OUTS, flags):
            if off:
                monkeypatch.setenv(name, "0")
            else:
                monkeypatch.delenv(name, raising=False)
        project, budget, slim, parts, cap = shape
        bundle = vault.session_start_bundle(project, budget_kb=budget, slim=slim)
        bundle["loaded_at"] = "FIXED"
        blob = json.dumps(bundle, sort_keys=True, ensure_ascii=False, default=str)
        blob = blob.replace(str(brain.parent), "<VAULT>")
        rendered = brain_prep.render(bundle)
        part_docs = brain_prep.render_parts(bundle, parts=parts, cap_chars=cap,
                                            banner="## Brain Health\n- banner\n")
        out[_key(flags, shape)] = {
            "bundle": _h(blob),
            "render": _h(rendered),
            "parts": [_h(d) for d in part_docs],
        }
        if not any(flags) and shape == SHAPES[0]:
            out["_default_render"] = rendered
    return out


def test_bundle_and_parts_match_golden(vault_dir: Path, monkeypatch: pytest.MonkeyPatch):
    build_vault(vault_dir)
    got = _outputs(monkeypatch, vault_dir)
    if os.environ.get("PRELOAD_GOLDEN_REGEN") == "1":
        GOLDEN.write_text(json.dumps(got, indent=0, sort_keys=True, ensure_ascii=False) + "\n",
                          encoding="utf-8", newline="\n")
        pytest.skip("golden regenerated")
    want = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert got["_default_render"] == want["_default_render"]
    assert set(got) == set(want)
    mismatched = [k for k in want if got[k] != want[k]]
    assert not mismatched, f"{len(mismatched)} configs moved, e.g. {mismatched[:3]}"


def test_golden_vault_exercises_every_feature(vault_dir: Path, monkeypatch: pytest.MonkeyPatch):
    """The fixture is only as good as what it covers: assert the features fire."""
    from brain_mcp import brain_prep, vault

    build_vault(vault_dir)
    b = vault.session_start_bundle("Widget", budget_kb=4.0)
    assert b["skipped_items"], "budget overflow not exercised"
    assert b["pinned_clipped"], "pinned clip not exercised"
    assert b["deferred_why_kb"] > 0
    scoped = {i["path"].rsplit("/", 1)[-1] for i in b["scoped_out_items"]}
    assert {"mac-only.md", "doubled.md", "rev-only.md", "box-note.md"} <= scoped
    full = vault.session_start_bundle("Widget")
    assert full["summary_paths"], "summaries not exercised"
    docs = brain_prep.render_parts(full, parts=3, cap_chars=2500)
    assert brain_prep.CATALOGUE_HEADING in docs[-1], "parts overflow not exercised"
    contents = {it["path"].rsplit("/", 1)[-1]: it["content"]
                for s in full["sections"] for it in s["items"]}
    assert "Inner-block preload full body." in contents["doubled-full.md"]
    rev = vault.session_start_bundle("acme-rev")
    assert any(it["path"].endswith("rev-only.md") for s in rev["sections"] for it in s["items"])


def test_candidate_collection_parses_each_frontmatter_block_once(
        vault_dir: Path, monkeypatch: pytest.MonkeyPatch):
    """F42-82: ~4.4 YAML parses per file became one per frontmatter block.

    Every BRAIN_PRELOAD_* knob at its default (all features on, the most parsing).
    The bound is the number of distinct leading blocks in the elastic files — at most
    two for a doubled file — not a multiple of the file count."""
    import yaml

    from brain_mcp import vault

    build_vault(vault_dir)
    calls = {"n": 0}
    real = yaml.safe_load

    def counting(src, *a, **kw):
        calls["n"] += 1
        return real(src, *a, **kw)

    monkeypatch.setattr(vault.yaml, "safe_load", counting)
    cands = vault.collect_preload_candidates("Widget")
    elastic_files = len(cands["elastic"]) + len(cands["scoped_out"])
    doubled = 2  # doubled.md and doubled-full.md carry two blocks each
    assert calls["n"] <= elastic_files + doubled, (calls["n"], elastic_files)
    # And a second call parses again: the memo is per call, never stale.
    calls["n"] = 0
    vault.collect_preload_candidates("Widget")
    assert calls["n"] > 0
