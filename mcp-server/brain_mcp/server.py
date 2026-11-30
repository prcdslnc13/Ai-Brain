"""Brain MCP server (stdio transport).

Exposes the Ai-Brain vault as a small, typed tool surface that any MCP-capable client
(Claude Code, LMStudio, Open WebUI, msty, etc.) can call.
"""

from __future__ import annotations

import asyncio
import atexit
import json
import math
import os
import sys
import threading

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool, ToolAnnotations

from . import doctor, render, vault

# Permission hints for MCP-aware clients (e.g. claw-code) that gate tool calls
# by mode. Read-only memory operations should run without elevation; write
# operations should require WorkspaceWrite; brain_forget is destructive and
# should require explicit DangerFullAccess approval.
_READ_ONLY = ToolAnnotations(readOnlyHint=True, idempotentHint=True)
_WRITE = ToolAnnotations(readOnlyHint=False, idempotentHint=False)
_DESTRUCTIVE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True
)

server: Server = Server("brain")


@server.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="brain_session_start",
            description=(
                "Load the standard session preload bundle from the vault: index, user profile, "
                "all feedback, and (if a project is given) the project overview + most recent "
                "session checkpoint. Idempotent and cheap. Call this at the start of every conversation "
                "if your environment didn't already inject the bundle."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {
                        "type": "string",
                        "description": "basename of the project directory (e.g. 'MyProject'). Optional.",
                    },
                    "budget_kb": {
                        "type": "number",
                        "description": (
                            "Cap the bundle at this many kilobytes (roughly 400 tokens per KB "
                            "once wrapped in this tool's JSON). "
                            "Pass a smaller value when your context window is small. Optional; "
                            "it can lower the server's configured budget but never raise it."
                        ),
                    },
                    "slim": {
                        "type": "boolean",
                        "description": (
                            "Leave out the project overview and the latest session checkpoint. "
                            "Optional, default false."
                        ),
                    },
                },
            },
            annotations=_READ_ONLY,
        ),
        Tool(
            name="brain_recall",
            description=(
                "Search the vault for memories matching a query. Use this proactively whenever the user "
                "mentions a project, person, tool, or topic you might already know about. Returns short "
                "previews (default 3 hits); if a hit matters, recall again with full_body=true and a "
                "tighter query. Session checkpoints are excluded unless include_sessions=true. All "
                "result sizes are server-capped."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "type": {
                        "type": "string",
                        "enum": ["user", "feedback", "project", "reference"],
                        "description": "optional filter by memory type",
                    },
                    "project": {
                        "type": "string",
                        "description": "optional filter to a specific project basename",
                    },
                    "top_k": {
                        "type": "integer",
                        "description": "max hits to return (default 3, server-capped).",
                        "default": 3,
                    },
                    "full_body": {
                        "type": "boolean",
                        "description": "return full bodies (still capped) instead of ~300-char previews.",
                        "default": False,
                    },
                    "include_sessions": {
                        "type": "boolean",
                        "description": "include session checkpoint files in results (default false).",
                        "default": False,
                    },
                },
                "required": ["query"],
            },
            annotations=_READ_ONLY,
        ),
        Tool(
            name="brain_save",
            description=(
                "Write a memory to the vault. Call this proactively whenever you learn something that "
                "matches the auto-memory taxonomy. ALL THREE fields 'type', 'name', and 'content' are "
                "required. Do NOT save code patterns, git history, ephemeral state, or things derivable "
                "from the current code."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "type": {
                        "type": "string",
                        "enum": ["user", "feedback", "project", "reference"],
                        "description": (
                            "REQUIRED. Pick exactly one: "
                            "'user' = facts about the user (role, preferences, expertise); "
                            "'feedback' = a behavior rule from the user (corrections or validated approaches); "
                            "'project' = ongoing project context (decisions, deadlines, stakeholders) — "
                            "also requires the 'project' field; "
                            "'reference' = pointer to an external system (Linear project, Slack channel, etc)."
                        ),
                    },
                    "name": {
                        "type": "string",
                        "description": (
                            "REQUIRED. Short title for the memory, 3-8 words. Will be slugified for the "
                            "filename (e.g. 'Prefer Rust over Go' becomes 'prefer-rust-over-go.md')."
                        ),
                    },
                    "content": {
                        "type": "string",
                        "description": (
                            "REQUIRED. The memory body in plain markdown. For 'feedback' and 'project' "
                            "types, structure as: the rule/fact, then a 'Why:' line, then a "
                            "'How to apply:' line. Frontmatter is added automatically — do not include it."
                        ),
                    },
                    "project": {
                        "type": "string",
                        "description": (
                            "REQUIRED when type='project'. The basename of the project DIRECTORY "
                            "(e.g. 'Ai-Brain' for ~/src/Ai-Brain), NOT a category or topic name. "
                            "OPTIONAL for type='feedback': set it when the rule only applies to one "
                            "project — the rule then preloads only in that project's sessions. Omit "
                            "for feedback that should apply everywhere, and always for 'user'/'reference'."
                        ),
                    },
                },
                "required": ["type", "name", "content"],
            },
            annotations=_WRITE,
        ),
        Tool(
            name="brain_list",
            description=(
                "Enumerate memories (paths + one-line descriptions, no bodies), optionally "
                "filtered by type and/or project. All fields are optional."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "type": {
                        "type": "string",
                        "enum": ["user", "feedback", "project", "reference"],
                        "description": "Optional. Filter to one memory type. Omit to list every type.",
                    },
                    "project": {
                        "type": "string",
                        "description": (
                            "Optional. Project directory basename (e.g. 'Ai-Brain') to filter results "
                            "to one project's memories. Only meaningful with type='project'."
                        ),
                    },
                    "include_sessions": {
                        "type": "boolean",
                        "description": "include session checkpoint files (default false).",
                        "default": False,
                    },
                },
            },
            annotations=_READ_ONLY,
        ),
        Tool(
            name="brain_forget",
            description=(
                "Delete a memory file. Use the 'path' value from a prior brain_recall or brain_list "
                "result; relative paths are resolved against the vault root."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": (
                            "REQUIRED. Path to the memory file to delete. Use the value from a prior "
                            "brain_recall result (e.g. 'Brain/user/profile.md')."
                        ),
                    },
                },
                "required": ["path"],
            },
            annotations=_DESTRUCTIVE,
        ),
        Tool(
            name="brain_checkpoint",
            description=(
                "Write a session checkpoint for a project. Call this at the end of a meaningful work "
                "session — when the user signals completion, when you finish a multi-step task, or when "
                "context is about to be lost. Both 'project' and 'summary' are required."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {
                        "type": "string",
                        "description": (
                            "REQUIRED. Project directory basename (e.g. 'Ai-Brain') — NOT a category. "
                            "If unsure, use the basename of the current working directory."
                        ),
                    },
                    "summary": {
                        "type": "string",
                        "description": (
                            "REQUIRED. Plain markdown summary of the session. Cover: what was "
                            "attempted, what worked, what failed, decisions made, open threads."
                        ),
                    },
                },
                "required": ["project", "summary"],
            },
            annotations=_WRITE,
        ),
        Tool(
            name="brain_stats",
            description=(
                "Report vault telemetry: counts, index size, oldest active checkpoint. "
                "Useful for health checks."
            ),
            inputSchema={"type": "object", "properties": {}},
            annotations=_READ_ONLY,
        ),
        Tool(
            name="brain_doctor",
            description=(
                "Run health checks on the Brain setup: BRAIN_VAULT env, vault structure, "
                "Obsidian Sync conflict files, vector index integrity, editable-install "
                "detection, fastembed availability, checkpoint freshness. Returns a list "
                "of findings with severity ok/info/warn/error. Use this when the user "
                "reports the Brain feels stale or broken."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {
                        "type": "string",
                        "description": "optional project basename for the stale-checkpoint check.",
                    }
                },
            },
            annotations=_READ_ONLY,
        ),
    ]


