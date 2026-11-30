"""Sqlite-backed vector index for the Brain vault.

The index lives at `$BRAIN_VAULT/Brain/.index/embeddings.sqlite`. Embedding model is
fastembed's `BAAI/bge-small-en-v1.5` (384-dim, ONNX, CPU-only). Failures are non-fatal:
callers fall back to ripgrep substring search.

Model load is **offline-first**. fastembed has no `local_files_only` knob (0.8.0), and
`TextEmbedding(...)` makes a HuggingFace metadata round-trip on every construction even
when the model is fully cached. That call has no timeout, runs while `_Embedder._lock`
is held, and blocks the synchronous `brain_recall` handler — so a slow or unreachable
hub turns recall into an unbounded hang (observed: a ~1h lock-up on 2026-06-03). We fix
this by (a) pinning a stable machine-local cache dir so the model is found regardless of
how the harness rewrites TMP, (b) setting bounded HF network timeouts and `HF_HUB_OFFLINE`
*before* huggingface_hub freezes them into module constants at import, and (c) only going
online when the model is genuinely absent (then bounded by the timeouts, to self-heal).
"""

from __future__ import annotations

import codecs
import os
import sqlite3
import struct
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from . import vault

EMBED_MODEL = "BAAI/bge-small-en-v1.5"
EMBED_DIM = 384


def _embed_cache_dir() -> Path:
    """Stable, machine-local directory for the ONNX model weights.

    Deliberately NOT the system temp dir (fastembed's default): the harness and
    OS temp-cleaners rewrite/purge TMP, which moves the cache out from under the
    server and forces re-downloads — the trigger behind the recall hang. Also
    deliberately NOT inside the synced vault, so the 64MB model never replicates
    over Obsidian Sync. Override with FASTEMBED_CACHE_PATH or BRAIN_EMBED_CACHE.
    """
    explicit = os.environ.get("FASTEMBED_CACHE_PATH") or os.environ.get("BRAIN_EMBED_CACHE")
    if explicit:
        return Path(explicit).expanduser()
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "Ai-Brain" / "fastembed"
    return Path.home() / ".cache" / "ai-brain" / "fastembed"


def _model_is_cached(cache_dir: Path) -> bool:
    """True when an ONNX model file already exists under cache_dir."""
    if not cache_dir.exists():
        return False
    try:
        for _ in cache_dir.rglob("*.onnx"):
            return True
    except OSError:
        pass
    return False


_CACHE_DIR = _embed_cache_dir()

# Configure HuggingFace behaviour BEFORE huggingface_hub is imported (its import
# is lazy, inside _Embedder.get()). huggingface_hub reads these into module-level
# constants once at import, so toggling them later — e.g. inside get(), after
# `from fastembed import TextEmbedding` has already pulled in the hub — is a no-op.
# Bound every network op so even a cache-miss download can't hang the session.
os.environ.setdefault("HF_HUB_ETAG_TIMEOUT", "10")
os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "30")
# Offline-first: when the model is already on disk, forbid HF network round-trips
# entirely. On a genuine cache miss we stay online (bounded above) to self-heal.
if os.environ.get("BRAIN_EMBED_OFFLINE", "1") != "0" and _model_is_cached(_CACHE_DIR):
    os.environ.setdefault("HF_HUB_OFFLINE", "1")


class EmbedUnavailable(RuntimeError):
    """fastembed/numpy missing or model failed to load."""


def _vec_to_blob(vec) -> bytes:
    return struct.pack(f"{len(vec)}f", *vec)


def _blob_to_vec(blob: bytes):
    import numpy as np
    return np.frombuffer(blob, dtype="<f4")


@dataclass
class _Embedder:
    """Lazily-loaded fastembed wrapper. Thread-safe — concurrent get() calls
    serialize on the lock, so a background warmup and a foreground recall can
    race without double-loading the model."""
    _impl: object | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def get(self):
        if self._impl is not None:
            return self._impl
        with self._lock:
            if self._impl is not None:
                return self._impl
            try:
                from fastembed import TextEmbedding  # type: ignore
            except ImportError as e:
                raise EmbedUnavailable(f"fastembed not installed: {e}") from e
            try:
                self._impl = TextEmbedding(
                    model_name=EMBED_MODEL, cache_dir=str(_CACHE_DIR)
                )
            except (OSError, RuntimeError) as e:
                raise EmbedUnavailable(f"failed to load embedding model: {e}") from e
            return self._impl

    def embed_one(self, text: str):
        impl = self.get()
        for vec in impl.embed([text]):
            return vec
        raise EmbedUnavailable("embedder returned no vectors")

    def embed_many(self, texts: list[str]):
        impl = self.get()
        return list(impl.embed(texts))


_EMBEDDER = _Embedder()


def _index_path() -> Path:
    root = vault.vault_root()
    idx_dir = root / ".index"
    idx_dir.mkdir(parents=True, exist_ok=True)
    return idx_dir / "embeddings.sqlite"


# Rows are keyed on a *vault-relative*, forward-slashed path. Absolute keys tie the
# index to one filesystem location, so moving the vault — D: to C:, a renamed home
# directory, a restore onto a differently-shaped machine — makes every stored path
# miss against _indexable(), and sync() then deletes the whole corpus as "stale" and
# re-embeds it from scratch: ~300s of work to reconstruct vectors that were still
# perfectly valid. Forward slashes so a key is byte-identical whichever OS wrote it.
#
# Note this is *not* what keeps the index machine-local. `.index` is a hidden
# directory that is not `.obsidian`, so Obsidian never enumerates it and Obsidian
# Sync never propagates it — verified 2026-08-24 against a vault shared by four
# machines across two OSes for four months with no thrash and no conflict files.
# Relative keys are about surviving relocation, and they are only a *partial* guard
# for a vault behind a sync tool that does copy dotfiles (Dropbox, OneDrive,
# Syncthing, git): they stop the path thrash, but a live sqlite file replicated
# under two writers still risks corruption. Don't put the vault behind one.
PATH_FORMAT = "relative"


def _index_key(path: Path, root: Path) -> str:
    """DB key for `path`.

    Falls back to the absolute string for a path outside the vault, which sync()
    then clears as stale — the same treatment a deleted file gets, and the only
    honest answer for a row this vault cannot resolve.
    """
    try:
        return Path(path).relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _key_path(key: str, root: Path) -> Path:
    """Absolute path for a DB key.

    Tolerates legacy absolute keys, so an index that has not been migrated yet —
    and every read-only consumer, which never migrates one — still resolves.
    """
    p = Path(key)
    return p if p.is_absolute() else root / p


def _normalize_key(key: str, root: Path) -> str:
    """Re-key a possibly-legacy row the way _indexable() would key it, so a
    read-only consumer can compare against a not-yet-migrated index without
    reporting every file as missing."""
    return _index_key(_key_path(key, root), root)


