"""The reindex lock: owned by a pid, kept alive by a heartbeat, retired only when
its owner is dead.

The old lock was a file whose *age alone* decided staleness (30 min) and whose
release was an unconditional unlink. So a rebuild longer than 30 minutes was
declared stale while alive; the next SessionStart unlinked the live lock and
spawned a second pass; the first pass's release then deleted the second's lock;
and two processes that both observed "stale" could both unlink and both create
(check-then-act). `acquire` also returned True on any non-EEXIST OSError, which
turned a read-only `.index/` into two unsynchronised writers.

Every rule here is exercised in-process against the throwaway vault, apart from
the subprocess that supplies a pid known to be dead and the F42-70 repro, whose
child leaks the lock by exiting with a daemon thread still holding it.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from brain_mcp import embed
from conftest import memory


def _lock(vault_dir: Path) -> Path:
    lock = vault_dir / ".index" / "reindex.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    return lock


def _plant(vault_dir: Path, content: str, age_s: float) -> Path:
    lock = _lock(vault_dir)
    lock.write_text(content, encoding="ascii")
    then = time.time() - age_s
    os.utime(lock, (then, then))
    return lock


OLD = embed.REINDEX_LOCK_STALE_S + 60
ANCIENT = embed.REINDEX_LOCK_ABANDON_S + 60


# ---------- ownership ----------

def test_acquire_records_the_owning_pid_and_release_removes_it(vault_dir: Path) -> None:
    assert embed.acquire_reindex_lock() is True
    lock = _lock(vault_dir)
    assert lock.read_text(encoding="ascii").strip() == str(os.getpid())
    assert embed.reindex_lock_held() is True
    assert embed.acquire_reindex_lock() is False, "a fresh lock is not re-acquirable"
    embed.release_reindex_lock()
    assert not lock.exists()
    assert embed.reindex_lock_held() is False


def test_release_leaves_another_process_lock_alone(vault_dir: Path) -> None:
    """The old release deleted whichever lock was there — including one a later
    pass had taken over after judging ours stale."""
    lock = _plant(vault_dir, "999999999", age_s=0)
    embed.release_reindex_lock()
    assert lock.exists(), "release() unlinked a lock this process does not own"
    assert lock.read_text(encoding="ascii") == "999999999"


def test_release_leaves_a_pidless_lock_alone(vault_dir: Path) -> None:
    lock = _plant(vault_dir, "", age_s=0)
    embed.release_reindex_lock()
    assert lock.exists()


# ---------- staleness = old AND dead ----------

def test_an_old_lock_with_a_live_owner_is_still_held(vault_dir: Path) -> None:
    """The regression proper: a rebuild past REINDEX_LOCK_STALE_S is not abandoned."""
    lock = _plant(vault_dir, str(os.getpid()), age_s=OLD)
    assert embed._lock_state(lock) == "held"
    assert embed.reindex_lock_held() is True
    assert embed.acquire_reindex_lock() is False
    assert lock.read_text(encoding="ascii") == str(os.getpid()), "the live lock was replaced"


def test_an_old_lock_with_a_dead_owner_is_taken_over(vault_dir: Path, dead_pid: int) -> None:
    lock = _plant(vault_dir, str(dead_pid), age_s=OLD)
    assert embed._lock_state(lock) == "stale"
    assert embed.reindex_lock_held() is False
    assert embed.acquire_reindex_lock() is True
    assert lock.read_text(encoding="ascii").strip() == str(os.getpid())
    assert not list(lock.parent.glob("reindex.lock.stale-*")), "tombstone left behind"


def test_a_fresh_lock_with_a_dead_owner_is_stale_past_the_grace(
    vault_dir: Path, dead_pid: int
) -> None:
    """Flipped deliberately (F42-70). This used to assert "held": age gated the pid
    check, so a lock whose owner had died — an MCP server exiting mid-warmup kills
    its daemon thread before the release in `finally` — blocked every reindex for
    REINDEX_LOCK_STALE_S (30 min). Only the create-to-pid-write window needs
    protecting from a dead-looking pid, and REINDEX_LOCK_GRACE_S covers that; past
    it, a dead owner is stale at once and the lock is taken over."""
    lock = _plant(vault_dir, str(dead_pid), age_s=embed.REINDEX_LOCK_GRACE_S + 5)
    assert embed._lock_state(lock) == "stale"
    assert embed.reindex_lock_held() is False
    assert embed.acquire_reindex_lock() is True
    assert lock.read_text(encoding="ascii").strip() == str(os.getpid())


def test_a_dead_owner_inside_the_grace_is_still_held(vault_dir: Path, dead_pid: int) -> None:
    """The O_EXCL-to-pid-write window: an empty or half-written pid can parse as
    some other, dead pid. Inside the grace nothing is taken over on sight."""
    for content in (str(dead_pid), "", str(dead_pid)[:1]):
        lock = _plant(vault_dir, content, age_s=0)
        assert embed._lock_state(lock) == "held", f"content={content!r}"
        assert embed.acquire_reindex_lock() is False
        assert lock.read_text(encoding="ascii") == content, "the fresh lock was replaced"
        lock.unlink()


@pytest.mark.parametrize("age_s", [
    embed.REINDEX_LOCK_GRACE_S + 1,
    embed.REINDEX_LOCK_STALE_S - 60,
    embed.REINDEX_LOCK_STALE_S + 60,
    embed.REINDEX_LOCK_ABANDON_S - 60,
])
def test_a_live_owner_is_held_at_every_age_below_abandon(vault_dir: Path, age_s: float) -> None:
    """The F14/F15 guard. Shortening the dead-owner window must not shorten the
    live-owner one: a long rebuild whose heartbeat lags is still running, and
    retiring its lock starts a second pass that the first one's release then
    unlocks."""
    lock = _plant(vault_dir, str(os.getpid()), age_s=age_s)
    assert embed._lock_state(lock) == "held"
    assert embed.acquire_reindex_lock() is False
    assert lock.read_text(encoding="ascii") == str(os.getpid())


def test_an_unreadable_pid_follows_the_age_rule(vault_dir: Path) -> None:
    """When the pid cannot say (pidless, garbage, negative), age decides as before:
    held below REINDEX_LOCK_STALE_S, stale above it."""
    for content in ("", "not-a-pid", "-1"):
        lock = _plant(vault_dir, content, age_s=OLD)
        assert embed._lock_state(lock) == "stale", f"content={content!r}"
        lock.unlink()
        lock = _plant(vault_dir, content, age_s=embed.REINDEX_LOCK_GRACE_S + 10)
        assert embed._lock_state(lock) == "held", f"content={content!r}"
        lock = _plant(vault_dir, content, age_s=embed.REINDEX_LOCK_STALE_S - 60)
        assert embed._lock_state(lock) == "held", f"content={content!r}"
        lock.unlink()


def test_when_the_os_cannot_say_the_age_rule_decides(
    vault_dir: Path, monkeypatch: pytest.MonkeyPatch, dead_pid: int
) -> None:
    monkeypatch.setattr(embed, "_pid_alive", lambda pid: None)
    lock = _plant(vault_dir, str(dead_pid), age_s=embed.REINDEX_LOCK_GRACE_S + 10)
    assert embed._lock_state(lock) == "held"
    lock = _plant(vault_dir, str(dead_pid), age_s=OLD)
    assert embed._lock_state(lock) == "stale"


_CHILD_TAKES_LOCK_AND_EXITS = r"""
import os, sys, threading, time
from brain_mcp import embed

