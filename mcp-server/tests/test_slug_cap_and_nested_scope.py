"""F42-79, the vault.py part: slug length, and scope read from every frontmatter block.

Slugs: an 800-char title raised ENAMETOOLONG out of `save_memory`. The cap is
`SLUG_MAX_BYTES` (200), not the 80 first proposed: real memories already carry slugs
of 80-101 chars, and a cap under them would make a re-save miss its own file and fork
a near-duplicate. So a slug that fits is byte-identical to before; one that does not
keeps a prefix plus a hash of the whole slug.

Scope: `preload_mode` and the scope check in `collect_preload_candidates` read only
the outer block, while the legacy doubled-frontmatter files carry `preload: full`,
`machines:` and `projects:` in the inner one.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from brain_mcp import vault

# A real-vault title shape: 101-char slug, saved long before the cap existed.
TITLE_101 = ("Joe's direction: the code is the memory, why comments in code; "
             "Brain for what has no code, and what is it")
PINNED = {
    "Git discipline": "git-discipline",
    "Café notes": "cafe-notes",
    "  Leading and trailing  ": "leading-and-trailing",
    TITLE_101: ("joe-s-direction-the-code-is-the-memory-why-comments-in-code-"
                "brain-for-what-has-no-code-and-what-is-it"),
}


@pytest.mark.parametrize("title", sorted(PINNED))
def test_slugs_under_the_cap_are_unchanged(title: str):
    assert vault.slugify(title) == PINNED[title]


def test_the_101_char_pin_really_is_that_long():
    assert len(PINNED[TITLE_101]) == 101


def test_a_slug_exactly_at_the_cap_is_unchanged():
    title = "a" * vault.SLUG_MAX_BYTES
    assert vault.slugify(title) == title


def test_long_slugs_are_capped_with_a_hash_of_the_whole_slug():
    slug = vault.slugify("word " * 160)
    assert len(slug.encode("utf-8")) <= vault.SLUG_MAX_BYTES
    assert slug == vault.slugify("word " * 160), "deterministic"
    assert "--" not in slug


def test_an_800_char_title_saves_and_resaves_to_the_same_file(vault_dir: Path):
    title = "An extremely long memory title " + "x" * 770
    first = vault.save_memory("user", title, "First body.")
    assert first.path.exists()
    # Room for `_atomic_write`'s temp suffix under a 255-byte name limit.
    assert len(first.path.name.encode("utf-8")) + 26 <= 255
    again = vault.save_memory("user", title, "Second body.")
    assert again.path == first.path and again.overwrote
    assert len(list((vault_dir / "user").glob("*.md"))) == 1


def test_long_titles_differing_only_past_the_cut_get_different_files(vault_dir: Path):
    stem = "y" * 400
    a = vault.save_memory("user", stem + " alpha", "A.")
    b = vault.save_memory("user", stem + " bravo", "B.")
    assert a.path != b.path
    assert a.path.read_text(encoding="utf-8").rstrip().endswith("A.")
    assert b.path.read_text(encoding="utf-8").rstrip().endswith("B.")


def test_non_ascii_fallback_slug_is_unchanged():
    assert vault.slugify("Проект").startswith(f"{vault.SLUG_FALLBACK}-")
    assert len(vault.slugify("Проект")) == len(vault.SLUG_FALLBACK) + 1 + vault.SLUG_HASH_CHARS


# ---------------------------------------------------------------- doubled blocks

def _doubled(inner_extra: str, body: str) -> str:
    return (
        "---\nname: outer\ndescription: outer description\ntype: {t}\nmachine: old-box\n---\n\n"
        "---\nname: inner\ndescription: The inner block's description.\n" + inner_extra +
        "---\n\n" + body + "\n"
    )


def _bundle_paths(project: str | None = None) -> tuple[set[str], set[str]]:
    b = vault.session_start_bundle(project, budget_kb=512)
    loaded = {Path(i["path"]).name for s in b["sections"] for i in s["items"]}
    scoped = {Path(i["path"]).name for i in b.get("scoped_out_items", [])}
    return loaded, scoped


def test_preload_full_in_the_inner_block_loads_whole(vault_dir: Path):
    text = _doubled("preload: full\n", "First sentence. " + "More body. " * 30).replace("{t}", "user")
    assert vault.preload_mode(text, "user", "x.md") == "full"
    (vault_dir / "user" / "x.md").write_text(text, encoding="utf-8")
    b = vault.session_start_bundle(None, budget_kb=512)
    item = next(i for s in b["sections"] for i in s["items"] if i["path"].endswith("x.md"))
    assert item["content"].count("More body.") == 30, "loaded whole, not as a summary"


def test_machines_in_the_inner_block_scope_the_preload(vault_dir: Path):
    text = _doubled("machines: [some-other-box]\n", "Rule for elsewhere.").replace("{t}", "feedback")
    (vault_dir / "feedback" / "elsewhere.md").write_text(text, encoding="utf-8")
    loaded, scoped = _bundle_paths()
    assert "elsewhere.md" not in loaded
    assert "elsewhere.md" in scoped


def test_projects_in_the_inner_block_scope_the_preload(vault_dir: Path):
    text = _doubled("projects: ['rev-*']\n", "Rule for RE repos.").replace("{t}", "feedback")
    (vault_dir / "feedback" / "re-only.md").write_text(text, encoding="utf-8")
    loaded, scoped = _bundle_paths("Ai-Brain")
    assert "re-only.md" not in loaded and "re-only.md" in scoped
    loaded, scoped = _bundle_paths("rev-thing")
    assert "re-only.md" in loaded and "re-only.md" not in scoped


def test_single_block_scope_is_unchanged(vault_dir: Path):
    (vault_dir / "feedback" / "one.md").write_text(
        "---\nname: one\ntype: feedback\nmachines: [some-other-box]\n---\n\nRule.\n",
        encoding="utf-8")
    (vault_dir / "feedback" / "two.md").write_text(
        "---\nname: two\ntype: feedback\n---\n\nRule two.\n", encoding="utf-8")
    loaded, scoped = _bundle_paths()
    assert scoped == {"one.md"} and "two.md" in loaded