# sqlite's default busy timeout is 5s, which a full reindex can outlast: a recall's
# foreground sync and a background reindex both write, and on 2026-08-24 that collision
# killed the reindex outright with "database is locked". Waiting is always better than
# failing here — every writer holds the lock only for one chunk's commit.
SQLITE_BUSY_TIMEOUT_S = 30.0

# Readers wait far less. A query only needs the SHARED lock, which a writer denies
# for the milliseconds of a chunk commit, so 5s is already generous — and a recall
# that cannot read the index in that time is better served by the ripgrep fallback
# than by a 30s stall. (Doctor waits even less; see doctor.index_busy_timeout.)
SQLITE_READ_TIMEOUT_S = 5.0


class IndexBusy(RuntimeError):
    """A read-only index operation gave up waiting for another process's write lock.

    Distinct from "the index is empty" or "the index is missing", both of which a
    caller may legitimately treat as zero work: a locked index is one whose state is
    *unknown*, and reporting it as up to date would be a false OK.
    """


def _is_lock_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def index_uri(idx: Path, mode: str = "ro") -> str:
    """sqlite URI for the index file at `idx`, safe for any vault path.

    The path component is percent-encoded. A raw f-string (`f"file:{idx}?mode=ro"`)
    is truncated by the first `#` or `?` in the path and misread at the first `%`,
    and sqlite then opens *another* file — verified on 2026-09-01: a vault under a
    directory named `uri test#1` opened an empty database and reported "no such
    table". Every URI to the index must be built here; a test asserts no module
    interpolates one by hand.
    """
    return "file:" + quote(Path(idx).as_posix(), safe="/:") + "?mode=" + mode


def _connect() -> sqlite3.Connection:
    """Writer connection: creates the schema and runs the one-time migrations.

    Returns with **no transaction open**. The `INSERT OR IGNORE` below begins one
    under sqlite3's legacy transaction control, and until 2026-09-01 nothing
    committed it, so every connection held sqlite's RESERVED write lock from
    connect to close: `sync()` held it through its whole `_indexable()` walk and
    the first chunk's embedding rather than for one commit, and the matrix load
    of a *read* held it too — so concurrent recalls from the MCP server and the
    CLI serialised on a 30s timeout for no reason.
    """
    conn = sqlite3.connect(_index_path(), timeout=SQLITE_BUSY_TIMEOUT_S)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS embeddings ("
        "  path TEXT PRIMARY KEY,"
        "  mtime REAL NOT NULL,"
        "  vector BLOB NOT NULL,"
        "  recipe TEXT"
        ")"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)"
    )
    conn.execute(
        "INSERT OR IGNORE INTO meta(key, value) VALUES('model', ?), ('dim', ?)",
        (EMBED_MODEL, str(EMBED_DIM)),
    )
    _stamp_recipe_if_empty(conn)
    _migrate_path_format(conn)
    _migrate_recipe_column(conn)
    conn.commit()
    return conn


def _connect_ro(timeout: float = SQLITE_READ_TIMEOUT_S) -> sqlite3.Connection:
    """Read-only connection to an *existing* index.

    `mode=ro` never takes the RESERVED lock, so a query cannot block a writer and
    two readers cannot block each other. Raises sqlite3.OperationalError when the
    index file does not exist — callers decide whether that means "no vectors" or
    "create it" (only `_connect()` creates).
    """
    idx = _index_path()
    return sqlite3.connect(index_uri(idx), uri=True, timeout=timeout)


_SYNC_LOCK = threading.Lock()
# Cache the normalized vector matrix so repeat queries don't re-read every BLOB.
# Signature = (index path, project_filter, row count, max mtime, vector epoch) —
# cheap sqlite queries. The epoch covers writes that change vectors without changing
# the row set; see _bump_vector_epoch(). The index path keeps two vaults used in one
# process (BRAIN_VAULT changed in-process, tests) from sharing an entry.
# `_MATRIX_LOCK` guards reads and writes so a (paths, mat) pair is always taken and
# stored together. Today the MCP `_TOOL_LOCK` already serialises every caller; the
# lock is there so a second thread calling query() cannot see a torn pair.
_MATRIX_CACHE: dict = {"key": None, "paths": None, "mat": None}
_MATRIX_LOCK = threading.Lock()


# What actually gets embedded. Embedding cost scales with token count up to the
# model's 512-token cap (~1500 chars) and is flat above it, so anything past the cap
# is paid for and then discarded by the tokenizer — the tail of a long memory never
# reached the model to begin with. Feeding a bounded, higher-signal slice instead of
# the raw file is therefore cheaper *and* strictly more informative per token:
#
#   - the raw file leads with YAML (`type:`, `machine:`, `project:`) that is pure
#     noise in the vector space, and it is what the first tokens get spent on;
#   - `name` and `description` are the most query-like text a memory has, so they go
#     first, unwrapped;
#   - the body lead carries the substance. The rest was never embedded anyway unless
#     the whole file fit under the cap.
#
# Budget picked by measurement, not taste. Full rebuild of the 903-file vault, and
# tail-query retrieval (151 queries drawn from text past every cap):
#
#     full raw file   433s        r@1 40.4%   MRR 0.553
#     slice 1500      415s  -4%   r@1 41.1%   MRR 0.564
#     slice 1200      364s -16%   r@1 40.4%   MRR 0.552
#     slice 1000      315s -27%   r@1 40.4%   MRR 0.550   <- default
#     slice  800      258s -40%   r@1 35.8%   MRR 0.516
#
# Title-query retrieval was ~98% r@1 and 100% r@3 for every budget including 400, so
# the tail is the only axis that discriminates. The quality cliff is between 1000 and
# 800; 1000 is the fastest budget that is still indistinguishable from embedding the
# whole file. Going lower is a real trade, not a free win.
#
# BRAIN_EMBED_CHARS tunes the budget; 0 restores embedding the full raw file.
EMBED_TEXT_CHARS_DEFAULT = 1000


def _embed_text_budget() -> int:
    raw = os.environ.get("BRAIN_EMBED_CHARS", "")
    if not raw:
        return EMBED_TEXT_CHARS_DEFAULT
    try:
        return max(0, int(raw))
    except ValueError:
        return EMBED_TEXT_CHARS_DEFAULT


# Bump when embed_text() changes what it feeds the model. Vectors built by a
# different recipe are not comparable with new ones, and the mtime-based staleness
# check cannot notice — the files did not change, the *recipe* did — so the index
# would silently mix two vector spaces forever. The budget is part of the identity
# for the same reason: re-tuning BRAIN_EMBED_CHARS invalidates every vector.
EMBED_TEXT_VERSION = 2


def _text_recipe_id() -> str:
    return f"v{EMBED_TEXT_VERSION}:{_embed_text_budget()}:{EMBED_MODEL}"


