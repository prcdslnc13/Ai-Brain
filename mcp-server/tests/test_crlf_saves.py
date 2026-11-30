"""CRLF caller content is merged, not double-wrapped, and lands LF-only (F42-74).

`_CLOSING_FENCE_RE` was `^---[ \\t]*$`: under re.MULTILINE `$` matches before `\\n`,
not before `\\r\\n`, so a Windows client's `---\\r\\n` never closed the block.
`_split_caller_frontmatter` returned None and `save_memory` wrapped the caller's
frontmatter inside a new one, as a body, CRs included: `newline="\\n"` only governs
the LFs Python writes itself. The fix normalises line endings where caller content
enters the save path (`vault._lf`) and makes the regex tolerate `\\r` as well.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from brain_mcp import vault

CALLER = (
    "---\r\n"
    "description: the caller's own description\r\n"
    "extra: kept\r\n"
    "---\r\n"
    "\r\n"
    "Body line one.\r\n"
    "Body line two.\r\n"
)


def _blocks(text: str) -> int:
    count = 0
    rest = text
    while vault._split_caller_frontmatter(rest) is not None:
        count += 1
        rest = vault._split_caller_frontmatter(rest)[1].lstrip("\n")
    return count


def _assert_one_merged_lf_file(path: Path) -> None:
    raw = path.read_bytes()
    assert b"\r" not in raw, raw
    text = raw.decode("utf-8")
    assert _blocks(text) == 1, text
    fm, body = vault.peel_frontmatter(text)
    assert fm["description"] == "the caller's own description"
    assert fm["extra"] == "kept"
    assert fm["type"] == "feedback"
    assert body.strip() == "Body line one.\nBody line two."


@pytest.mark.parametrize("content", [CALLER, CALLER.replace("\r\n", "\r")],
                         ids=["crlf", "lone-cr"])
def test_save_memory_merges_crlf_frontmatter_and_writes_lf(vault_dir: Path, content: str):
    res = vault.save_memory("feedback", "crlf rule", content)
    _assert_one_merged_lf_file(res.path)


def test_the_closing_fence_regex_tolerates_a_cr(vault_dir: Path):
    """The belt: even un-normalised text splits (peel/preload read files as is)."""
    split = vault._split_caller_frontmatter("---\r\nname: x\r\n---\r\nbody\r\n")
    assert split is not None and split[0] == {"name": "x"}


def test_a_crlf_resave_of_lf_content_is_a_no_op(vault_dir: Path):
    first = vault.save_memory("feedback", "same rule", CALLER.replace("\r\n", "\n"))
    again = vault.save_memory("feedback", "same rule", CALLER)
    assert again.path == first.path
    assert again.unchanged, "the same text with different line endings is the same memory"


@pytest.mark.parametrize("summary", [
    "Did a thing.\r\nThen another.\r\n",
    "---\r\nname: cp\r\ntype: session\r\n---\r\nDid a thing.\r\n",
], ids=["plain", "with-frontmatter"])
def test_checkpoints_land_lf_only(vault_dir: Path, summary: str):
    path = vault.write_checkpoint("Proj", summary)
    raw = path.read_bytes()
    assert b"\r" not in raw
    assert _blocks(raw.decode("utf-8")) == 1


def test_the_mcp_save_tool_path_is_normalised_too(vault_dir: Path):
    from brain_mcp import server

    asyncio.run(server.call_tool("brain_save", {
        "type": "feedback", "name": "mcp crlf rule", "content": CALLER,
    }))
    _assert_one_merged_lf_file(vault_dir / "feedback" / "mcp-crlf-rule.md")
