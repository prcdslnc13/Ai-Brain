"""`_MATRIX_CACHE` hardening (F42-72): scoped to one index, and one bad row costs
one row.

The cache key was `(project, row count, max mtime, vector epoch)`. Two indexes with
the same shape — two vaults used in one process — produced the same key, and the
second was served the first's matrix and paths. And `np.vstack` raised on a single
BLOB of the wrong length, so one malformed row turned vector search off for every
recall until it was rewritten, with nothing said about why.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from brain_mcp import embed


def _unit(i: int) -> list[float]:
    v = [0.0] * embed.EMBED_DIM
    v[i] = 1.0
    return v


def _seed(rows: list[tuple[str, bytes]]) -> None:
    """Write rows straight into the current vault's index (no embedder)."""
    conn = embed._connect()
    try:
        conn.executemany(
            "INSERT INTO embeddings(path, mtime, vector) VALUES (?, 1.0, ?)", rows
        )
        conn.commit()
    finally:
        conn.close()


def _other_vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "vault-b"
    brain = root / "Brain"
    (brain / "user").mkdir(parents=True)
    monkeypatch.setenv("BRAIN_VAULT", str(root))
    return brain


def test_two_indexes_of_the_same_shape_do_not_share_a_cache_entry(
    vault_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed([("user/a.md", embed._vec_to_blob(_unit(0)))])
    paths_a, mat_a = embed.EmbedIndex._normalized_matrix(None)
    assert paths_a == [str(vault_dir.resolve() / "user" / "a.md")]

    brain_b = _other_vault(tmp_path, monkeypatch)
    _seed([("user/a.md", embed._vec_to_blob(_unit(1)))])
    paths_b, mat_b = embed.EmbedIndex._normalized_matrix(None)

    assert paths_b == [str(brain_b.resolve() / "user" / "a.md")], (
        "vault B was served vault A's cached paths"
    )
    assert mat_b[0][1] == pytest.approx(1.0), "vault B was served vault A's cached vectors"
    assert embed._MATRIX_CACHE["key"][0] == str(embed._index_path())


class _Stub:
    def embed_one(self, text):
        return _unit(0)

    def embed_many(self, texts):
        return [_unit(0) for _ in texts]


def test_a_malformed_vector_row_is_skipped_and_reported(
    vault_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(embed, "_EMBEDDER", _Stub())
    _seed([
        ("user/best.md", embed._vec_to_blob(_unit(0))),
        ("user/short.md", b"\x00" * 16),
        ("user/other.md", embed._vec_to_blob(_unit(1))),
        ("user/long.md", embed._vec_to_blob(_unit(0) + [0.0])),
    ])

    hits = embed.EmbedIndex.query("anything", top_k=10)

    names = [Path(p).name for p, _ in hits]
    assert names == ["best.md", "other.md"], "the well-formed rows must still rank"
    assert hits[0][1] == pytest.approx(1.0)
    assert "skipped 2 index row(s) with a malformed vector" in capsys.readouterr().err
    assert embed.EmbedIndex.malformed_vector_rows() == 2


def test_malformed_vector_rows_is_zero_for_a_clean_or_missing_index(vault_dir: Path) -> None:
    assert embed.EmbedIndex.malformed_vector_rows() == 0  # no index file yet
    _seed([("user/a.md", embed._vec_to_blob(_unit(0)))])
    assert embed.EmbedIndex.malformed_vector_rows() == 0


def test_the_cache_is_read_and_written_under_its_lock(
    vault_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every touch of `_MATRIX_CACHE` happens with `_MATRIX_LOCK` held, so a
    (paths, mat) pair is never observed half-updated."""
    _seed([("user/a.md", embed._vec_to_blob(_unit(0)))])

    class Guarded(dict):
        def __getitem__(self, k):
            assert embed._MATRIX_LOCK.locked(), f"_MATRIX_CACHE[{k!r}] read without the lock"
            return super().__getitem__(k)

        def update(self, *a, **k):
            assert embed._MATRIX_LOCK.locked(), "_MATRIX_CACHE written without the lock"
            return super().update(*a, **k)

    monkeypatch.setattr(embed, "_MATRIX_CACHE", Guarded(key=None, paths=None, mat=None))
    first = embed.EmbedIndex._normalized_matrix(None)
    second = embed.EmbedIndex._normalized_matrix(None)
    assert second[1] is first[1], "the second call should be a cache hit"
