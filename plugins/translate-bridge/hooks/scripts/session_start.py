#!/usr/bin/env -S uv run --no-project --script
# /// script
# requires-python = ">=3.9"
# ///
"""translate-bridge SessionStart hook.

Globally registered but file-gated: it re-injects the per-session translation
contract written by `xbridge register`. For any session that never ran the
translate-bridge skill, the contract file is absent and this hook is a no-op,
so it is harmless for normal sessions.

The contract lives at ~/.claude/xbridge/<session_id>/session_start_instruction.txt
(keyed by the FULL session id). SessionStart stdout is added to the session
context on exit code 0, which is exactly how we restore the contract after an
autocompact wipes it.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

# Session ids are UUIDs; refuse anything that could escape the xbridge dir when
# joined into a path (defense-in-depth; the input is runtime-provided/trusted).
_SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9-]+$")


def main() -> None:
    try:
        data = json.load(sys.stdin)
    except (ValueError, OSError):
        return
    session_id = data.get("session_id") if isinstance(data, dict) else None
    if not session_id or not _SAFE_SESSION_RE.match(session_id):
        return

    claude_home = Path(os.environ.get("CLAUDE_HOME", Path.home() / ".claude"))
    contract = claude_home / "xbridge" / session_id / "session_start_instruction.txt"
    if not contract.exists():
        return  # not a translate-bridge session -> no-op

    try:
        text = contract.read_text(encoding="utf-8")
    except OSError:
        return

    # Echo the session id (handy for the user / as an identity fallback) then the
    # contract, as additionalContext injected into the session.
    additional = f"session_id={session_id}\n\n{text}"
    out = {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": additional,
        }
    }
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