owned = threading.Event()

def warmup():
    # Shaped like server._background_embed_warmup: a daemon thread takes the
    # lock and is still inside its "sync" when the interpreter exits, so the
    # release in `finally` never runs.
    if not embed.acquire_reindex_lock():
        sys.exit(3)
    try:
        owned.set()
        time.sleep(60)
    finally:
        embed.release_reindex_lock()

threading.Thread(target=warmup, daemon=True).start()
if not owned.wait(10):
    sys.exit(4)
os._exit(0)
"""


def test_a_lock_leaked_by_an_exited_process_is_free_after_the_grace(vault_dir: Path) -> None:
    """The F42-70 repro: a child takes the lock in a daemon thread and exits
    mid-pass. The parent must be able to reindex once the grace has passed, not
    REINDEX_LOCK_STALE_S later."""
    import subprocess
    import sys

    src = Path(embed.__file__).resolve().parent.parent
    env = dict(os.environ)
    env["PYTHONPATH"] = str(src) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.Popen(
        [sys.executable, "-c", _CHILD_TAKES_LOCK_AND_EXITS],
        env=env, stdin=subprocess.DEVNULL,
    )
    assert proc.wait(timeout=60) == 0  # reaped: its pid is now genuinely dead
    lock = _lock(vault_dir)
    assert lock.exists(), "the child did not leak its lock; the repro is not exercising anything"
    assert lock.read_text(encoding="ascii").strip() == str(proc.pid)

    # Age the lock past the grace instead of sleeping through it.
    then = time.time() - (embed.REINDEX_LOCK_GRACE_S + 1)
    os.utime(lock, (then, then))
    assert embed.reindex_lock_held() is False
    assert embed.acquire_reindex_lock() is True
    embed.release_reindex_lock()


_CHILD_MCP_WARMUP_THEN_EXIT = r"""
import sys, threading, time
from brain_mcp import embed, server

