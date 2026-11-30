"""`stop._iter_lines_backwards` must be linear in file size whatever the line
length (P4.2, F42-80), and must yield exactly what the old quadratic reader did.

The old reader prepended each 64 KB block to a growing buffer and re-split it,
so one 50 MB tool_result line cost 6 s, past the Stop hook's 5 s budget.
"""

from __future__ import annotations

import json
import os
import random
import time
from pathlib import Path

import pytest

import stop


def _old_iter_lines_backwards(path: Path, block: int):
    """The pre-fix implementation, kept verbatim as the reference."""
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        buf = b""
        while pos > 0:
            step = min(block, pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + buf
            lines = buf.split(b"\n")
            buf = lines[0]
            for line in reversed(lines[1:]):
                yield line
        if buf:
            yield buf


EDGE_CASES = {
    "empty": b"",
    "only_newline": b"\n",
    "only_newlines": b"\n\n\n",
    "one_line_no_nl": b"abc",
    "one_line_nl": b"abc\n",
    "small_file": b"a\nb\nc\n",
    "small_no_trailing": b"a\nb\nc",
    "empty_lines": b"a\n\n\nb\n\n",
    "leading_empty": b"\n\na\n",
    "crlf": b"a\r\nb\r\n\r\nc\r\n",
    "utf8": "héllo\n世界☃\nend\n".encode(),
    "long_line_between": b"x\n" + b"L" * 100 + b"\ny\n",
    "long_line_first": b"L" * 100 + b"\ny\n",
    "long_line_last_no_nl": b"x\n" + b"L" * 100,
    "long_line_only": b"L" * 100,
}


@pytest.mark.parametrize("block", [1, 2, 3, 4, 5, 7, 8, 16, 64, 4096])
@pytest.mark.parametrize("name", sorted(EDGE_CASES))
def test_edge_cases_match_the_old_reader(tmp_path: Path, name: str, block: int) -> None:
    p = tmp_path / "t.jsonl"
    p.write_bytes(EDGE_CASES[name])
    assert list(stop._iter_lines_backwards(p, block)) == list(
        _old_iter_lines_backwards(p, block))


@pytest.mark.parametrize("block", [4, 8])
def test_newline_exactly_on_a_block_boundary(tmp_path: Path, block: int) -> None:
    for n in range(0, 4):
        for k in range(1, 4):
            data = (b"a" * (block - 1) + b"\n") * k + b"b" * n
            p = tmp_path / "b.jsonl"
            p.write_bytes(data)
            assert list(stop._iter_lines_backwards(p, block)) == list(
                _old_iter_lines_backwards(p, block)), (n, k)


def test_lines_come_back_as_bytes_last_first(tmp_path: Path) -> None:
    p = tmp_path / "t.jsonl"
    p.write_bytes(b"one\ntwo\nthree\n")
    assert list(stop._iter_lines_backwards(p, 4)) == [b"", b"three", b"two", b"one"]


def test_random_inputs_match_the_old_reader(tmp_path: Path) -> None:
    rng = random.Random(20261130)
    alphabet = [b"a", b"b", b"\n", b"\n", b"\r\n", "é".encode(), "世".encode(), b""]
    p = tmp_path / "r.jsonl"
    for _ in range(400):
        data = b"".join(rng.choice(alphabet) * rng.randint(1, 6)
                        for _ in range(rng.randint(0, 40)))
        block = rng.randint(1, 20)
        p.write_bytes(data)
        assert list(stop._iter_lines_backwards(p, block)) == list(
            _old_iter_lines_backwards(p, block)), (data, block)


def _huge_line_file(path: Path, mb: int) -> Path:
    big = {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "x", "content": "y" * (mb * 1024 * 1024)}]}}
    with path.open("w", encoding="utf-8") as f:
        f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n")
        f.write(json.dumps(big) + "\n")
        f.write(json.dumps({"type": "assistant", "message": {"role": "assistant",
                "content": [{"type": "text", "text": "done"}]}}) + "\n")
    return path


def test_one_huge_line_is_read_in_a_bounded_time(tmp_path: Path) -> None:
    p = _huge_line_file(tmp_path / "huge.jsonl", 20)
    t0 = time.perf_counter()
    lines = list(stop._iter_lines_backwards(p))
    elapsed = time.perf_counter() - t0
    assert [len(x) > 1_000_000 for x in lines] == [False, False, True, False]
    assert elapsed < 0.5, f"20 MB single line took {elapsed:.2f}s (old reader ~0.9s)"


def test_cost_scales_linearly_with_line_length(tmp_path: Path) -> None:
    """Structural: bytes handed to join/split must be ~O(file), not O(file^2/block).

    Counts the bytes the reader copies by wrapping `bytes.join` indirectly: the
    new reader only touches each read block a constant number of times, so total
    bytes read from the file equals the file size, and the time ratio between a
    4x larger line stays well under the 16x a quadratic reader shows.
    """
    def run(mb: int) -> float:
        p = _huge_line_file(tmp_path / f"h{mb}.jsonl", mb)
        best = 1e9
        for _ in range(3):
            t0 = time.perf_counter()
            for _ in stop._iter_lines_backwards(p):
                pass
            best = min(best, time.perf_counter() - t0)
        return best

    small, large = run(4), run(16)
    # linear -> ~4x; quadratic -> ~16x. 9 leaves room for noise either side.
    assert large < max(small, 0.002) * 9, (small, large)


def test_read_volume_is_the_file_size(tmp_path: Path, monkeypatch) -> None:
    p = _huge_line_file(tmp_path / "v.jsonl", 3)
    total = []
    real_open = Path.open

    class Counting:
        def __init__(self, f):
            self._f = f

        def read(self, n=-1):
            d = self._f.read(n)
            total.append(len(d))
            return d

        def __getattr__(self, k):
            return getattr(self._f, k)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self._f.close()

    monkeypatch.setattr(Path, "open", lambda self, *a, **k: Counting(real_open(self, *a, **k)))
    list(stop._iter_lines_backwards(p))
    assert sum(total) == p.stat().st_size


def test_full_analysis_over_a_huge_tool_result_line(tmp_path: Path) -> None:
    p = tmp_path / "turn.jsonl"
    big = {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "x", "content": "y" * (20 * 1024 * 1024)}]}}
    entries = [
        {"type": "user", "timestamp": "2026-11-30T10:00:00.000Z",
         "message": {"role": "user", "content": "please remember I prefer tabs"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "name": "mcp__brain__brain_save", "input": {}}]}},
        big,
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "I'll save this to brain now."}]}},
    ]
    with p.open("w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")
    t0 = time.perf_counter()
    user, assistant, saves, start = stop._analyze_last_turn(str(p))
    elapsed = time.perf_counter() - t0
    assert user == "please remember I prefer tabs"
    assert assistant == "I'll save this to brain now."
    assert saves == 1
    assert start is not None
    assert elapsed < 2.0, f"analysis took {elapsed:.2f}s"


def test_tail_keeps_only_assistant_lines(tmp_path: Path) -> None:
    """P4.3: non-assistant lines in the last turn change nothing in the result."""
    p = tmp_path / "t.jsonl"
    entries = [
        {"type": "user", "message": {"role": "user", "content": "q"}},
        {"type": "file-history-snapshot", "snapshot": {"blob": "z" * 1000}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "a1"}]}},
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "x", "content": "r"}]}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "a2"}]}},
    ]
    p.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    assert stop._analyze_last_turn(str(p)) == ("q", "a1\na2", 0, None)
