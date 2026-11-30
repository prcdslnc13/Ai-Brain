#!/usr/bin/env python3
"""Antigravity CLI PreInvocation hook: the save-signal nudge.

The agy counterpart of hooks/user_prompt_submit.py. agy has no prompt-submit
event; PreInvocation fires before *every* model call, and `invocationNum == 0`
marks the first call of a turn, so the nudge is injected only then -- once per
user message, as in Claude Code. Detection is `_savesig.is_save_signal`, the
same regexes; the wording is `_savesig.AGY_NUDGE_TEXT`, which names the
`brain_save` MCP tool the agy model actually has. `BRAIN_NUDGE=0` disables.
Stateless.
"""

from __future__ import annotations

import sys

import _agy
from _agy import inject, int_field, str_field


def _user_text(raw: str) -> str:
    """What the user typed. agy's payload carries it bare today, but strip the
    transcript's `<USER_REQUEST>` wrapper and trailing metadata blocks if they
    ever appear, so agy's own text cannot trip the signal."""
    try:
        from brain_mcp.transcript import antigravity_user_text
    except Exception:
        return raw
    return antigravity_user_text(raw)


def build(payload: dict) -> dict:
    if int_field(payload, "invocationNum") != 0:
        return {}
    from _savesig import AGY_NUDGE_TEXT, is_save_signal, nudge_enabled
    if not nudge_enabled():
        return {}
    text = _user_text(str_field(payload, "lastUserInput") or "")
    if not is_save_signal(text):
        return {}
    return inject([AGY_NUDGE_TEXT])


if __name__ == "__main__":
    _agy.run(build)
    sys.exit(0)
