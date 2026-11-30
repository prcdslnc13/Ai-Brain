"""One bad file costs one entry, never a whole read surface (F42-73).

`Memory.from_text` called `.get` on whatever the frontmatter parsed to, so a block
that is a YAML list, a number or a bare string raised AttributeError; `list_memories`
had no guard at all around `Memory.from_file`, so a non-UTF-8 note or a file that
vanished between the walk and the read took `brain list` down; `search_memories`
caught `(OSError, ValueError)`, which AttributeError is not; and doctor's
`_check_memory_sizes` caught only OSError, so one cp1252 note skipped the size check
for the whole vault.

The invariant: a vault holding one file of every bad kind next to good ones, read
through every surface. Each surface completes, and still returns the good files.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from brain_mcp import doctor, vault

from conftest import memory

TOKEN = "zanzibar"

BAD_TEXT = {
    "list-fm": f"---\n- one\n- two\n---\n{TOKEN} list frontmatter\n",
    "int-fm": f"---\n42\n---\n{TOKEN} int frontmatter\n",
    "str-fm": f"---\njust a string\n---\n{TOKEN} string frontmatter\n",
}
BAD_BYTES = {
    "not-utf8": b"---\nname: cp\ntype: user\n---\n" + TOKEN.encode() + b" caf\xe9 \xff\xfe\n",
}


@pytest.fixture
def bad_vault(vault_dir: Path) -> dict:
    good = {
        memory(vault_dir / "user" / "good-user.md", "good user", "user",
               f"Good user fact about {TOKEN}."),
        memory(vault_dir / "feedback" / "good-rule.md", "good rule", "feedback",
               f"Good rule about {TOKEN}."),
        memory(vault_dir / "references" / "good-ref.md", "good ref", "reference",
               f"Good reference about {TOKEN}."),
    }
    for sub in ("user", "feedback", "references"):
        for stem, text in BAD_TEXT.items():
            (vault_dir / sub / f"{stem}.md").write_text(text, encoding="utf-8")
        for stem, data in BAD_BYTES.items():
            (vault_dir / sub / f"{stem}.md").write_bytes(data)
        # A file that is listed but gone by the time it is read: a dangling symlink
        # is what a walk sees when a sync delete lands between listing and reading.
        try:
            os.symlink(vault_dir / sub / "deleted-target.md", vault_dir / sub / "vanished.md")
        except (OSError, NotImplementedError):  # pragma: no cover - Windows without privilege
            pass
    return {"root": vault_dir, "good": good}


def _good_names(paths) -> set[str]:
    return {Path(p).name for p in paths}


def test_non_mapping_frontmatter_keeps_the_defaults():
    for stem, text in BAD_TEXT.items():
        m = vault.Memory.from_text(Path(f"/v/Brain/user/{stem}.md"), text)
        assert m.name == stem
        assert m.type == "unknown"
        assert m.description == ""
        assert TOKEN in m.body


def _surface_list(root: Path) -> set[str]:
    return {m.path.name for m in vault.list_memories()} | {
        m.path.name for t in ("user", "feedback", "reference") for m in vault.list_memories(t)
    }


def _surface_search(root: Path) -> set[str]:
    return {m.path.name for m in vault.search_memories(TOKEN)}


def _surface_bundle(root: Path) -> set[str]:
    bundle = vault.session_start_bundle(None, budget_kb=512)
    return {Path(i["path"]).name for s in bundle["sections"] for i in s["items"]}


def _surface_doctor(root: Path) -> set[str]:
    findings = doctor.check(None)
    failed = [f for f in findings if f.get("code") == "CHECK_FAILED"]
    assert not failed, failed
    codes = {f["code"] for f in findings}
    assert any(c.startswith("MEMORY_") for c in codes), codes
    # doctor reports files, it does not list memories; the good ones are "returned"
    # in the sense that nothing about them is reported as broken.
    bad_named = " ".join(f.get("message", "") for f in findings)
    return {n for n in ("good-user.md", "good-rule.md", "good-ref.md") if n not in bad_named}


SURFACES = {
    "list_memories": _surface_list,
    "search_memories": _surface_search,
    "session_bundle": _surface_bundle,
    "doctor_check": _surface_doctor,
}


@pytest.mark.parametrize("surface", sorted(SURFACES))
def test_every_read_surface_survives_every_bad_file(bad_vault: dict, surface: str):
    names = SURFACES[surface](bad_vault["root"])
    assert _good_names(bad_vault["good"]) <= names, (surface, names)


def test_doctor_still_sizes_the_vault_past_a_non_utf8_note(vault_dir: Path):
    """The size check used to raise on the cp1252 note and size nothing at all."""
    (vault_dir / "feedback" / "a-not-utf8.md").write_bytes(b"---\ntype: feedback\n---\n\xff\n")
    memory(vault_dir / "feedback" / "z-huge.md", "huge", "feedback",
           "Rule. " + ("Detail that is all rule text. " * 400))
    findings = doctor._check_memory_sizes(vault_dir)
    assert [f.code for f in findings] != ["MEMORY_SIZES_OK"], "the oversized rule went unsized"
    assert "z-huge.md" in " ".join(f.message for f in findings)