started = threading.Event()

def slow_sync(budget_seconds=None):
    started.set()
    time.sleep(60)
    return 0

embed.EmbedIndex.sync = slow_sync
threading.Thread(target=server._background_embed_warmup, daemon=True).start()
if not started.wait(10):
    sys.exit(4)
sys.exit(0)  # a normal interpreter exit, as when the MCP client closes stdin
"""


def test_mcp_warmup_releases_its_lock_on_a_normal_exit_mid_sync(vault_dir: Path) -> None:
    """server.py registers the release with atexit while the warmup holds the
    lock: a normal exit kills the daemon thread before its `finally`, and the lock
    must not survive the process even for the grace period."""
    import subprocess
    import sys

    src = Path(embed.__file__).resolve().parent.parent
    env = dict(os.environ)
    env["PYTHONPATH"] = str(src) + os.pathsep + env.get("PYTHONPATH", "")
    env["BRAIN_EMBED"] = "1"
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD_MCP_WARMUP_THEN_EXIT],
        env=env, stdin=subprocess.DEVNULL, timeout=60,
    )
    assert proc.returncode == 0
    assert not _lock(vault_dir).exists(), "the MCP warmup's lock outlived its process"


def test_an_ancient_lock_is_abandoned_even_if_its_pid_is_alive(vault_dir: Path) -> None:
    """Bounds pid reuse: a heartbeat keeps a live pass under this age, so only a
    dead pass whose pid was handed to an unrelated process can reach it."""
    lock = _plant(vault_dir, str(os.getpid()), age_s=ANCIENT)
    assert embed._lock_state(lock) == "stale"


def test_pid_liveness_probe(dead_pid: int) -> None:
    assert embed._pid_alive(os.getpid()) is True
    assert embed._pid_alive(dead_pid) is False
    assert embed._pid_alive(0) is False
    assert embed._pid_alive(-5) is False


# ---------- failure modes of acquire ----------

def test_acquire_does_not_claim_success_on_an_unexpected_oserror(
    vault_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_open = os.open

    def denied(path, flags, *a, **k):
        if str(path).endswith("reindex.lock"):
            raise PermissionError(13, "denied", str(path))
        return real_open(path, flags, *a, **k)

    monkeypatch.setattr(os, "open", denied)
    assert embed.acquire_reindex_lock() is False, (
        "acquire() reported ownership of a lock it could not create — two passes "
        "would then write the index at once"
    )


def test_acquire_does_not_claim_success_when_the_index_dir_cannot_be_made(
    vault_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied(self, *a, **k):
        raise PermissionError(13, "denied", str(self))

    monkeypatch.setattr(Path, "mkdir", denied)
    assert embed.acquire_reindex_lock() is False


# ---------- takeover races ----------

def test_takeover_never_retires_a_lock_it_did_not_judge(vault_dir: Path, dead_pid: int) -> None:
    """Two processes observe the same stale lock. P1 retires it and creates a
    fresh one; P2, acting on its earlier verdict, must not clear P1's lock."""
    lock = _plant(vault_dir, str(dead_pid), age_s=OLD)
    judged_by_p2 = lock.stat()

    # P1 wins the takeover.
    assert embed.acquire_reindex_lock() is True
    p1_content = lock.read_text(encoding="ascii")

    # P2 proceeds with its stale verdict.
    assert embed._retire_stale_lock(lock, judged_by_p2) is False
    assert lock.exists(), "P2 cleared P1's fresh lock"
    assert lock.read_text(encoding="ascii") == p1_content
    assert not list(lock.parent.glob("reindex.lock.stale-*"))


