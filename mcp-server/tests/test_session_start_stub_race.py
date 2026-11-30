"""Every SessionStart part packs the same bundle, even on a project's first session (F42-71).

The PRELOAD_PARTS hook processes start together and each builds its own bundle. Only
part 1 used to write the overview stub, and an existing overview is a pinned item
that shifts every packing boundary, so in a project with no overview the parts that
read before part 1's write landed packed a different bundle from part 1: an item at
a boundary was delivered by two parts, or by none and catalogued by none.

Now every part writes the (deterministic) stub before reading; only part 1 indexes
it. The invariant: whatever order the parts run in, what they deliver plus what they
catalogue is exactly what one process rendering the final bundle would deliver,
nothing dropped and nothing duplicated. A session_id-keyed cache was rejected (ids
are reused across compact/resume; parts would wait on part 1 inside the hook budget).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from brain_mcp import brain_prep, vault

from test_preload_parts import _catalogue_names, _paths_in, _run_hook, fat_vault  # noqa: F401

N = vault.PRELOAD_PARTS
ORDERS = {
    "part-1-last": list(range(2, N + 1)) + [1],
    "reversed": list(range(N, 0, -1)),
    "in-order": list(range(1, N + 1)),
}


def _overview(root: Path) -> Path:
    return root / "projects" / "Proj" / "overview.md"


def _run_parts(order, monkeypatch, capsys, cwd: str) -> dict[int, str]:
    out = {}
    for i in order:
        ctx = _run_hook(monkeypatch, capsys, "session_start",
                        ["--part", str(i), "--parts", str(N)], cwd)
        if ctx is not None:
            out[i] = ctx
    return out


@pytest.mark.parametrize("order", sorted(ORDERS))
def test_parts_agree_whatever_order_they_run_in(
    fat_vault: Path, tmp_path: Path, monkeypatch, capsys, order: str
):
    _overview(fat_vault).unlink()
    emitted = _run_parts(ORDERS[order], monkeypatch, capsys, str(tmp_path / "Proj"))

    assert vault.is_overview_stub(_overview(fat_vault)), "some part wrote the stub"
    reference = brain_prep.render_parts(vault.session_start_bundle("Proj"), parts=N)
    want_paths = set().union(*(_paths_in(p) for p in reference))
    want_catalogue = set(_catalogue_names(reference[-1])) if reference else set()

    delivered: list[str] = []
    catalogue: set[str] = set()
    for ctx in emitted.values():
        delivered += sorted(_paths_in(ctx))
        catalogue |= set(_catalogue_names(ctx))
    dupes = {p for p in delivered if delivered.count(p) > 1}
    assert not dupes, f"delivered by more than one part: {dupes}"
    assert set(delivered) == want_paths, (
        f"missing {want_paths - set(delivered)}; extra {set(delivered) - want_paths}")
    assert catalogue == want_catalogue
    assert any("overview" in p for p in delivered), "the stub itself was delivered"


def test_only_part_one_indexes_the_stub(fat_vault: Path, tmp_path: Path, monkeypatch, capsys):
    _overview(fat_vault).unlink()
    upserts: list[Path] = []
    monkeypatch.setattr(vault, "_try_embed_upsert", lambda p: upserts.append(Path(p)))
    _run_parts([1], monkeypatch, capsys, str(tmp_path / "Proj"))
    assert upserts == [_overview(fat_vault)]
    _overview(fat_vault).unlink()
    upserts.clear()
    _run_parts(range(2, N + 1), monkeypatch, capsys, str(tmp_path / "Proj"))
    assert upserts == [] and _overview(fat_vault).exists()
    # The usual race: another part wrote the stub first. Part 1 still indexes it.
    _run_parts([1], monkeypatch, capsys, str(tmp_path / "Proj"))
    assert upserts == [_overview(fat_vault)]


def test_part_one_indexes_a_stub_only_when_the_index_lacks_it(
        fat_vault: Path, tmp_path: Path, monkeypatch, capsys):
    """Never a real overview; and not again once the index holds the stub at its
    current mtime, so a lingering stub does not load the model every session."""
    upserts: list[Path] = []
    monkeypatch.setattr(vault, "_try_embed_upsert", lambda p: upserts.append(Path(p)))
    _run_parts([1], monkeypatch, capsys, str(tmp_path / "Proj"))
    assert upserts == [], "a real overview is never indexed by the hook"

    _overview(fat_vault).unlink()
    vault.write_project_overview_stub("Proj", str(tmp_path / "Proj"))
    monkeypatch.setattr(vault, "_indexed_at_current_mtime", lambda p: True)
    _run_parts([1], monkeypatch, capsys, str(tmp_path / "Proj"))
    assert upserts == []


def test_no_part_overwrites_an_existing_overview(fat_vault: Path, tmp_path: Path,
                                                monkeypatch, capsys):
    real = _overview(fat_vault)
    before = real.read_bytes()
    _run_parts(ORDERS["part-1-last"], monkeypatch, capsys, str(tmp_path / "Proj"))
    assert real.read_bytes() == before
    assert vault.write_project_overview_stub("Proj", str(tmp_path / "Proj")) is None
    assert vault.ensure_project_overview_stub("Proj", str(tmp_path / "Proj")) is None
    assert real.read_bytes() == before


def test_the_stub_write_is_deterministic(vault_dir: Path, tmp_path: Path):
    """Concurrent parts may each write it; identical bytes make that harmless."""
    cwd = tmp_path / "Proj"
    cwd.mkdir()
    (cwd / "README.md").write_text("# Proj\n", encoding="utf-8")
    first = vault.write_project_overview_stub("Proj", str(cwd))
    data = first.read_bytes()
    first.unlink()
    assert vault.write_project_overview_stub("Proj", str(cwd)).read_bytes() == data
