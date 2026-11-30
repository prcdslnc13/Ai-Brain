#!/usr/bin/env python3
"""Antigravity CLI SessionStart hook: preload the Brain bundle as injected steps.

The agy counterpart of hooks/session_start.py, and the same jobs in the same
order: the project from the payload's `cwd`, the overview stub, the doctor's
health banner, the background reindex, the bundle. Output is
`{"injectSteps": [{"systemMessage": {"systemMessage": <part>}}, ...]}`.

Why several steps. agy cuts each injected system message at about 49 KB
(measured: 49,309 bytes recorded including its own wrapper and truncation
notice), and each `injectSteps` entry gets its own cap. So the bundle is split
with `brain_prep.render_parts`, every part at most PART_MAX_BYTES **UTF-8
bytes** of final text. `render_parts` measures in characters (it is sized for
Claude Code's 10,000-char cap), and a non-ASCII vault can take up to four bytes
per character, so the byte cap is enforced here by re-rendering with a smaller
character cap until every part fits; 10,000 chars is the floor, and it cannot
exceed 40,000 bytes.

One process renders every part, so the Claude-side concern that separate part
processes must pack identical boundaries does not apply here. The trust fence
does: every part carries its own notice and its own BEGIN/END pair, exactly as
the Claude parts do, because `render_parts` renders them that way.
"""

from __future__ import annotations

import re
import sys

import _agy
from _agy import inject, log, project_of, str_field

# Under agy's ~49 KB per-message cut with room for its wrapper.
PART_MAX_BYTES = 40_000
# Enough parts that the default 72 KB budget never overflows into the
# "Saved but not loaded" catalogue on part count alone. A bundle that does is
# still catalogued by name on the last part, as for Claude Code.
MAX_PARTS = 8
_RENDER_ATTEMPTS = 16
# Step by which the character cap shrinks while looking for a packing in which
# the catalogue fits on the last part without evicting items (see below).
_EVICTION_STEP = 0.93

_HEADING_RE = re.compile(r"^### (.+)$", re.M)


def _byte_len(text: str) -> int:
    return len(text.encode("utf-8", errors="surrogatepass"))


def _evicted(bundle: dict, docs: list[str]) -> int:
    """Bundle items that are in no part (render_parts catalogued them by name)."""
    delivered: set[str] = set()
    for d in docs:
        delivered.update(_HEADING_RE.findall(d))
    paths = [item.get("path") for s in bundle.get("sections") or [] for item in s.get("items") or []]
    return sum(1 for p in paths if p not in delivered)


def _clip_bytes(text: str, max_bytes: int = PART_MAX_BYTES) -> str:
    """A banner-only message cut to the byte cap (a banner holds no fence to break)."""
    if _byte_len(text) <= max_bytes:
        return text
    tail = "\n- … (more findings; run `brain doctor`)"
    room = max_bytes - _byte_len(tail)
    return text.encode("utf-8", errors="surrogatepass")[:room].decode("utf-8", errors="ignore") + tail


def render_byte_capped(bundle: dict, banner: str, render_parts,
                       max_bytes: int = PART_MAX_BYTES, parts: int = MAX_PARTS) -> list[str]:
    """`render_parts` output with every part at most `max_bytes` UTF-8 bytes.

    Starts at a character cap equal to the byte cap (exact for ASCII) and
    shrinks it by the worst part's bytes-per-char ratio until everything fits.
    `max_bytes // 4` characters can never exceed `max_bytes` bytes, so that is
    the floor; a part still over the cap there (only possible if render_parts
    overshot its own cap) is dropped rather than sent to be cut mid-fence by agy.

    One more condition. `render_parts` puts the "Saved but not loaded"
    catalogue on the last part it filled, and when that part is already full
    it evicts the part's trailing items into the catalogue rather than opening
    another part, even with parts to spare (for Claude Code all
    PRELOAD_PARTS are normally full, so it rarely shows there). With a byte
    budget the vault overflows, that cost a measured 8 of 36 items here. The
    last part's fill depends on the cap, so the cap is stepped down until a
    packing delivers every item (or uses every part); failing that, the
    packing that evicted fewest wins. Rendering is milliseconds; one process
    renders every part, so trying several caps costs nothing in consistency.
    """
    floor = max(200, max_bytes // 4)
    cap = max_bytes
    best: list[str] | None = None
    best_evicted = None
    for _ in range(_RENDER_ATTEMPTS):
        docs = render_parts(bundle, parts=parts, cap_chars=cap, banner=banner)
        worst = max((_byte_len(d) for d in docs), default=0)
        if worst > max_bytes:
            if cap <= floor:
                break
            cap = max(floor, int(cap * max_bytes / worst) - 64)
            continue
        evicted = _evicted(bundle, docs)
        if evicted == 0 or len(docs) >= parts:
            return docs
        if best_evicted is None or evicted < best_evicted:
            best, best_evicted = docs, evicted
        if cap <= floor:
            break
        cap = max(floor, int(cap * _EVICTION_STEP))
    if best is not None:
        return best
    docs = render_parts(bundle, parts=parts, cap_chars=floor, banner=banner)
    kept = [d for d in docs if _byte_len(d) <= max_bytes]
    if len(kept) != len(docs):
        log(f"dropped {len(docs) - len(kept)} preload part(s) over {max_bytes} bytes")
    return kept


def build(payload: dict) -> dict:
    cwd = str_field(payload, "cwd")
    from _common import FATAL_VAULT_CODES, doctor_failure_banner, import_failure_banner

    # Import failure is its own failure: nothing downstream can run, so say so
    # and stop -- the same banner the Claude hook shows.
    try:
        from brain_mcp import doctor, vault
        from brain_mcp.brain_prep import render_parts
    except Exception as e:
        log(f"session_start import: {e}")
        return inject([import_failure_banner("brain_mcp", e)])

    project = project_of(cwd)
    if project:
        try:
            vault.ensure_project_overview_stub(project, cwd)
        except Exception as e:
            log(f"session_start stub: {e}")

    banner = ""
    bundle_cache: dict = {}
    try:
        findings = doctor.check(project, cwd, bundle_cache=bundle_cache)
        banner = doctor.render_banner(findings, min_severity="warn")
        vault_error = any(
            f.get("severity") == "error" and f.get("code") in FATAL_VAULT_CODES
            for f in findings
        )
    except Exception as e:
        log(f"session_start doctor: {e}")
        banner = doctor_failure_banner(e)
        vault_error = False
    if vault_error:
        return inject([_clip_bytes(banner)])

    # Detached catch-up of the vector index, as the Claude hook does;
    # BRAIN_AUTO_REINDEX=0 / BRAIN_EMBED=0 disable it inside embed.
    try:
        from brain_mcp import embed
        embed.spawn_background_reindex(min_backlog=embed.EmbedIndex.SYNC_CHUNK)
    except Exception as e:
        log(f"session_start reindex: {e}")

    try:
        bundle = bundle_cache.get("session") or vault.session_start_bundle(project)
    except Exception as e:
        log(f"session_start bundle: {e}")
        return inject([_clip_bytes(banner or import_failure_banner("vault bundle", e))])

    try:
        parts = render_byte_capped(bundle, banner, render_parts)
    except Exception as e:
        log(f"session_start render: {e}")
        parts = [_clip_bytes(banner)] if banner else []
    return inject(parts)


if __name__ == "__main__":
    _agy.run(build)
    sys.exit(0)