def stored_text_recipe(conn=None, timeout: float = SQLITE_READ_TIMEOUT_S) -> str | None:
    own = conn is None
    if own:
        try:
            if not _index_path().exists():
                return None
            conn = _connect_ro(timeout)
        except sqlite3.DatabaseError:
            return None
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='text_recipe'").fetchone()
    except sqlite3.DatabaseError:
        return None
    finally:
        if own:
            conn.close()
    return row[0] if row else None


def _index_is_empty(conn) -> bool:
    try:
        return conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 0
    except sqlite3.DatabaseError:
        return True


def text_recipe_changed(conn=None, timeout: float = SQLITE_READ_TIMEOUT_S) -> bool:
    """True when a *populated* index was built by a different embed_text() recipe.

    An empty index is never "changed": there are no vectors to invalidate, so the
    answer is no even though it carries no stamp yet. `timeout` is how long to
    wait for the lock when opening our own connection — doctor passes its short
    hook-safe budget; nothing else should need to.
    """
    own = conn is None
    if own:
        if not _index_path().exists():
            return False
        try:
            conn = _connect_ro(timeout)
        except sqlite3.DatabaseError:
            return False
    try:
        if _index_is_empty(conn):
            return False
        return stored_text_recipe(conn) != _text_recipe_id()
    finally:
        if own:
            conn.close()


def _stamp_recipe(conn) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('text_recipe', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (_text_recipe_id(),),
    )
    conn.commit()


def _stamp_recipe_if_empty(conn) -> None:
    """Stamp an empty index with the current recipe.

    Called from _connect(), so *every* write path is covered — not just sync().
    upsert() and delete() create the tables and populate them without ever going
    through sync(), so a fresh vault whose first operation is `brain save` used to
    end up with a one-row index carrying no stamp. That index is not empty, so
    text_recipe_changed() reports True forever, and every later foreground sync
    takes the "populated + changed + foreground" branch and returns 0 without
    indexing anything. The index then never fills — the same deadlock the
    empty-index stamp inside sync() exists to prevent, reached through the door
    sync() doesn't guard.

    Requires an explicit COUNT of 0: a read that *errors* must never be mistaken
    for an empty index, or one transient failure would stamp the current recipe
    over a populated index built by an older one and silently bless two
    incompatible vector spaces as one.
    """
    try:
        (count,) = conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()
        if count == 0:
            _stamp_recipe(conn)
    except sqlite3.DatabaseError:
        return


def _bump_vector_epoch(conn) -> None:
    """Advance the counter that tells a cached matrix its vectors are stale.

    `_MATRIX_CACHE` keys on (project, row count, max mtime) — all *row* properties.
    Any write that changes a vector's contents without changing which rows exist or
    when they were modified slips straight past it. A recipe rebuild does exactly
    that (same paths, same mtimes, new vectors), and so does the path-format
    migration. The key was sound before those existed, because a row's vector only
    ever changed when its mtime did.

    Stored in the DB rather than cleared in memory because it has to work
    cross-process: a long-lived MCP server must notice a `brain reindex` that ran in
    another process, and no amount of clearing its own dict will tell it that.

    Caller commits — every call site is already inside a transaction it commits.
    """
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('vector_epoch', '1') "
        "ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)"
    )


def _vector_epoch(conn) -> str:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='vector_epoch'").fetchone()
    except sqlite3.DatabaseError:
        # Unreadable meta must not let a stale matrix look fresh: a value nothing
        # else returns forces a cache miss rather than a false hit.
        return "?"
    return row[0] if row else "0"


def _migrate_path_format(conn) -> None:
    """One-time rewrite of absolute row keys to vault-relative ones.

    A pure rename — the vectors themselves stay valid — so the upgrade costs one
    transaction instead of the ~300s a full re-embed would. Runs from _connect(),
    so every writing path migrates; read-only consumers cope via _key_path().

    Rows that cannot be relativized are dropped rather than kept: they name a vault
    location this machine does not have, so nothing can read them and sync() would
    delete them as stale on its next pass regardless.
    """
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='path_format'").fetchone()
    except sqlite3.DatabaseError:
        return
    if row and row[0] == PATH_FORMAT:
        return

    renames: list[tuple[str, str]] = []
    drops: list[tuple[str]] = []
    try:
        root = vault.vault_root()
        for (raw,) in conn.execute("SELECT path FROM embeddings").fetchall():
            p = Path(raw)
            if not p.is_absolute():
                continue
            try:
                renames.append((p.relative_to(root).as_posix(), raw))
            except ValueError:
                drops.append((raw,))
        if renames:
            # OR REPLACE: a legacy absolute row and an already-relative row for the
            # same file collide on the primary key, and the newer one should win.
            conn.executemany(
                "UPDATE OR REPLACE embeddings SET path = ? WHERE path = ?", renames
            )
        if drops:
            conn.executemany("DELETE FROM embeddings WHERE path = ?", drops)
        if renames or drops:
            # A rename moves neither row count nor max mtime, so without this a
            # matrix cached before the migration would go on serving pre-migration
            # paths.
            _bump_vector_epoch(conn)
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('path_format', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (PATH_FORMAT,),
        )
        conn.commit()
    except (sqlite3.DatabaseError, OSError):
        return


def _migrate_recipe_column(conn) -> None:
    """One-time: add the per-row `recipe` column and backfill it from `meta`.

    Before this column existed the recipe was a single stamp in `meta`, written
    only after a rebuild's last chunk. Since every row counted as pending while
    the stamp was stale, an interrupted rebuild restarted from zero — the rows
    it *had* re-embedded were indistinguishable from the ones it had not. With
    the recipe on the row, the pending set is "rows whose recipe differs", so a
    pass resumes where the last one died.

    In place: an ALTER TABLE plus one UPDATE, no vector touched, so the epoch is
    not bumped — a cached matrix stays valid. Rows the backfill leaves NULL (an
    index that predates the meta stamp) simply differ from every recipe and get
    re-embedded on the next unbounded pass, which `text_recipe_changed()` — also
    True for a missing stamp — will have spawned.
    """
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(embeddings)")}
        if "recipe" in cols:
            return
        conn.execute("ALTER TABLE embeddings ADD COLUMN recipe TEXT")
        stored = stored_text_recipe(conn)
        if stored:
            conn.execute(
                "UPDATE embeddings SET recipe = ? WHERE recipe IS NULL", (stored,)
            )
        conn.commit()
    except sqlite3.DatabaseError:
        return


def _recipe_model(recipe: str | None) -> str | None:
    """The model component of a recipe id (`v{version}:{budget}:{model}`)."""
    if not recipe:
        return None
    parts = recipe.split(":", 2)
    return parts[2] if len(parts) == 3 else None


