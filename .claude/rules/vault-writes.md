---
paths:
  - "mcp-server/brain_mcp/vault.py"
  - "mcp-server/brain_mcp/cli.py"
  - "mcp-server/brain_mcp/server.py"
  - "mcp-server/brain_mcp/compact.py"
  - "mcp-server/brain_mcp/transcript.py"
  - "mcp-server/brain_mcp/render.py"
  - "hooks/*.py"
  - "mcp-server/tests/test_save_*.py"
  - "mcp-server/tests/test_checkpoint_*.py"
  - "mcp-server/tests/test_compact_rollups.py"
  - "mcp-server/tests/test_project_path_safety.py"
  - "mcp-server/tests/test_memory_path_predicate.py"
  - "mcp-server/tests/test_payload_caps.py"
  - "mcp-server/tests/test_vault_line_endings.py"
---

# Rules: writing to the vault

Each rule has a case history in `docs/GOTCHAS.md` under the same lead phrase: what
happened, what was measured, and why the fix has the shape it has. Read that entry before
changing anything a rule guards.

- **A `project` value is a directory basename and nothing else.** `vault.validate_project_name()`
  is the predicate (a blacklist, not a whitelist), `vault.project_dir()` the only path builder,
  `vault.projects_root()` the only enumerator. Hooks take the directory from `_common.project_dir()`
  (`CLAUDE_PROJECT_DIR` first; the payload's `cwd` follows `cd`). `project_basename()` returns None and never raises;
  doctor downgrades to `PROJECT_NAME_INVALID`; the CLI exits 2; the MCP server returns an error
  result. A test fails on any direct join under `"projects"`.
- **Checkpoint filenames are claimed with `O_EXCL`** (`_reserve_checkpoint_path`), to the second,
  with a zero-padded `_02` disambiguator (underscore so it sorts after `.`). The reservation is a
  real empty `.md`, unlinked on a failed write. `_atomic_write` temp names carry pid + counter and
  never end in `.md`.
- **Frontmatter is built with `vault._frontmatter()` and written with `vault._atomic_write()`**,
  never f-strings + `write_text`. Every text write into the vault pins `newline="\n"`; text mode
  on Windows writes CRLF otherwise (`test_vault_line_endings.py`). The CLI forces UTF-8 on stdio; `--project` filtering uses
  `vault.path_in_project()`. Doctor flags `MALFORMED_FRONTMATTER`.
- **`vault.is_memory_path()` is the only answer to "is this a memory".** Route every enumeration
  through it; a test fails on literal bookkeeping filenames elsewhere. `EXCLUDE_FILES` applies
  at the Brain root only (`user/activity.md` is a memory); exclusions compare case-folded.
- **Path predicates test components inside the vault, never `Path(p).parts`.** Use
  `vault.brain_rel_parts()`, `is_memory_path(p, root)`, `path_in_project`, `is_session_path`;
  a vault under a folder named `archive`/`sessions`/`projects/x` must behave like any other
  (`test_vault_location_invariance.py`).
- **Caller text is LF-normalised on the way in** (`vault._lf()` in `_render_memory` and
  `write_checkpoint`), and one bad file costs one entry on every read surface
  (`test_malformed_memory_files.py`).
- **`brain list` is capped, round-robin across types.** Don't simplify it to a slice — path order
  dropped whole categories. Omissions are reported with the filters that would narrow them.
- **Recall/list output is capped; don't remove the caps.** `top_k` defaults to 3 and clamps at
  `BRAIN_RECALL_MAX_K` (10); `BRAIN_RECALL_PREVIEW_CHARS`, `BRAIN_RECALL_MAX_BODY_CHARS` (6000),
  `BRAIN_RECALL_MAX_TOTAL_CHARS` (20000); sessions excluded unless asked. Both frontends route
  through `render.py`.
- **`Path.resolve()` is not prefix-stable on Windows.** Compare resolved paths through
  `vault._comparable()`, always.
- **A save that replaces a memory archives the previous version** under
  `Brain/archive/versions/` (`VERSION_KEEP`=5, monotonic names) and reports it; a byte-identical
  re-save writes nothing; `slugify` transliterates via NFKD and hashes when no ASCII survives,
  and caps at `SLUG_MAX_BYTES` (200, never lower: real slugs reach 101) with a hash suffix;
  caller frontmatter is honoured only as a mapping; `forget_memory` requires a `.md` that
  `is_memory_path` accepts, and archives it to `archive/versions/` the same way before deleting;
  it refuses a symlink and acts only on the resolved in-vault file (`test_forget_symlinks.py`).
- **brain-compact buckets and ages by the date in the filename, never mtime**, merges by
  `<!-- brain-compact source: … -->` sections, reclaims fully-absorbed sources, and merges into
  existing archives. It never rolls up a project's newest checkpoint (by name). Test fixtures use
  today-relative stamps.
- **A project may not be named after a bookkeeping directory** (`EXCLUDE_DIRS`, any case):
  `validate_project_name` refuses `Archive`, `.Index`, `_SETUP`, since `is_memory_path` would
  hide everything saved there; `project_basename` turns such a cwd into no project.
- **A project name is the vault's spelling of it, not the caller's.**
  `vault.canonical_project_name()` maps a name that differs only by case from exactly one
  existing project directory onto that directory's name; `project_basename`, `project_dir` and
  every reader/writer that takes a project go through it. It compares against the directory
  listing, never `exists()`. An exact match wins; two case-variants are left alone.
