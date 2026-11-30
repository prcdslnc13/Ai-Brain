"""doctor.check() reads the corpus once per run, and says exactly what it said before.

F42-83: four checks (frontmatter, descriptions, memory sizes, pinned sizes) each
re-read the same memory files, and the sync-conflict scan walked the whole vault three
times, on every session start. `check()` now builds one `_RunCache` per run and passes
it to the checks. This is a speed refactor only, so the governing test is the
differential one: a vault built to trip as many findings as practical at once must
produce byte-identical findings and banner to the golden captured from the code
*before* the refactor (`doctor_golden_findings.json`).

Regenerate the golden only for a deliberate change to doctor's output:
    DOCTOR_GOLDEN_REGEN=1 python -m pytest -q tests/test_doctor_run_cache.py
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from brain_mcp import doctor, vault
from conftest import _write, memory

GOLDEN = Path(__file__).with_name("doctor_golden_findings.json")
DAY = 86400


def _cut(n: int) -> str:
    """A description that reads as a body copy cut off mid-sentence."""
    return " ".join(f"word{i}" for i in range(n))


def _build_feature_vault(brain: Path) -> dict[Path, float]:
    """A vault tripping as many doctor findings as practical at once.

    Returns the mtime to stamp on each file: everything is pinned relative to one
    base, so ordering-by-mtime inside the bundle and every "N days old" message is
    deterministic however fast or slow the machine writing it is.
    """
    files: list[Path] = []
    old: dict[Path, float] = {}

    # --- Sync conflicts: all three patterns, 4 hits (sample of 3 + "1 more"), plus
    # copies under archive/ and .index/ that must be ignored.
    for rel in (
        "feedback/rule (conflict 2026-01-01).md",
        "user/note.sync-conflict-20260101-120000-ABC.md",
        "references/ref (Joe's conflicted copy 2026-01-01).md",
        "projects/Alpha/x (conflict).md",
        "archive/versions/y (conflict).md",
        ".index/z (conflict).md",
    ):
        files.append(_write(brain / rel, "---\nname: c\ndescription: A conflict copy.\n"
                                         "type: feedback\n---\n\nConflict copy body.\n"))

    # --- Malformed frontmatter: one bad file in each of user/feedback/references, so
    # the 3-item sample is fixed by MEMORY_DIRS order rather than by scandir order,
    # then several more under projects/ for the "(+N more)" tail.
    files.append(_write(brain / "user" / "no-frontmatter.md", "Just a body, no block.\n"))
    files.append(_write(brain / "feedback" / "bad-type.md",
                        "---\nname: bad\ndescription: Bad type here.\ntype: [x]\n---\n\nBody.\n"))
    p = brain / "references" / "cp1252.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"---\nname: c\ndescription: caf\xe9.\ntype: reference\n---\n\ncaf\xe9\n")
    files.append(p)
    files.append(_write(brain / "projects" / "Alpha" / "unterminated.md",
                        "---\nname: u\ntype: project\n\nNo close.\n"))
    files.append(_write(brain / "projects" / "Alpha" / "invalid-yaml.md",
                        "---\nname: a: b: c\ntype: project\n---\n\nBody.\n"))
    files.append(_write(brain / "projects" / "Alpha" / "not-mapping.md",
                        "---\n- a\n- b\n---\n\nBody.\n"))

    # --- Weak descriptions (cut, missing) and nested frontmatter.
    for i in range(3):
        files.append(memory(brain / "user" / f"cut-user-{i}.md", f"cut user {i}", "user",
                            _cut(40) + " end of the line here."))
    files.append(memory(brain / "references" / "missing-desc.md", "missing", "reference",
                        "A reference with no description at all.", description=""))
    for i in range(4):
        files.append(memory(brain / "feedback" / f"cut-fb-{i}.md", f"cut fb {i}", "feedback",
                            _cut(45) + " closes later."))
    files.append(_write(brain / "feedback" / "nested.md",
                        "---\nname: nested\ndescription: Outer block.\ntype: feedback\n---\n\n"
                        "---\ndescription: Inner block wins here.\n---\n\nThe nested body.\n"))
    files.append(memory(brain / "user" / "profile.md", "profile", "user",
                        "# User Profile\n\nThe user is a test fixture.",
                        description="The test user's profile."))

    # --- Oversized memories (preload cost over the soft limit) and enough feedback to
    # saturate the session and subagent budgets and overflow the hook parts.
    for i in range(70):
        body = (f"Rule number {i} says something specific about the tests. "
                + " ".join(f"detail{i}x{j}" for j in range(180))
                + f"\n\n**Why:** reason {i}. " + "because " * 60
                + "\n\n**How to apply:** apply it.\n")
        files.append(memory(brain / "feedback" / f"big-rule-{i:02d}.md", f"big rule {i}",
                            "feedback", body, description=f"Big rule {i} for the fixture."))
    for i in range(2):
        files.append(memory(brain / "projects" / "Alpha" / "feedback" / f"pf-{i}.md",
                            f"pf {i}", "feedback",
                            f"Project rule {i}. " + "padding " * 250,
                            description=f"Project rule {i}."))
    for i in range(5):
        files.append(memory(brain / "references" / f"ref-{i}.md", f"ref {i}", "reference",
                            f"Reference {i} points somewhere useful.",
                            description=f"Reference {i} points somewhere useful."))

    # --- Projects: Alpha (current) has a stub overview, a misnamed real overview and
    # old checkpoints; Big has an oversized overview and checkpoint; Ghost holds only a
    # stale stub; Fresh is a normal project.
    def stub(proj: str) -> Path:
        return _write(brain / "projects" / proj / "overview.md",
                      f"---\nname: overview\ndescription: Stub.\ntype: project\nstub: true\n"
                      f"---\n\n# {proj} — overview (STUB)\n\nSource material: none.\n")

    files.append(stub("Alpha"))
    files.append(memory(brain / "projects" / "Alpha" / "alpha-overview.md", "alpha overview",
                        "project", "The real Alpha overview, saved under the wrong name."))
    for i in range(2):
        c = _write(brain / "projects" / "Alpha" / "sessions" / f"2026-01-0{i + 1}-1200-test-host.md",
                   f"---\nproject: Alpha\n---\n\nAlpha session {i}.\n")
        files.append(c)
        old[c] = 45 * DAY
    files.append(memory(brain / "projects" / "Big" / "overview.md", "overview", "project",
                        "Big overview. " + "x" * (vault.pinned_max_chars("overview") + 500)))
    files.append(_write(brain / "projects" / "Big" / "sessions" / "2026-02-01-1200-test-host.md",
                        "---\nproject: Big\n---\n\n"
                        + "y" * (vault.pinned_max_chars("checkpoint") + 500) + "\n"))
    g = stub("Ghost")
    files.append(g)
    old[g] = 90 * DAY
    files.append(memory(brain / "projects" / "Fresh" / "overview.md", "overview", "project",
                        "Fresh is a perfectly ordinary project."))
    files.append(memory(brain / "projects" / "Fresh" / "decision.md", "decision", "project",
                        "Fresh decided something."))

    # --- activity.md: enough signal-without-save and promise-without-save rows for
    # SAVE_GAP and PROMISE_GAP.
    rows = [
        f"2026-11-0{i % 9 + 1} 10:{i:02d} claude Alpha [sig=Y sav=N nud={'Y' if i % 2 else 'N'} "
        f"pro={'Y' if i < 2 else 'N'} too=Y sys=N re=N] snippet {i}"
        for i in range(6)
    ]
    _write(brain / "activity.md", "\n".join(rows) + "\n")

    base = time.time() - DAY
    stamps: dict[Path, float] = {}
    for i, f in enumerate(files):
        stamps[f] = base - old.get(f, 0) + i  # distinct, ordered, stable
    return stamps


def _stamp(stamps: dict[Path, float]) -> None:
    for f, t in stamps.items():
        os.utime(f, (t, t))


def _normalise(obj, vault_root: Path):
    text = json.dumps(obj, indent=1, sort_keys=True, ensure_ascii=False)
    for root in {str(vault_root), str(vault_root.resolve())}:
        text = text.replace(json.dumps(root)[1:-1], "<VAULT>")
    return json.loads(text)


@pytest.fixture
def feature_vault(vault_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _stamp(_build_feature_vault(vault_dir))
    # Environment-only checks: where this interpreter imports brain_mcp from is not
    # a property of the vault, and would put a machine path into the golden.
    monkeypatch.setattr(doctor, "_check_editable_install",
                        lambda: [doctor.Finding("ok", "INSTALL_OK", "brain_mcp at <PKG>")])
    return vault_dir


def _capture(brain: Path) -> dict:
    findings = doctor.check("Alpha", None)
    return _normalise({
        "findings": findings,
        "banner": doctor.render_banner(findings),
        "banner_info": doctor.render_banner(findings, min_severity="info"),
    }, brain.parent)


def test_findings_match_the_pre_refactor_golden(feature_vault: Path) -> None:
    got = _capture(feature_vault)
    if os.environ.get("DOCTOR_GOLDEN_REGEN") == "1":
        GOLDEN.write_text(json.dumps(got, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    want = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert got["findings"] == want["findings"]
    assert got["banner"] == want["banner"]
    assert got["banner_info"] == want["banner_info"]


def test_the_golden_vault_trips_the_findings_it_was_built_for(feature_vault: Path) -> None:
    """Guards the differential test itself: a fixture that silently stopped tripping
    a finding would let that finding's code path change unnoticed."""
    codes = {f["code"] for f in json.loads(GOLDEN.read_text(encoding="utf-8"))["findings"]}
    for code in ("SYNC_CONFLICTS", "MALFORMED_FRONTMATTER", "BUNDLE_SATURATED",
                 "SUBAGENT_BUNDLE_SATURATED", "PRELOAD_OVERFLOW", "OVERSIZED_MEMORIES",
                 "NESTED_FRONTMATTER", "WEAK_DESCRIPTIONS", "OVERSIZED_PINNED",
                 "STUB_SHADOWED_OVERVIEW", "STUB_ONLY_PROJECTS", "OVERVIEW_STUB",
                 "STALE_CHECKPOINT", "SAVE_GAP", "PROMISE_GAP", "INDEX_MISSING"):
        assert code in codes, f"the golden vault no longer trips {code}"
    assert "CHECK_FAILED" not in codes