def _wipe_for_model_change(conn) -> None:
    """Empty the index because the *model* changed.

    The only case that still justifies a wipe. Vectors from two models do not share
    a space and need not even share a dimensionality, so mixing them is not merely
    inaccurate — `np.vstack` on ragged rows raises, taking vector search down for the
    whole rebuild. A version or budget bump keeps the model, so those rows stay
    stackable and comparable and get replaced in place instead (see sync()).
    """
    conn.execute("DELETE FROM embeddings")
    _bump_vector_epoch(conn)
    _stamp_recipe(conn)


# How much of a file embed_text() reads when a slice budget is in force. The slice
# is name + description + the first `budget` chars of the body, all of which sit
# at the top of the file, so reading past this is I/O for text the model never
# sees — a 200 KB checkpoint costs the same as a 2 KB memory. Only the raw-file
# recipe (budget 0) reads the whole file.
EMBED_READ_BYTES = 16 * 1024


def _read_for_embedding(path: Path, budget: int) -> str:
    """Strict UTF-8 text of `path` — the whole file, or its head under a budget.

    Strict on purpose: the vault is UTF-8 everywhere else (`Memory.from_file`,
    the bundle, recall), and a note that is not is a note the rest of the system
    cannot read either. The caller skips it and says so; decoding it leniently
    here would index text nothing else can serve.

    The head is decoded incrementally so a multibyte character straddling the
    read boundary is held back rather than raised on — that is a valid file, not
    a corrupt one. A genuinely invalid byte still raises UnicodeDecodeError.
    """
    if budget <= 0:
        return Path(path).read_text(encoding="utf-8")
    with open(path, "rb") as fh:
        head = fh.read(EMBED_READ_BYTES)
        truncated = bool(fh.read(1))
    decoder = codecs.getincrementaldecoder("utf-8")()
    return decoder.decode(head, final=not truncated)


def embed_text(path: Path) -> str:
    """The text to embed for `path`: title + description + body lead, budget-capped.

    Falls back to the raw file whenever the frontmatter can't be parsed, so a
    malformed note still gets indexed rather than silently embedding an empty
    string (doctor's MALFORMED_FRONTMATTER exists precisely because those happen).

    Raises OSError or UnicodeDecodeError (a ValueError) for a file that cannot be
    read as UTF-8; sync() and upsert() treat both as "skip this one file".
    """
    budget = _embed_text_budget()
    raw_text = _read_for_embedding(Path(path), budget)
    if budget <= 0:
        return raw_text
    # The whole slice-building path is inside the try, not just from_file(): the
    # fields it hands back are parsed YAML, and reading them is exactly as capable
    # of raising as parsing them was. sync() only skips a file for OSError and
    # ValueError; anything else that escaped here would escape sync() too, and
    # search_memories turns that into "embed unavailable", so one unparseable note
    # would take vector search down for the entire vault. Falling back to the raw
    # file keeps the blast radius at the one file, which is what the promise
    # above says.
    try:
        mem = vault.Memory.from_text(Path(path), raw_text)
        parts = [mem.name or Path(path).stem]
        body = (mem.body or "").strip()
        desc = (mem.description or "").strip()
        # save_memory derives description from the body's first line, so for most
        # memories it is already a prefix of the body — repeating it would burn budget
        # on a duplicate rather than buying any signal.
        if desc and not body.startswith(desc[:80]):
            parts.append(desc)
        if body:
            parts.append("")
            parts.append(body)
        text = "\n".join(parts).strip()
    except Exception:
        return raw_text[:budget]
    return text[:budget] if text else raw_text[:budget]


# Optional bound on checkpoint indexing, OFF by default. Session checkpoints are
# 68.7% of the vault's files (measured 2026-08-24: 616 of 897) and grow by one per
# session while hand-written memories grow slowly, so an unbounded index trends
# toward being nothing but checkpoints — hence the knob.
#
# It defaults to 0 (index everything), but no longer because dropping a vector makes
# a file unreachable — vault._merge_lexical now reserves every 3rd slot for
# lexical-only hits, so an un-vectorized file is never worse than position 3. (The
# old rationale here described the pre-fix ranking, where such a file sorted below
# *every* vector hit and measured 21st of 21.)
#
# The remaining cost is narrower but real: an excluded checkpoint is findable only
# *lexically*, so a query that is semantically related without literally matching
# won't reach it at all. Measured benefit is ~15% fewer indexed files for a one-time
# indexing cost; the price is a permanent loss of semantic reach over old
# checkpoints. Turn it on deliberately, for a vault where index size actually hurts.
SESSION_INDEX_DAYS_DEFAULT = 0


def _session_index_cutoff() -> float | None:
    raw = os.environ.get("BRAIN_INDEX_SESSION_DAYS", "")
    if not raw:
        days = SESSION_INDEX_DAYS_DEFAULT
    else:
        try:
            days = float(raw)
        except ValueError:
            days = SESSION_INDEX_DAYS_DEFAULT
    if days <= 0:
        return None
    return time.time() - days * 86400.0


def _indexable(root: Path) -> dict[str, float]:
    """Path -> mtime for every file that *should* carry a vector.

    Single source of truth for sync() and backlog(): if these two disagreed,
    backlog() would report work sync() refuses to do and INDEX_STALE would warn
    forever.
    """
    cutoff = _session_index_cutoff()
    out: dict[str, float] = {}
    for p in vault.iter_indexable_md(root):
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        if cutoff is not None and mtime < cutoff and vault.is_session_path(p, root):
            continue
        out[_index_key(p, root)] = mtime
    return out


def _mtime_changed(current: float, recorded: float) -> bool:
    """Whether a file's mtime differs from the one its vector was embedded at.

    Differs, not "is newer". Obsidian Sync carries the writing machine's mtime, so
    a note edited on a box whose clock runs behind lands *older* than the row this
    machine recorded; restoring a note from `archive/versions/` does the same. A
    newer-only test never re-embedded either one, and recall kept ranking the file
    by its previous text with nothing reporting it stale. Shared by sync() and
    backlog() for the reason `_indexable` is.
    """
    return abs(current - recorded) > 1e-6


# A reindex outlives the hook that starts it, so the guard against concurrent
# passes has to be cross-process (a threading.Lock only covers _SYNC_LOCK's
# process). The lock is a file holding the owner's pid, and the owner touches it
# after every chunk commit (see sync()), so its mtime is a heartbeat: a lock this
# old belongs to a pass that has stopped making progress. That alone is not
# "abandoned", though — a rebuild of a large vault can legitimately run past it —
# so age only makes the lock a *candidate*; the pid decides (see _lock_state).
REINDEX_LOCK_STALE_S = 1800

# Past this, a lock is abandoned whatever its pid says. The heartbeat keeps a live
# pass's lock fresh, so only a dead one can reach this age — unless its pid has
# been reused by some unrelated long-lived process, which is the case this exists
# to bound.
REINDEX_LOCK_ABANDON_S = 24 * 3600

