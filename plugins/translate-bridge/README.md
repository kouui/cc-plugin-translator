# translate-bridge

Mirror one Claude Code session into a **dedicated interactive session that
translates it into a target language in real time** — without degrading the
working session and without triggering programmatic (`claude -p`) billing.

- **Session A** does real work in any language (keep the model sharp, save tokens).
- **Session B** is a dedicated interactive Claude Code session (run it on Haiku)
  that auto-mirrors A's content, translated into your target language, in its own
  TUI.

Delivery rides Claude Code's **native, file-backed agent-team message
injection** — no `claude -p`, no tmux, no polling on the model side. Because B is
a normal interactive session, its translation turns draw the **subscription
quota**, not the metered programmatic credit pool.

## How it works

```
Session A (real work)                         Session B (translator, Haiku)
  │ appends to its transcript jsonl              ▲ injected turns at idle boundary
  ▼                                              │
xbridge daemon (shared, single process) ────────┘
  • tails A's ~/.claude/projects/**/<id>.jsonl incrementally
  • filters translatable units (assistant text + user text; skips tools/thinking)
  • appends a message to B's native team lead inbox:
      ~/.claude/teams/session-<B-id8>/inboxes/team-lead.json
  • the native runtime injects it into B, which translates per its contract
```

A `SessionStart` hook re-injects B's translation contract after an autocompact,
gated by a per-session file so it is a no-op for every other session.

## Install

Add the marketplace and install the plugin:

```
/plugin marketplace add <path-or-git-url-to-this-repo>
/plugin install translate-bridge@kouui-translate
```

Requires `uv` on PATH and Claude Code ≥ v2.1.9 (for `${CLAUDE_SESSION_ID}`
substitution in skills).

## Usage

1. Open a new Claude Code session **B** (set its model to Haiku to minimize cost).
2. In B, run the skill, optionally naming the target language:

   ```
   /translate-bridge Japanese
   ```

3. B lists candidate source sessions, you pick **A**, and B registers the route.
4. As A works, its assistant/user text appears translated in B within ~1s.

The shared daemon serves many routes (A1→B1, A2→B2, …) and is started
automatically on first use.

## CLI (for reference)

The skill drives this; you rarely call it directly.

```
xbridge.py daemon ensure | status | stop | run
xbridge.py sessions
xbridge.py register --target-session <B-id> --source <A-id> --lang <lang>
xbridge.py ls
xbridge.py unregister <route-id>
xbridge.py send-test --target-session <id> --text "..."   # smoke test
```

Environment overrides: `CLAUDE_HOME` (state root, for tests), `XBRIDGE_SOCK`
(daemon socket path, for long `$HOME` or test isolation).

## Scope & limitations (POC)

- **In scope:** assistant text + user plain text. Multiple routes, one shared
  daemon, contract persistence across autocompact.
- **Out of scope (for now):** subagent (sidechain) traffic, semantic
  summarization of long bash commands.
- **Known race:** the runtime drains the inbox without honoring our filelock, so
  a rare duplicate or dropped translation line is possible — acceptable for a
  translation side-channel. See the docstring in `scripts/xbridge.py`.
- **No historical backfill:** a route translates only content produced after it
  is registered.