def test_each_memory_file_is_read_once_per_run(
    feature_vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pins the F42-83 win: one `check()` reads each file at most once *from doctor's
    own code*, and parses its frontmatter at most once there.

    Reads made inside vault.* (the bundle assembly, `is_overview_stub`) are not
    counted: those functions stay the single definition of what they compute. A
    check that goes back to `p.read_text()` itself is caught twice over: the file is
    then read twice from doctor, and from somewhere other than `doctor._read_text`.
    """
    import pathlib

    import yaml

    reads: dict[str, int] = {}
    stray: list[str] = []
    parses = 0

    def from_doctor(depth: int = 2):
        frame = sys._getframe(depth)
        return frame if frame.f_globals.get("__name__") == doctor.__name__ else None

    real_read_text = pathlib.Path.read_text
    real_read_bytes = pathlib.Path.read_bytes
    real_open = pathlib.Path.open
    real_safe_load = yaml.safe_load

    def counted(real, name):
        def wrapper(self, *a, **k):
            frame = from_doctor()
            if frame is not None:
                key = str(self)
                reads[key] = reads.get(key, 0) + 1
                if frame.f_code.co_name != "_read_text":
                    stray.append(f"{frame.f_code.co_name}: {name}({self.name})")
            return real(self, *a, **k)
        return wrapper

    def counted_load(stream):
        nonlocal parses
        if from_doctor() is not None:
            parses += 1
        return real_safe_load(stream)

    monkeypatch.setattr(pathlib.Path, "read_text", counted(real_read_text, "read_text"))
    monkeypatch.setattr(pathlib.Path, "read_bytes", counted(real_read_bytes, "read_bytes"))
    monkeypatch.setattr(pathlib.Path, "open", counted(real_open, "open"))
    monkeypatch.setattr(yaml, "safe_load", counted_load)

    doctor.check("Alpha", None)

    memory_reads = {p: n for p, n in reads.items() if p.endswith(".md") and "activity" not in p}
    assert len(memory_reads) > 100, "the counter saw almost nothing; is it still wired?"
    twice = {p: n for p, n in memory_reads.items() if n > 1}
    assert not twice, f"doctor read these files more than once in one run: {twice}"
    stray = [s for s in stray if "activity.md" not in s]  # the gap checks' tail read
    assert not stray, f"a check read a file directly instead of through the run cache: {stray}"
    assert 0 < parses <= len(memory_reads), (
        f"doctor's own code parsed frontmatter {parses} times for {len(memory_reads)} files"
    )


def test_consecutive_runs_see_the_vault_as_it_is_now(vault_dir: Path) -> None:
    """Nothing may survive between check() calls: tests and a long-lived MCP server
    call it repeatedly while the vault changes under them."""
    note = _write(vault_dir / "feedback" / "rule.md", "No frontmatter yet.\n")

    first = {f["code"] for f in doctor.check()}
    assert "MALFORMED_FRONTMATTER" in first
    assert "SYNC_CONFLICTS" not in first

    memory(note, "rule", "feedback", "Now it has a valid block.",
           description="A rule with a block.")
    _write(vault_dir / "feedback" / "rule (conflict).md",
           "---\nname: rule\ndescription: A copy.\ntype: feedback\n---\n\nCopy.\n")
    big = vault_dir / "feedback" / "big.md"
    memory(big, "big", "feedback", "Short.", description="Short.")
    assert "OVERSIZED_MEMORIES" not in {f["code"] for f in doctor.check()}
    memory(big, "big", "feedback", "Long. " + "word " * 600, description="Long.")

    second = {f["code"] for f in doctor.check()}
    assert "MALFORMED_FRONTMATTER" not in second
    assert "SYNC_CONFLICTS" in second
    assert "OVERSIZED_MEMORIES" in second


def test_a_cached_read_error_is_handled_as_each_check_handled_it(vault_dir: Path) -> None:
    """One non-UTF-8 note: the frontmatter check reports it, the size and
    description checks skip it, exactly as when each read the file itself."""
    p = vault_dir / "feedback" / "cp1252.md"
    p.write_bytes(b"---\nname: c\ndescription: caf\xe9.\ntype: feedback\n---\n\n"
                  + b"caf\xe9 " * 600 + b"\n")
    cache = doctor._RunCache()
    fm = doctor._check_frontmatter(vault_dir, cache)
    assert fm[0].code == "MALFORMED_FRONTMATTER" and "not valid UTF-8" in fm[0].message
    assert [f.code for f in doctor._check_memory_sizes(vault_dir, cache)] == ["MEMORY_SIZES_OK"]
    assert "CHECK_FAILED" not in {f.code for f in doctor._check_descriptions(vault_dir, cache)}
    with pytest.raises(ValueError):
        cache.text(p)