# Below this age a lock is held whatever its contents say. It covers the instant
# between acquire's O_EXCL create and its pid write (empty or partially written pid,
# which can parse as some *other*, dead pid), and nothing else: past it, a dead
# owner means the lock is stale at once. Without that, a process that died holding
# the lock (an MCP server exiting mid-warmup kills its daemon thread before the
# `finally` that releases) blocked every reindex for REINDEX_LOCK_STALE_S.
REINDEX_LOCK_GRACE_S = 5.0


def _reindex_lock_path() -> Path:
    return vault.vault_root() / ".index" / "reindex.lock"


def _read_lock_pid(lock: Path) -> int | None:
    """The pid recorded in the lock, or None for a pidless/unreadable one.

    None is also what a lock returns in the instant between its O_EXCL create and
    its pid write; every consumer treats None as "cannot tell", never as "free".
    """
    try:
        raw = lock.read_text(encoding="ascii", errors="ignore").strip()
    except OSError:
        return None
    return int(raw) if raw.isdigit() else None


def _pid_alive(pid: int) -> bool | None:
    """True/False when the OS can say whether `pid` is a live process, else None."""
    if pid <= 0:
        return False
    if os.name == "nt":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    except OSError:
        return None
    return True


def _pid_alive_windows(pid: int) -> bool | None:
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        # restype matters: the default c_int truncates a 64-bit HANDLE.
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            err = ctypes.get_last_error()
            if err == 87:   # ERROR_INVALID_PARAMETER: no such process
                return False
            if err == 5:    # ERROR_ACCESS_DENIED: exists, not ours to open
                return True
            return None
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return None
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return None


def _lock_state(lock: Path) -> str:
    """'free', 'held' or 'stale'.

        age <= REINDEX_LOCK_GRACE_S      held (create-to-pid-write window)
        age >  REINDEX_LOCK_ABANDON_S    stale, whatever the pid (bounds pid reuse)
        otherwise, by the recorded pid:
            owner alive                  held, at any age (F14/F15)
            owner dead                   stale
            cannot tell (pidless,        stale only past REINDEX_LOCK_STALE_S,
              unreadable, OS can't say)  the old age-only rule

    A live owner is never retired below the abandon age: the age-only rule once
    declared a live long rebuild abandoned at 30 minutes, the next SessionStart
    unlinked its lock and spawned a second pass, and the first pass's release
    deleted the second's lock. A dead owner used to be held for the full 30
    minutes too, which turned every crashed holder into a 30-minute blackout.

    Assumes the lock is machine-local, like the index it guards: a live owner in
    another pid namespace (a container, WSL sharing the vault) reads as dead here.
    """
    try:
        st = lock.stat()
    except FileNotFoundError:
        return "free"
    except OSError:
        return "held"  # cannot inspect it: assume the conservative answer
    age = time.time() - st.st_mtime
    if age <= REINDEX_LOCK_GRACE_S:
        return "held"
    if age > REINDEX_LOCK_ABANDON_S:
        return "stale"
    pid = _read_lock_pid(lock)
    alive = _pid_alive(pid) if pid is not None else None
    if alive is True:
        return "held"
    if alive is False:
        return "stale"
    return "stale" if age > REINDEX_LOCK_STALE_S else "held"


def reindex_lock_held() -> bool:
    try:
        return _lock_state(_reindex_lock_path()) == "held"
    except OSError:
        return False


def _retire_stale_lock(lock: Path, judged: os.stat_result) -> bool:
    """Clear a lock previously judged stale, without clearing anyone else's.

    Rename rather than unlink: a rename is atomic and only one of two racing
    takeovers can win it, so two processes that both observed "stale" cannot both
    clear the path and both create — the check-then-act hole in the old unlink.
    The renamed file is then verified against the stat that produced the verdict:
    if the other process already retired the stale lock and created a fresh one
    in the gap, what we renamed is *its* lock, and it goes straight back.

    Residual race (known, Low, deliberately not restructured): it takes three
    acquirers. A and B both judge the same stale lock; A retires it and creates
    its own; B renames A's lock to B's tomb, sees the stat mismatch — and while
    the path is empty, C's O_EXCL create succeeds. B's `os.replace(tomb, lock)`
    then overwrites C's lock with A's. A and C both believe they own it: A's pid
    is in the file, so C's heartbeat and release become no-ops, and both run a
    pass. Restoring with a no-clobber link instead keeps C's lock and drops A's,
    which is the same double owner the other way round; comparing st_ino does
    not touch it either (B already detects the mismatch). Closing it needs a
    real OS lock (flock/LockFileEx) on a file nobody renames. The cost of losing
    it is two unbounded passes at once, which sqlite serialises — slower, not
    corrupt.
    """
    tomb = lock.with_name(f"{lock.name}.stale-{os.getpid()}")
    try:
        os.replace(lock, tomb)
    except OSError:
        return False  # gone already (someone else retired it), or not ours to move
    try:
        moved = tomb.stat()
    except OSError:
        return False
    if (moved.st_mtime, moved.st_size) != (judged.st_mtime, judged.st_size):
        try:
            os.replace(tomb, lock)
        except OSError:
            pass
        return False
    try:
        tomb.unlink()
    except OSError:
        pass
    return True


def acquire_reindex_lock() -> bool:
    """Cross-process lock: O_EXCL create, pid inside, stale-lock takeover.

    Returns True only when this process now owns the lock. It never returns True
    on an unexpected OSError — the old version did ("can't lock, don't block the
    reindex"), which turned a read-only or permission-denied `.index/` into two
    unsynchronised writers.
    """
    lock = _reindex_lock_path()
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    for attempt in range(2):
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if attempt:
                return False
            try:
                judged = lock.stat()
            except OSError:
                return False
            if _lock_state(lock) != "stale":
                return False
            _retire_stale_lock(lock, judged)
            continue  # the second O_EXCL decides, whoever cleared the path
        except OSError:
            return False
        try:
            os.write(fd, str(os.getpid()).encode("ascii"))
        finally:
            os.close(fd)
        return True
    return False


def _heartbeat_reindex_lock() -> None:
    """Refresh the lock's mtime — only if this process owns it."""
    lock = _reindex_lock_path()
    try:
        if _read_lock_pid(lock) == os.getpid():
            os.utime(lock, None)
    except OSError:
        pass


def release_reindex_lock() -> None:
    """Release the lock — only if this process owns it.

    An unconditional unlink deleted whichever lock was there, including one a
    later pass had taken over after judging ours stale.
    """
    lock = _reindex_lock_path()
    try:
        if _read_lock_pid(lock) != os.getpid():
            return
        lock.unlink(missing_ok=True)
    except OSError:
        pass