def _ok(payload) -> list[TextContent]:
    return [TextContent(type="text", text=json.dumps(payload, default=str))]


def _text(markdown: str) -> list[TextContent]:
    return [TextContent(type="text", text=markdown)]


def _err(msg: str) -> list[TextContent]:
    return [TextContent(type="text", text=json.dumps({"error": msg}))]


_FALSE_STRINGS = frozenset({"", "0", "false", "no", "off", "n", "f"})
_TRUE_STRINGS = frozenset({"1", "true", "yes", "on", "y", "t"})


def _as_bool(val, default: bool = False) -> bool:
    """A boolean tool argument, read the way the client meant it.

    The schema says boolean, but MCP clients (local models especially) send
    "false" as a string, and `bool("false")` is True — so `full_body: "false"`
    turned full bodies *on*. Every bool argument in this module goes through
    here; a test fails on `bool(args...)`. Unrecognised strings fall back to
    `default` rather than guessing.
    """
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        s = val.strip().lower()
        if s in _FALSE_STRINGS:
            return False
        if s in _TRUE_STRINGS:
            return True
    return default


class _BadArg(ValueError):
    pass


def _top_k_arg(val) -> int | None:
    """`top_k` as an int, or None for "use the default" (render clamps both)."""
    if val is None:
        return None
    if isinstance(val, bool):
        raise _BadArg("top_k must be an integer")
    try:
        if isinstance(val, str):
            return int(val.strip())
        if isinstance(val, float) and not val.is_integer():
            raise ValueError
        return int(val)
    except (TypeError, ValueError):
        raise _BadArg("top_k must be an integer") from None