def test_takeover_retires_exactly_the_lock_it_judged(vault_dir: Path, dead_pid: int) -> None:
    lock = _plant(vault_dir, str(dead_pid), age_s=OLD)
    assert embed._retire_stale_lock(lock, lock.stat()) is True
    assert not lock.exists()
    assert not list(lock.parent.glob("reindex.lock.stale-*"))


def test_second_of_two_takeovers_loses(vault_dir: Path, dead_pid: int, monkeypatch) -> None:
    """Interleave at the O_EXCL: the loser's second create must fail, not loop."""
    _plant(vault_dir, str(dead_pid), age_s=OLD)
    real_open = os.open
    calls = {"n": 0}

    def racing_open(path, flags, *a, **k):
        calls["n"] += 1
        if calls["n"] == 2 and str(path).endswith("reindex.lock"):
            # The other process created its lock between our retire and our create.
            Path(path).write_text("31337", encoding="ascii")
        return real_open(path, flags, *a, **k)

    monkeypatch.setattr(os, "open", racing_open)
    assert embed.acquire_reindex_lock() is False
    assert _lock(vault_dir).read_text(encoding="ascii") == "31337"


# ---------- heartbeat ----------

def test_heartbeat_touches_only_an_owned_lock(vault_dir: Path) -> None:
    mine = _plant(vault_dir, str(os.getpid()), age_s=OLD)
    embed._heartbeat_reindex_lock()
    assert time.time() - mine.stat().st_mtime < 5

    theirs = _plant(vault_dir, "999999999", age_s=OLD)
    embed._heartbeat_reindex_lock()
    assert time.time() - theirs.stat().st_mtime > OLD - 5, "heartbeat touched a foreign lock"


class _StubEmbedder:
    def embed_many(self, texts):
        return [[1.0] * embed.EMBED_DIM for _ in texts]

    def embed_one(self, text):
        return [1.0] * embed.EMBED_DIM


def test_an_unbounded_sync_heartbeats_the_lock_per_chunk(
    vault_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The heartbeat lives in sync(), after the chunk commit: that is the unit of
    progress, and a pass that stops committing *should* start looking stale."""
    monkeypatch.delenv("BRAIN_EMBED", raising=False)
    monkeypatch.setattr(embed, "_EMBEDDER", _StubEmbedder())
    for i in range(3 * embed.EmbedIndex.SYNC_CHUNK):
        memory(vault_dir / "user" / f"m{i}.md", f"m{i}", "user", f"memory number {i}")

    assert embed.acquire_reindex_lock() is True
    lock = _lock(vault_dir)
    then = time.time() - OLD
    os.utime(lock, (then, then))

    touches: list[float] = []
    real_utime = os.utime

    def spy(path, *a, **k):
        if Path(path) == lock:
            touches.append(time.time())
        return real_utime(path, *a, **k)

    monkeypatch.setattr(os, "utime", spy)
    try:
        done = embed.EmbedIndex.sync(budget_seconds=0)
    finally:
        monkeypatch.setattr(os, "utime", real_utime)
        embed.release_reindex_lock()

    assert done == 3 * embed.EmbedIndex.SYNC_CHUNK
    assert len(touches) == 3, "one heartbeat per committed chunk"


def test_reindex_releases_the_lock_when_backlog_is_busy(
    vault_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """`backlog()` raises IndexBusy while another writer holds the index. It ran
    after `brain reindex` took the lock but outside the try/finally that releases
    it, so the lock stayed "held" under a dead pid for 30 minutes."""
    from brain_mcp import cli

    monkeypatch.setenv("BRAIN_EMBED", "1")

    def busy(*args, **kwargs):
        raise embed.IndexBusy("index locked by another writer")

    monkeypatch.setattr(embed.EmbedIndex, "backlog", classmethod(busy))
    monkeypatch.setattr(embed.EmbedIndex, "sync", classmethod(lambda cls, budget_seconds=None: 0))

    with pytest.raises(SystemExit) as exc:
        cli.main(["reindex"])
    assert exc.value.code in (0, None)
    assert not embed.reindex_lock_held(), "reindex left its lock behind"
    assert "an unknown number" in capsys.readouterr().out