def spawn_background_reindex(min_backlog: int = 1) -> bool:
    """Kick `brain reindex` as a detached process; return True if one was started.

    Deliberately a *process*, not a thread: the callers are hooks and the CLI,
    both of which exit in seconds, and a daemon thread dies with them — the whole
    point is that the catch-up pass outlives its launcher. Never raises; a failure
    to reindex in the background must not take a session start down with it.
    """
    if os.environ.get("BRAIN_EMBED", "1") == "0":
        return False
    if os.environ.get("BRAIN_AUTO_REINDEX", "1") == "0":
        return False
    try:
        if reindex_lock_held():
            return False
        # A recipe change is invisible to backlog(), which compares mtimes only —
        # the files did not change, the recipe did. Without this clause nothing
        # ever spawns the rebuild: the foreground sync refuses to do it (wiping
        # mid-recall is worse), and on a CLI-first install there is no MCP warmup
        # either, so the index serves superseded vectors until a human notices
        # doctor's INDEX_RECIPE_STALE and runs `brain reindex` by hand. Checked
        # first because it is one cheap sqlite read; backlog_count() stats the
        # whole vault.
        if not text_recipe_changed() and backlog_count() < max(1, min_backlog):
            return False
        import subprocess

        # The child's output goes to a log, not DEVNULL. A detached reindex that
        # dies has nobody watching it: with its stderr discarded, a crash left
        # only INDEX_STALE warning forever and no way to learn why. Opened with
        # truncation — the file holds the *latest* pass only, so it cannot grow
        # without bound — and the spawn is gated on the reindex lock, so nothing
        # else is writing it. Falls back to DEVNULL if the log cannot be opened;
        # a reindex is worth more than its diagnostics.
        log = None
        try:
            log_path = reindex_log_path()
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log = open(log_path, "wb")
        except OSError:
            log = None
        try:
            kwargs: dict = {
                "stdin": subprocess.DEVNULL,
                "stdout": log if log is not None else subprocess.DEVNULL,
                "stderr": subprocess.STDOUT if log is not None else subprocess.DEVNULL,
                "cwd": str(Path(sys.executable).parent),
                "env": os.environ.copy(),
            }
            if os.name == "nt":
                # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP — no console window,
                # survives the parent.
                kwargs["creationflags"] = 0x00000008 | 0x00000200
            else:
                kwargs["start_new_session"] = True
            subprocess.Popen(
                [sys.executable, "-m", "brain_mcp.cli", "reindex"], **kwargs
            )
        finally:
            if log is not None:
                log.close()  # the child holds its own handle
        return True
    except Exception:
        return False


def reindex_log_path() -> Path:
    """Where a SessionStart-spawned reindex writes its stdout+stderr.

    Under `.index/` beside the lock — machine-local, never synced — and holding
    the most recent pass only. Consult it when `INDEX_STALE` persists across
    sessions: that is the fingerprint of a background reindex that keeps dying.
    """
    return vault.vault_root() / ".index" / "reindex.log"


def backlog_count() -> int:
    """Module-level alias for EmbedIndex.backlog() — usable before the class body
    is referenced, and the natural name for hook/doctor call sites."""
    return EmbedIndex.backlog()