# One tool call at a time, as before. The vault and embedding code were written for
# one caller per process (module-level caches, a lazily built embedder), and the
# move below is about keeping the event loop free, not about running tools in
# parallel. A threading lock, not an asyncio one: an asyncio.Lock binds to the
# first loop that contends for it, and tests drive this module from many loops.
_TOOL_LOCK = threading.Lock()


def _call_tool_locked(name: str, arguments: dict | None) -> list[TextContent]:
    with _TOOL_LOCK:
        return _call_tool_sync(name, arguments)


@server.call_tool()
async def call_tool(name: str, arguments: dict | None) -> list[TextContent]:
    """Run the tool in a worker thread so the stdio loop keeps serving.

    Every tool is synchronous file and sqlite work, and a recall can spend up to
    `BRAIN_SYNC_MAX_SECONDS` (5 s) embedding a backlog slice. Run on the loop, that
    froze the whole server for the duration: no ping answered, no cancellation
    read, no `tools/list` for a client that asked meanwhile. The SDK already
    dispatches each request as its own task, so only the blocking had to move.
    """
    return await asyncio.to_thread(_call_tool_locked, name, arguments)


def _call_tool_sync(name: str, arguments: dict | None) -> list[TextContent]:
    args = arguments or {}
    try:
        if name == "brain_session_start":
            # Item contents arrive already defanged, and the bundle carries
            # `trust_notice` + `fence` so a client assembling its own prompt renders
            # the same boundary the hooks do (ROADMAP 3F).
            #
            # The operator's budget is a ceiling: a model may ask for less (its own
            # window is the one thing it knows), never for more than the config
            # sized for it.
            budget_kb = vault.mcp_budget_kb()
            if args.get("budget_kb") is not None:
                try:
                    requested = float(args["budget_kb"])
                except (TypeError, ValueError):
                    return _err("budget_kb must be a number of kilobytes")
                if not math.isfinite(requested) or requested <= 0:
                    return _err("budget_kb must be a positive number of kilobytes")
                budget_kb = min(budget_kb, requested)
            return _ok(vault.session_start_bundle(
                args.get("project"), budget_kb=budget_kb,
                slim=_as_bool(args.get("slim"))))
        if name == "brain_recall":
            try:
                top_k = _top_k_arg(args.get("top_k"))
            except _BadArg as e:
                return _err(str(e))
            payload = render.recall_payload(
                query=args["query"],
                mtype=args.get("type"),
                project=args.get("project"),
                top_k=top_k,
                full_body=_as_bool(args.get("full_body")),
                include_sessions=_as_bool(args.get("include_sessions")),
            )
            return _text(render.render_recall(payload))
        if name == "brain_save":
            result = vault.save_memory(
                mtype=args["type"],
                name=args["name"],
                content=args["content"],
                project=args.get("project"),
            )
            vault.record_save_event("save", "mcp", result.path)
            payload: dict = {"saved": str(result.path), "overwrote": result.overwrote}
            if result.overwrote:
                payload["previous_version"] = (
                    str(result.previous_version) if result.previous_version else None
                )
            if result.unchanged:
                payload["unchanged"] = True
            return _ok(payload)
        if name == "brain_list":
            payload = render.list_payload(
                mtype=args.get("type"),
                project=args.get("project"),
                include_sessions=_as_bool(args.get("include_sessions")),
            )
            return _text(render.render_list(payload))
        if name == "brain_forget":
            path, version = vault.forget_memory_archived(args["path"])
            return _ok({"forgot": str(path), "archived": str(version)})
        if name == "brain_checkpoint":
            path = vault.write_checkpoint(args["project"], args["summary"])
            vault.record_save_event("checkpoint", "mcp", path)
            return _ok({"checkpoint": str(path)})
        if name == "brain_stats":
            return _ok(vault.stats())
        if name == "brain_doctor":
            findings = doctor.check(args.get("project"))
            return _ok({
                "worst_severity": doctor.worst_severity(findings),
                "findings": findings,
            })
        return _err(f"unknown tool: {name}")
    except Exception as e:
        return _err(f"{type(e).__name__}: {e}")