class EmbedIndex:
    """Vector index over the vault. Self-healing: rebuilds missing rows on sync()."""

    @classmethod
    def warm(cls) -> None:
        """Pre-load the model (used by setup scripts to avoid first-call stalls)."""
        try:
            _EMBEDDER.embed_one("warmup")
        except EmbedUnavailable as e:
            print(f"brain embed warm-up skipped: {e}", file=sys.stderr)

    # A foreground recall must not block on a large backlog, and the only way to bound
    # its latency is to bound the document count per pass.
    #
    # Cost is ~400 ms/doc for bge-small on CPU once a document reaches the model's
    # 512-token cap, and *flat* above it — but it scales with token count below that,
    # which is the whole reason embed_text() feeds a bounded slice (see
    # EMBED_TEXT_CHARS_DEFAULT: a 1000-char budget cut a full rebuild 27%, 433s ->
    # 315s). This comment used to assert the opposite, which was true of the raw-file
    # recipe it was written for and false the moment the slice landed in the same
    # file — so if you change the recipe, re-read this paragraph too.
    # Small: the deadline is only checked between chunks, so chunk size is the
    # overshoot granularity. Batching buys almost nothing here (measured: 464
    # ms/doc at batch=1 vs 419 at batch=32), so keeping it low is nearly free.
    SYNC_CHUNK = 4
    SYNC_BUDGET_DEFAULT = 5.0

    @classmethod
    def _budget_seconds(cls) -> float:
        raw = os.environ.get("BRAIN_SYNC_MAX_SECONDS", "")
        if not raw:
            return cls.SYNC_BUDGET_DEFAULT
        try:
            return max(0.0, float(raw))
        except ValueError:
            return cls.SYNC_BUDGET_DEFAULT

    @classmethod
    def sync(cls, budget_seconds: float | None = None) -> int:
        """Walk the vault, upsert stale/missing rows, drop rows for deleted files.

        Time-boxed by default: embeds newest-first until `budget_seconds` is spent
        (`BRAIN_SYNC_MAX_SECONDS`, default 5s; 0 or `budget_seconds=0` means
        unlimited, which is what `brain reindex` and the background warmup use).
        Always makes at least one chunk of progress, and commits per chunk, so a
        truncated pass keeps its work and the next call resumes where it stopped
        rather than starting over.

        A *time-boxed* pass also skips session checkpoints outright. Default recall
        filters checkpoints out of its results, so a foreground recall spending its
        slice on one is pure waste — checkpoints get their vectors from the
        unbounded passes instead (`brain reindex`, the MCP warmup, the SessionStart
        background kick), where nobody is waiting on the result.

        Returns the number of rows upserted. Raises EmbedUnavailable if the embedder
        cannot load. Serialized by a process-wide lock so the background startup
        warmup and a foreground recall don't both embed the same stale files; a
        foreground pass that finds the lock taken returns 0 rather than waiting.
        """
        if budget_seconds is None:
            budget_seconds = cls._budget_seconds()
        foreground = budget_seconds > 0
        # A foreground pass never waits for the lock. The MCP server's startup warmup
        # holds it for an unbounded pass (minutes on a recipe rebuild), and a recall
        # that queued behind it froze every tool call: call_tool runs on the event
        # loop. Skipping costs nothing a recall needs -- it searches what is already
        # indexed plus the lexical leg -- which is the same bargain the reindex-lock
        # check below already makes for another process's unbounded pass.
        if not _SYNC_LOCK.acquire(blocking=not foreground):
            return 0
        try:
            deadline = time.monotonic() + budget_seconds if foreground else None

            # A reindex is already draining the whole backlog; a foreground pass would
            # only contend with it for the write lock and duplicate its work. The
            # background pass is the one that dies in that race (it holds the longer
            # transaction), which would leave the backlog permanently undrained —
            # precisely the failure INDEX_STALE exists to surface.
            if foreground and reindex_lock_held():
                return 0

            root = vault.vault_root()
            conn = _connect()
            try:
                # Set when the whole corpus must be re-embedded under a new slice
                # recipe. Nothing is deleted for it; every row is simply treated as
                # missing so it gets replaced in place.
                rebuilding = False
                stored = stored_text_recipe(conn)
                if stored != _text_recipe_id():
                    if _index_is_empty(conn):
                        # Nothing to invalidate. Stamp now — an index that is never
                        # stamped looks permanently "changed", which would make every
                        # later foreground sync bail out and never index anything.
                        _stamp_recipe(conn)
                    elif foreground:
                        # Wiping mid-recall would leave the rest of the session querying
                        # a near-empty index — worse than briefly serving old-recipe
                        # vectors, which are at least self-consistent. Let an unbounded
                        # pass (reindex, MCP warmup, SessionStart kick) transition it.
                        return 0
                    elif _recipe_model(stored) != EMBED_MODEL:
                        print("brain embed: embedding model changed, rebuilding index",
                              file=sys.stderr)
                        _wipe_for_model_change(conn)
                    else:
                        # Same model, different slice recipe. Re-embed every row, but
                        # *in place*: the old wipe-then-refill committed a DELETE and
                        # then spent ~300s refilling, during which every other process
                        # read a near-empty index and silently degraded to ripgrep —
                        # and since the SessionStart kick is what performs the rebuild,
                        # the session that triggered it was precisely the one querying
                        # the gutted index. Replacing row by row keeps the index whole
                        # and queryable throughout; the vectors it serves meanwhile are
                        # from the same model, so they remain comparable.
                        print("brain embed: embedding recipe changed, re-embedding in place",
                              file=sys.stderr)
                        rebuilding = True

                recipe = _text_recipe_id()
                existing: dict[str, tuple[float, str | None]] = {}
                for path, mtime, row_recipe in conn.execute(
                    "SELECT path, mtime, recipe FROM embeddings"
                ):
                    existing[path] = (mtime, row_recipe)

                # Aged-out checkpoints drop out of `current` and are therefore
                # deleted below, alongside genuinely removed files — which is what
                # keeps the index bounded as sessions accumulate.
                current = _indexable(root)

                stale = [p for p in existing if p not in current]
                if stale:
                    conn.executemany("DELETE FROM embeddings WHERE path = ?", ((p,) for p in stale))
                    _bump_vector_epoch(conn)
                    conn.commit()

                pending: list[tuple[str, float]] = []
                for key, mtime in current.items():
                    prior = existing.get(key)
                    stale_row = prior is None or _mtime_changed(mtime, prior[0])
                    # A rebuild replaces the rows still carrying the superseded
                    # recipe, however fresh their mtime — and *only* those. Rows a
                    # previous, interrupted pass already re-embedded carry the
                    # current recipe and are skipped, which is what makes a
                    # rebuild resumable instead of restarting from zero.
                    if rebuilding and prior is not None and prior[1] != recipe:
                        stale_row = True
                    if stale_row:
                        if foreground and vault.is_session_path(_key_path(key, root), root):
                            continue
                        pending.append((key, mtime))

                # Hand-written memories before checkpoints, newest first within each
                # group. Only bites on unbounded passes (a foreground one has already
                # dropped every checkpoint above), where it still matters: an
                # interrupted reindex should have finished the memories first.
                pending.sort(
                    key=lambda pm: (vault.is_session_path(_key_path(pm[0], root), root), -pm[1])
                )

                done = 0
                truncated = False
                # Files this pass could not read. Reported once at the end rather
                # than per file, and never raised: until 2026-09-01 this loop
                # caught only OSError, and UnicodeDecodeError is a ValueError, so
                # one cp1252 note escaped sync() entirely — every foreground
                # recall fell back to ripgrep, `brain reindex` crashed, and the
                # SessionStart-spawned child died silently on DEVNULL. Worse,
                # chunks run newest-first and the failing chunk never committed,
                # so nothing older than that note was ever indexed again.
                skipped: list[tuple[str, BaseException]] = []
                for i in range(0, len(pending), cls.SYNC_CHUNK):
                    # `and done` guarantees forward progress even on a zero budget.
                    if deadline is not None and done and time.monotonic() >= deadline:
                        truncated = True
                        break
                    batch: list[tuple[str, float, str]] = []
                    for key, mtime in pending[i:i + cls.SYNC_CHUNK]:
                        try:
                            batch.append((key, mtime, embed_text(_key_path(key, root))))
                        except (OSError, ValueError) as e:
                            skipped.append((key, e))
                            continue
                    if not batch:
                        continue
                    vectors = _EMBEDDER.embed_many([t for (_, _, t) in batch])
                    conn.executemany(
                        "INSERT INTO embeddings(path, mtime, vector, recipe) VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime, "
                        "vector=excluded.vector, recipe=excluded.recipe",
                        [(pa, mt, _vec_to_blob(v), recipe)
                         for (pa, mt, _), v in zip(batch, vectors)],
                    )
                    _bump_vector_epoch(conn)
                    # Commit per chunk, not once at the end: a time-boxed pass must
                    # keep its progress or successive recalls redo the same work.
                    conn.commit()
                    done += len(batch)
                    if not foreground:
                        # Heartbeat. Unbounded passes are the ones that hold the
                        # reindex lock (the CLI and the MCP warmup take it; a
                        # foreground pass never does), and a lock that is not
                        # touched looks abandoned at REINDEX_LOCK_STALE_S however
                        # alive its owner is. A no-op unless this pid owns it.
                        _heartbeat_reindex_lock()

                if skipped:
                    key0, err0 = skipped[0]
                    print(
                        f"brain embed: skipped {len(skipped)} unreadable file(s), "
                        f"e.g. {key0}: {err0}",
                        file=sys.stderr,
                    )

                if rebuilding and not truncated:
                    # Stamp only once every row carries the new recipe. Stamping up
                    # front (as the wipe-first version did) would make an interrupted
                    # rebuild look complete, stranding the un-re-embedded remainder in
                    # the old recipe forever — the mtime check cannot see the
                    # difference, so nothing would ever come back for them.
                    _stamp_recipe(conn)

                return done
            finally:
                conn.close()
        finally:
            _SYNC_LOCK.release()

    @classmethod
    def backlog(cls, timeout: float = SQLITE_READ_TIMEOUT_S) -> int:
        """Count files whose embedding is missing or stale.

        Stat-only — no model load, no embedding — so doctor and the session-start
        hook can call it to decide whether a reindex is worth kicking off.

        Raises IndexBusy when another process holds the write lock past `timeout`:
        the backlog is then unknown, and 0 would read as "up to date". Any other
        read failure still returns 0 (a missing or unreadable index is somebody
        else's finding).
        """
        try:
            root = vault.vault_root()
        except Exception:
            return 0
        idx = root / ".index" / "embeddings.sqlite"
        if not idx.exists():
            return len(_indexable(root))
        existing: dict[str, float] = {}
        try:
            conn = _connect_ro(timeout)
            try:
                for path, mtime in conn.execute("SELECT path, mtime FROM embeddings"):
                    # Normalize as we read: this connection is read-only and never
                    # migrates, so without it a pre-migration index would report
                    # every file missing and kick a pointless full reindex.
                    existing[_normalize_key(path, root)] = mtime
            finally:
                conn.close()
        except sqlite3.DatabaseError as e:
            if _is_lock_error(e):
                raise IndexBusy(str(e)) from e
            return 0
        n = 0
        for path, mtime in _indexable(root).items():
            prior = existing.get(path)
            if prior is None or _mtime_changed(mtime, prior):
                n += 1
        return n

    @classmethod
    def upsert(cls, path: Path) -> None:
        """Single-file upsert. Silently no-ops if the embedder is unavailable."""
        try:
            text = embed_text(Path(path))
            mtime = Path(path).stat().st_mtime
            vec = _EMBEDDER.embed_one(text)
        except (OSError, ValueError, EmbedUnavailable):
            # ValueError covers UnicodeDecodeError: a save must never fail on
            # the index's account, whatever the note's bytes are.
            return
        root = vault.vault_root()
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO embeddings(path, mtime, vector, recipe) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime, "
                "vector=excluded.vector, recipe=excluded.recipe",
                (_index_key(Path(path), root), mtime, _vec_to_blob(vec), _text_recipe_id()),
            )
            _bump_vector_epoch(conn)
            conn.commit()
        finally:
            conn.close()

    @classmethod
    def delete(cls, path: Path) -> None:
        root = vault.vault_root()
        conn = _connect()
        try:
            conn.execute(
                "DELETE FROM embeddings WHERE path = ?",
                (_index_key(Path(path), root),),
            )
            _bump_vector_epoch(conn)
            conn.commit()
        finally:
            conn.close()

    @classmethod
    def _normalized_matrix(cls, project_filter: str | None):
        """Load, filter, and cache the normalized vector matrix.

        Read-only: this used to open a writer connection, which (until the commit
        in `_connect()` landed) held the RESERVED lock for the whole BLOB read and
        serialised every concurrent recall behind it. A query has no business with
        the write lock at all; a missing index simply has no vectors.
        """
        import numpy as np

        try:
            conn = _connect_ro()
        except sqlite3.OperationalError:
            if not _index_path().exists():
                return [], None
            raise
        # A row whose BLOB is not EMBED_DIM float32s is skipped, counted, and
        # reported: np.vstack would otherwise raise, and vector search would be off
        # for every recall until that one row was rewritten.
        expected_len = EMBED_DIM * 4
        skipped = 0
        try:
            row = conn.execute("SELECT COUNT(*), COALESCE(MAX(mtime), 0) FROM embeddings").fetchone()
            # The epoch is what makes this key able to see a vector change that left
            # the row set alone — a recipe rebuild, or the path-format migration.
            key = (str(_index_path()), project_filter, row[0], row[1], _vector_epoch(conn))
            with _MATRIX_LOCK:
                if _MATRIX_CACHE["key"] == key and _MATRIX_CACHE["mat"] is not None:
                    return _MATRIX_CACHE["paths"], _MATRIX_CACHE["mat"]

            # Relative inside the index, absolute at the API boundary: query()'s
            # callers resolve and stat these, so a vault-relative string would
            # silently resolve against the process cwd.
            root = vault.vault_root()
            paths: list[str] = []
            vectors: list = []
            # Not `key` — that name holds the cache signature above, and shadowing it
            # here silently stored the last row's path as the cache key, so every
            # lookup compared a str against a tuple and missed.
            for row_key, blob in conn.execute("SELECT path, vector FROM embeddings"):
                if blob is None or len(blob) != expected_len:
                    skipped += 1
                    continue
                p = _key_path(row_key, root)
                if project_filter and not vault.path_in_project(p, project_filter, root):
                    continue
                paths.append(str(p))
                vectors.append(_blob_to_vec(blob))
        finally:
            conn.close()

        if skipped:
            print(
                f"brain embed: skipped {skipped} index row(s) with a malformed vector "
                f"(expected {expected_len} bytes); `brain reindex` rewrites them",
                file=sys.stderr,
            )

        if not paths:
            with _MATRIX_LOCK:
                _MATRIX_CACHE.update(key=key, paths=paths, mat=None)
            return paths, None

        mat = np.vstack(vectors)
        norms = np.linalg.norm(mat, axis=1)
        norms[norms == 0] = 1.0
        mat = mat / norms[:, None]
        with _MATRIX_LOCK:
            _MATRIX_CACHE.update(key=key, paths=paths, mat=mat)
        return paths, mat

    @classmethod
    def malformed_vector_rows(cls, timeout: float = SQLITE_READ_TIMEOUT_S) -> int:
        """Rows whose vector is not EMBED_DIM float32s — skipped by every query.

        One SQL count, no BLOB read, for doctor's vector-index check. A missing
        index has none. Raises IndexBusy on a locked index, like backlog().
        """
        try:
            conn = _connect_ro(timeout=timeout)
        except sqlite3.OperationalError as e:
            if not _index_path().exists():
                return 0
            if _is_lock_error(e):
                raise IndexBusy(str(e)) from e
            raise
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM embeddings WHERE vector IS NULL OR length(vector) != ?",
                (EMBED_DIM * 4,),
            ).fetchone()
        except sqlite3.OperationalError as e:
            if _is_lock_error(e):
                raise IndexBusy(str(e)) from e
            raise
        finally:
            conn.close()
        return int(row[0])

    @classmethod
    def query(
        cls,
        text: str,
        top_k: int = 10,
        type_filter: str | None = None,
        project_filter: str | None = None,
    ) -> list[tuple[str, float]]:
        """Return up to top_k (path, score) tuples ranked by cosine similarity."""
        import numpy as np

        q_vec = _EMBEDDER.embed_one(text)
        q = np.asarray(q_vec, dtype="float32")
        q_norm = float(np.linalg.norm(q))
        if q_norm == 0.0:
            return []
        q /= q_norm

        paths, mat = cls._normalized_matrix(project_filter)
        if mat is None:
            return []

        scores = mat @ q
        order = np.argsort(-scores)
        results: list[tuple[str, float]] = []
        for idx in order:
            path = paths[idx]
            if type_filter:
                t = vault.read_frontmatter_type(Path(path))
                if t != type_filter:
                    continue
            results.append((path, float(scores[idx])))
            if len(results) >= top_k:
                break
        return results