def _background_embed_warmup() -> None:
    """Pre-load the embedding model and sync the index in a background thread.

    MCP clients (LMStudio, Claude Code) launch the server as a fresh process per
    session; the on-disk HF cache primed by `brain-setup.py` doesn't carry over
    in-memory model weights, so the first foreground `brain_recall` would otherwise
    pay the full 5-10s ONNX load and exceed per-tool timeouts. Doing the load
    eagerly at startup means the model is hot by the time a tool call arrives.
    """
    if os.environ.get("BRAIN_EMBED", "1") == "0":
        return
    try:
        from . import embed
        # Take the cross-process reindex lock like `brain reindex` does. This was the
        # one unbounded sync that didn't, so an MCP server starting while a
        # SessionStart-spawned reindex was draining the backlog had both processes
        # embedding the same files and contending for the write lock. `sync()` only
        # checks the lock on its *foreground* path, so nothing else stopped it.
        if not embed.acquire_reindex_lock():
            return
        # This thread is a daemon, so an interpreter exit mid-sync (the client
        # closing stdin ends run()) kills it without running the `finally` below,
        # and the lock outlived the process. atexit runs on that normal exit;
        # release checks pid ownership, so a late or duplicate call is harmless.
        # A hard kill skips both — _lock_state's dead-owner rule covers that.
        atexit.register(embed.release_reindex_lock)
        try:
            # Off the critical path already — take the whole backlog, not the
            # 5s foreground slice a recall would get.
            embed.EmbedIndex.sync(budget_seconds=0)
        finally:
            embed.release_reindex_lock()
            atexit.unregister(embed.release_reindex_lock)
    except Exception as e:
        print(f"brain embed background warmup: {e}", file=sys.stderr)


def _preload_native_modules() -> None:
    """Import the native-extension modules before the stdio reader starts.

    Tools run in worker threads (see `call_tool`) while the transport's reader
    thread sits in a blocking read on stdin. On Windows, loading numpy's extension
    DLL in one thread while another has a read pending on the stdin pipe blocks
    until that read completes, and an MCP client waiting on a tool result sends
    nothing more, so the first recall hung indefinitely (reproduced 2026-10-01).
    The old on-the-loop handler never hit it, because a blocked loop never issued
    the next read. Imported here, once, before any read is pending, it costs
    about a second at startup. `embed` goes first so its module-top cache and
    timeout pins precede the fastembed import, as they must.
    """
    try:
        import numpy  # noqa: F401
    except Exception as e:
        print(f"brain preload: numpy: {e}", file=sys.stderr)
    if os.environ.get("BRAIN_EMBED", "1") == "0":
        return
    try:
        from . import embed  # noqa: F401
        import fastembed  # noqa: F401
    except Exception as e:
        print(f"brain preload: fastembed: {e}", file=sys.stderr)


async def run() -> None:
    _preload_native_modules()
    threading.Thread(target=_background_embed_warmup, daemon=True).start()
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())
