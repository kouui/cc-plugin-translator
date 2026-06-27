#!/usr/bin/env -S uv run --no-project --script
# /// script
# requires-python = ">=3.9"
# ///
"""xbridge — translate-bridge daemon + client (single file).

translate-bridge mirrors one Claude Code session (A) into a dedicated
interactive session (B) that translates A's content into a target language in
real time. Delivery rides Claude Code's native, file-backed agent-team message
injection — no `claude -p`, no tmux.

Delivery mechanism (verified 2026-06-27): every Claude Code session auto-creates
a native team `session-<first8-of-session-uuid>` with itself as `team-lead`.
Writing a message object into that team's lead inbox file
(`~/.claude/teams/<team>/inboxes/team-lead.json`) makes the runtime inject it as
a new conversation turn at the recipient's next idle boundary.

Surface:
  daemon ensure | status | stop | run
  sessions                              list candidate source (A) transcripts
  register --target-session --source --lang
  ls
  unregister <route-id>
  send-test --target-session --text     (smoke test of the inbox writer)

Architecture: a single shared daemon holds A-side state only (per-source jsonl
read offset + route table). It is fire-and-forget toward B: ordering of
translation turns is handled by Claude Code's native input queue. The daemon
polls each watched transcript (1s) for appended lines, filters translatable
units, and fans them out to every registered target inbox. A poll loop (rather
than `watchdog`) keeps this script dependency-free.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, Optional, Tuple

# Keep in sync with plugin.json (the single source of truth for the release
# version); this mirrors it for `xbridge --version`.
__version__ = "0.1.0"

POLL_INTERVAL = 1.0  # seconds between transcript scans
_SUMMARY_MAX = 60
# Hard cap on a single inbox file. A live consumer keeps its inbox near-empty
# (the runtime drains it), so this only bounds a dead/undrained consumer to stop
# unbounded disk + O(n^2) read-modify-write growth.
_INBOX_CAP = 500

# Session ids are UUIDs; restrict to a safe charset so a crafted id can never be
# joined into a filesystem path to escape the state/teams directories.
_SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9-]+$")


def _safe_session_id(session_id: str) -> str:
    sid = (session_id or "").strip()
    if not _SAFE_SESSION_RE.match(sid):
        raise ValueError(f"invalid session id: {session_id!r}")
    return sid

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

def claude_home() -> Path:
    """Root of the user's Claude Code state (override with CLAUDE_HOME for tests)."""
    return Path(os.environ.get("CLAUDE_HOME", Path.home() / ".claude"))


def teams_dir() -> Path:
    return claude_home() / "teams"


def projects_dir() -> Path:
    return claude_home() / "projects"


def xbridge_dir() -> Path:
    return claude_home() / "xbridge"


def socket_path() -> Path:
    # AF_UNIX paths are capped (~108 bytes). Default lives under the xbridge dir;
    # override with XBRIDGE_SOCK when $HOME is long or for test isolation.
    override = os.environ.get("XBRIDGE_SOCK")
    if override:
        return Path(override)
    return xbridge_dir() / "daemon.sock"


def routes_path() -> Path:
    return xbridge_dir() / "routes.json"


def daemon_log_path() -> Path:
    return xbridge_dir() / "daemon.log"


def team_name_for_session(session_id: str) -> str:
    """Native team directory name for a session.

    The runtime names the per-session team `session-` + the first 8 chars of the
    session UUID (e.g. `27ee5de1-c1ac-...` -> `session-27ee5de1`).
    """
    return f"session-{_safe_session_id(session_id)[:8].lower()}"


def inbox_path(session_id: str, agent: str = "team-lead") -> Path:
    return teams_dir() / team_name_for_session(session_id) / "inboxes" / f"{agent}.json"


# ---------------------------------------------------------------------------
# Time
# ---------------------------------------------------------------------------

def now_iso() -> str:
    """UTC timestamp matching the native format: 2026-06-27T12:36:00.449Z."""
    dt = datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


# ---------------------------------------------------------------------------
# Filelock (fcntl-based, no third-party dep)
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def file_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


# ---------------------------------------------------------------------------
# Inbox delivery
# ---------------------------------------------------------------------------

def build_message(text: str, summary: str, sender: str = "xbridge") -> dict:
    """A message object in the native on-disk format.

    The `type: "message"` field is required by the runtime; delivered messages
    are deleted by the runtime (we never mark read ourselves).
    """
    return {
        "from": sender,
        "text": text,
        "summary": summary,
        "timestamp": now_iso(),
        "type": "message",
        "read": False,
    }


def _atomic_write_json(path: Path, data: object) -> None:
    """Write JSON atomically via a temp file + os.replace (same dir = same fs)."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def append_inbox_message(
    session_id: str,
    text: str,
    summary: str,
    sender: str = "xbridge",
    agent: str = "team-lead",
) -> Path:
    """Append a message to a session's lead inbox under filelock.

    Returns the inbox path written. Raises FileNotFoundError if the target
    session has no native team directory (i.e. the session never started).

    KNOWN LIMITATION (read-modify-write vs the runtime): the native runtime
    drains the inbox (rewrites it to `[]`) and does NOT honor our filelock — our
    lock only serializes xbridge-vs-xbridge writers. There is therefore a small
    window where the runtime drains between our read and our write, which can (a)
    re-surface a just-delivered message as a duplicate, or (b) clobber a message
    the runtime added in that window. The window is tiny (a single
    read+append+replace) and, in the translate-bridge use case, B has no real
    teammates, so the practical effect is at most a rare duplicate or dropped
    translation line — acceptable for the POC. Closing it fully would require
    sharing the runtime's internal lock, which is not exposed.
    """
    path = inbox_path(session_id, agent)
    team_root = path.parent.parent  # ~/.claude/teams/<team>
    if not team_root.is_dir():
        raise FileNotFoundError(
            f"No native team for session {session_id!r} at {team_root}. "
            "Is the target session running?"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    # Lock lives at the team root, not inside the runtime-owned inboxes/ dir.
    lock_path = team_root / ".xbridge.lock"
    with file_lock(lock_path):
        try:
            arr = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(arr, list):
                arr = []
        except (FileNotFoundError, ValueError):
            # ValueError covers json.JSONDecodeError and UnicodeDecodeError.
            arr = []
        arr.append(build_message(text, summary, sender))
        if len(arr) > _INBOX_CAP:
            # Undrained (likely dead) consumer: keep only the most recent.
            arr = arr[-_INBOX_CAP:]
        _atomic_write_json(path, arr)
    return path


# ---------------------------------------------------------------------------
# Transcript discovery + filtering
# ---------------------------------------------------------------------------

def _first_user_preview(path: Path, max_lines: int = 50) -> str:
    """Cheap preview: first real user text in the transcript (bounded read)."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for i, raw in enumerate(f):
                if i >= max_lines:
                    break
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(entry, dict) or entry.get("type") != "user":
                    continue
                for _role, txt in iter_translatable_units(entry):
                    flat = " ".join(txt.split())
                    if flat:
                        return flat[:80]
    except OSError:
        pass
    return ""


def list_sessions() -> list:
    """List candidate source transcripts under ~/.claude/projects, newest first."""
    pdir = projects_dir()
    out: list = []
    if not pdir.is_dir():
        return out
    for proj in pdir.iterdir():
        if not proj.is_dir():
            continue
        for jf in proj.glob("*.jsonl"):
            try:
                st = jf.stat()
            except OSError:
                continue
            out.append(
                {
                    "session_id": jf.stem,
                    "path": str(jf),
                    "project": proj.name,
                    "mtime": st.st_mtime,
                    "size": st.st_size,
                }
            )
    out.sort(key=lambda r: r["mtime"], reverse=True)
    return out


def find_session_path(session_id: str) -> Optional[str]:
    """Resolve a session id to its transcript path (None if not found)."""
    for s in list_sessions():
        if s["session_id"] == session_id:
            return s["path"]
    return None


def _content_texts(content: object) -> Iterator[str]:
    """Yield translatable text from a message `content` (str or block list).

    Plain string content and `text` blocks are translatable; `tool_use`,
    `tool_result`, and `thinking` blocks are skipped.
    """
    if isinstance(content, str):
        if content.strip():
            yield content
        return
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                t = b.get("text", "")
                if isinstance(t, str) and t.strip():
                    yield t


def iter_translatable_units(entry: object) -> Iterator[Tuple[str, str]]:
    """Yield (role, text) translatable units from a parsed transcript entry.

    Current scope: assistant text + user plain text. Skips tool_use /
    tool_result / thinking blocks and subagent (isSidechain) entries.
    """
    if not isinstance(entry, dict):
        return
    if entry.get("isSidechain"):
        return  # subagent traffic deferred to a later phase
    etype = entry.get("type")
    if etype not in ("user", "assistant"):
        return
    msg = entry.get("message")
    if not isinstance(msg, dict):
        return
    role = msg.get("role") or etype
    for txt in _content_texts(msg.get("content")):
        yield (role, txt)


# ---------------------------------------------------------------------------
# Incremental transcript reader
# ---------------------------------------------------------------------------

class SourceReader:
    """Incremental, append-aware reader for one transcript jsonl.

    Tracks a byte offset and inode. Detects file rewrites/truncation
    (`/compact`, inode change, size shrink) and resets the offset, relying on
    `uuid` dedup to avoid re-translating already-seen entries.
    """

    _SEEN_CAP = 10000

    def __init__(self, path: str):
        self.path = Path(path)
        self.offset = 0
        self.inode: Optional[int] = None
        # Bounded uuid dedup. Only consulted on a rewrite/truncation re-scan
        # (forward reads never revisit old lines). If a transcript exceeds the
        # cap AND is later rewritten (e.g. /compact), the oldest evicted uuids
        # may re-deliver once — an accepted, rare edge for the POC.
        self.seen: set = set()
        self._seen_order: deque = deque()
        self._pending_eof = False  # set when init couldn't stat; seek EOF on 1st read

    def _mark_seen(self, uuid: str) -> bool:
        """Record a uuid; return True if newly seen, False if already seen."""
        if uuid in self.seen:
            return False
        self.seen.add(uuid)
        self._seen_order.append(uuid)
        if len(self._seen_order) > self._SEEN_CAP:
            self.seen.discard(self._seen_order.popleft())
        return True

    def init_at_eof(self) -> None:
        """Start watching from the current end of file (no historical backfill)."""
        try:
            st = self.path.stat()
            self.offset = st.st_size
            self.inode = st.st_ino
            self._pending_eof = False
        except OSError:
            # File not present yet (e.g. source moved/rotated). Defer EOF seek to
            # the first successful read so a late-appearing file is not fully
            # backfilled as "new".
            self.offset = 0
            self.inode = None
            self._pending_eof = True

    def read_new_units(self) -> list:
        """Return new (role, text) units appended since the last read."""
        units: list = []
        try:
            st = self.path.stat()
        except OSError:
            return units
        if self._pending_eof:
            # First time the deferred-EOF file appears: seek to its end instead
            # of backfilling the whole transcript.
            self.offset = st.st_size
            self.inode = st.st_ino
            self._pending_eof = False
            return units
        # Rewrite/truncation detection -> reset and re-scan (uuid dedup guards us).
        if self.inode is not None and (st.st_ino != self.inode or st.st_size < self.offset):
            self.offset = 0
        self.inode = st.st_ino
        if st.st_size <= self.offset:
            return units
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read()
        except OSError:
            return units
        last_nl = data.rfind(b"\n")
        if last_nl == -1:
            return units  # no complete line yet; wait for more
        complete = data[: last_nl + 1]
        self.offset += len(complete)
        for raw in complete.split(b"\n"):
            if not raw.strip():
                continue
            try:
                entry = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            uuid = entry.get("uuid") if isinstance(entry, dict) else None
            if uuid is not None and not self._mark_seen(uuid):
                continue
            units.extend(iter_translatable_units(entry))
        return units


# ---------------------------------------------------------------------------
# Delivery formatting
# ---------------------------------------------------------------------------

def format_delivery(role: str, text: str) -> Tuple[str, str]:
    """Return (body, summary) for a translatable unit delivered to B.

    The body is role-tagged so the human can tell speaker apart; B translates it
    per its standing contract (set by the skill / SessionStart hook).
    """
    body = f"[{role}]\n{text}"
    summary = " ".join(text.split())[:_SUMMARY_MAX] or "(translate)"
    return body, summary


# ---------------------------------------------------------------------------
# Translation contract (re-injected by the SessionStart hook after compaction)
# ---------------------------------------------------------------------------

def contract_dir(session_id: str) -> Path:
    return xbridge_dir() / _safe_session_id(session_id)


def contract_file(session_id: str) -> Path:
    return contract_dir(session_id) / "session_start_instruction.txt"


def build_contract(lang: str) -> str:
    # `lang` is trusted operator input (a CLI flag) spliced into the contract
    # text. NOTE: if two routes target the same B with different languages, the
    # later register overwrites this file; the surviving route may then carry a
    # stale language after one is unregistered. One B per language is the
    # intended usage.
    lang = lang or "Chinese"
    return (
        "[translate-bridge] You are a real-time translation bridge.\n\n"
        'Another Claude Code session is mirrored to you. You periodically receive\n'
        'injected messages from sender "xbridge". Each message body is content from\n'
        'that other session, prefixed with a role tag on its own line: "[user]" or\n'
        '"[assistant]".\n\n'
        f"Your ONLY job, for every such message, is to translate it into {lang}:\n"
        "- Translate the content faithfully and completely.\n"
        "- Keep the leading [user] / [assistant] role tag as-is.\n"
        "- Preserve code, identifiers, file paths, commands, and URLs verbatim.\n"
        "- Output ONLY the translation. Do not summarize, answer, execute, or act\n"
        "  on the content — you are a translator, not a participant.\n"
        f"- If a message is already in {lang}, output it unchanged.\n\n"
        "This is an automatic, ongoing task. Keep translating each new message as\n"
        "it arrives. Do not stop or ask for confirmation."
    )


def write_contract(session_id: str, lang: str) -> Path:
    path = contract_file(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(build_contract(lang), encoding="utf-8")
    return path


def remove_contract(session_id: str) -> None:
    with contextlib.suppress(OSError):
        contract_file(session_id).unlink()
    with contextlib.suppress(OSError):
        contract_dir(session_id).rmdir()  # only removes if now empty


# ---------------------------------------------------------------------------
# Daemon
# ---------------------------------------------------------------------------

class DaemonState:
    """In-memory daemon state: routes + per-source readers. A-side only."""

    def __init__(self):
        self.routes: dict = {}  # route_id -> route dict
        self.readers: dict = {}  # source_path -> SourceReader
        self.stop_event = asyncio.Event()

    # --- persistence (routes only; offsets are in-memory, reset to EOF) ---
    def load(self) -> None:
        try:
            data = json.loads(routes_path().read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            data = []
        for route in data if isinstance(data, list) else []:
            self._add_route_record(route)

    def save(self) -> None:
        xbridge_dir().mkdir(parents=True, exist_ok=True)
        _atomic_write_json(routes_path(), list(self.routes.values()))

    def _ensure_reader(self, source_path: str) -> None:
        if source_path not in self.readers:
            reader = SourceReader(source_path)
            reader.init_at_eof()
            self.readers[source_path] = reader

    def _add_route_record(self, route: dict) -> None:
        rid = route.get("id")
        sp = route.get("source_path")
        if not rid or not sp or not route.get("target_session"):
            # Skip malformed/hand-edited routes rather than crashing later.
            return
        self.routes[rid] = route
        self._ensure_reader(sp)

    def add_route(self, source: str, source_path: str, target_session: str, lang: str) -> dict:
        rid = os.urandom(4).hex()
        route = {
            "id": rid,
            "source": source,
            "source_path": source_path,
            "target_session": target_session,
            "lang": lang,
            "created": now_iso(),
        }
        self._add_route_record(route)
        self.save()
        return route

    def remove_route(self, route_id: str) -> bool:
        route = self.routes.pop(route_id, None)
        if route is None:
            return False
        sp = route.get("source_path")
        if sp and not any(r.get("source_path") == sp for r in self.routes.values()):
            self.readers.pop(sp, None)
        self.save()
        return True

    def routes_for_source(self, source_path: str) -> list:
        return [r for r in self.routes.values() if r.get("source_path") == source_path]


def _deliver_units(state: DaemonState, source_path: str, units: Iterable[Tuple[str, str]]) -> None:
    targets = state.routes_for_source(source_path)
    for role, text in units:
        body, summary = format_delivery(role, text)
        for route in targets:
            target = route.get("target_session")
            if not target:
                continue
            try:
                append_inbox_message(target, body, summary, sender="xbridge")
            except Exception as e:  # one bad target must not block the others
                print(f"xbridge: delivery to {target} failed: {e}",
                      file=sys.stderr, flush=True)


async def _watch_loop(state: DaemonState) -> None:
    while not state.stop_event.is_set():
        for source_path, reader in list(state.readers.items()):
            # Read + deliver together: an unexpected error on one source must
            # never permanently/silently stop delivery for all sources.
            try:
                units = reader.read_new_units()
                if units:
                    _deliver_units(state, source_path, units)
            except Exception as e:
                print(f"xbridge: watch error on {source_path}: {e}", file=sys.stderr, flush=True)
                continue
        try:
            await asyncio.wait_for(state.stop_event.wait(), timeout=POLL_INTERVAL)
        except asyncio.TimeoutError:
            pass


def _handle_command(state: DaemonState, req: dict) -> dict:
    cmd = req.get("cmd")
    if cmd == "ping":
        return {"ok": True, "pid": os.getpid()}
    if cmd == "status":
        return {"ok": True, "running": True, "pid": os.getpid(),
                "routes": list(state.routes.values())}
    if cmd == "ls":
        return {"ok": True, "routes": list(state.routes.values())}
    if cmd == "register":
        source = req.get("source")
        target = req.get("target_session")
        lang = req.get("lang", "Chinese")
        if not source or not target:
            return {"ok": False, "error": "source and target_session are required"}
        try:
            _safe_session_id(target)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        if source == target:
            # B mirroring itself would feed its own translation output back into
            # its inbox -> runaway amplification loop.
            return {"ok": False, "error": "source and target_session must differ"}
        source_path = find_session_path(source)
        if not source_path:
            return {"ok": False, "error": f"no transcript found for source session {source!r}"}
        if find_session_path(target) == source_path:
            return {"ok": False, "error": "source transcript belongs to the target session"}
        route = state.add_route(source, source_path, target, lang)
        # Persist the per-session contract so the SessionStart hook can re-inject
        # it after a compaction wipes B's context. A failure here doesn't break
        # live delivery (only post-compaction recovery), so don't fail register —
        # but log it rather than swallow it silently.
        try:
            write_contract(target, lang)
        except (OSError, ValueError) as e:
            print(f"xbridge: failed to write contract for {target}: {e}",
                  file=sys.stderr, flush=True)
        return {"ok": True, "route": route}
    if cmd == "unregister":
        rid = req.get("route_id")
        if not rid:
            return {"ok": False, "error": "route_id is required"}
        route = state.routes.get(rid)
        target = route.get("target_session") if route else None
        ok = state.remove_route(rid)
        # Drop the contract only when no remaining route targets that session.
        if ok and target and not any(
            r.get("target_session") == target for r in state.routes.values()
        ):
            remove_contract(target)
        return {"ok": ok, "error": None if ok else f"no such route {rid!r}"}
    if cmd == "stop":
        state.stop_event.set()
        return {"ok": True, "stopping": True}
    return {"ok": False, "error": f"unknown command {cmd!r}"}


async def _handle_client(state: DaemonState, reader: asyncio.StreamReader,
                         writer: asyncio.StreamWriter) -> None:
    try:
        line = await reader.readline()
        if not line:
            return
        try:
            req = json.loads(line.decode("utf-8"))
        except ValueError:
            resp = {"ok": False, "error": "invalid JSON request"}
        else:
            resp = _handle_command(state, req if isinstance(req, dict) else {})
        writer.write((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
        await writer.drain()
    finally:
        with contextlib.suppress(Exception):
            writer.close()


async def _daemon_main() -> bool:
    """Run the daemon. Returns True if it started and ran, False if bind failed."""
    xbridge_dir().mkdir(parents=True, exist_ok=True)
    state = DaemonState()
    state.load()

    sp = socket_path()
    # Clear a stale socket left behind by a daemon that died without cleanup
    # (e.g. SIGKILL/SIGTERM). Only if no live daemon answers on it.
    if sp.exists() and not daemon_running():
        with contextlib.suppress(OSError):
            sp.unlink()
    try:
        server = await asyncio.start_unix_server(
            lambda r, w: _handle_client(state, r, w), path=str(sp)
        )
    except OSError as e:
        print(f"xbridge: cannot bind {sp}: {e}", file=sys.stderr, flush=True)
        return False
    with contextlib.suppress(OSError):
        os.chmod(sp, 0o600)

    # Stop cleanly on SIGTERM/SIGINT so the socket file is removed.
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, state.stop_event.set)

    watch_task = asyncio.create_task(_watch_loop(state))
    print(f"xbridge daemon up (pid={os.getpid()}, routes={len(state.routes)})",
          file=sys.stderr, flush=True)
    try:
        async with server:
            await state.stop_event.wait()
    finally:
        watch_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await watch_task
        with contextlib.suppress(OSError):
            sp.unlink()
    print("xbridge daemon stopped", file=sys.stderr, flush=True)
    return True


# ---------------------------------------------------------------------------
# Client (socket RPC)
# ---------------------------------------------------------------------------

def _send_request(req: dict, timeout: float = 5.0) -> Optional[dict]:
    """Send one request to the daemon; return its response, or None if down."""
    sp = socket_path()
    if not sp.exists():
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(sp))
            s.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        if not buf:
            return None
        return json.loads(buf.decode("utf-8"))
    except (OSError, ValueError):
        return None


def daemon_running() -> bool:
    resp = _send_request({"cmd": "ping"})
    return bool(resp and resp.get("ok"))


def spawn_daemon(wait: float = 5.0) -> bool:
    xbridge_dir().mkdir(parents=True, exist_ok=True)
    # Clear a stale socket left by a crashed daemon.
    sp = socket_path()
    if sp.exists() and not daemon_running():
        with contextlib.suppress(OSError):
            sp.unlink()
    log = open(daemon_log_path(), "a")
    try:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "daemon", "run"],
            stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True,
        )
    finally:
        log.close()  # Popen dup'd the fd; the parent's copy is not needed
    deadline = time.time() + wait
    while time.time() < deadline:
        if daemon_running():
            return True
        time.sleep(0.1)
    return False


def ensure_daemon() -> bool:
    return True if daemon_running() else spawn_daemon()


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_send_test(args: argparse.Namespace) -> int:
    try:
        path = append_inbox_message(
            session_id=args.target_session,
            text=args.text,
            summary=args.summary,
            sender=args.sender,
        )
    except (FileNotFoundError, ValueError) as e:
        print(f"xbridge: {e}", file=sys.stderr)
        return 1
    print(f"xbridge: delivered to {path}")
    return 0


def cmd_sessions(args: argparse.Namespace) -> int:
    sessions = list_sessions()
    if not sessions:
        print("xbridge: no transcripts found under", projects_dir())
        return 0
    for s in sessions[: args.limit]:
        when = datetime.fromtimestamp(s["mtime"]).strftime("%Y-%m-%d %H:%M")
        preview = _first_user_preview(Path(s["path"]))
        print(f"{s['session_id']}  {when}  {s['project']}")
        if preview:
            print(f"    {preview}")
    return 0


def cmd_daemon(args: argparse.Namespace) -> int:
    action = args.action
    if action == "run":
        if daemon_running():
            print("xbridge: daemon already running")
            return 0
        return 0 if asyncio.run(_daemon_main()) else 1
    if action == "ensure":
        ok = ensure_daemon()
        print("xbridge: daemon running" if ok else "xbridge: failed to start daemon")
        return 0 if ok else 1
    if action == "status":
        resp = _send_request({"cmd": "status"})
        if not resp:
            print("xbridge: daemon not running")
            return 1
        routes = resp.get("routes", [])
        print(f"xbridge: daemon running (pid={resp.get('pid')}, routes={len(routes)})")
        for r in routes:
            print(f"  {r.get('id')}  {(r.get('source') or '')[:8]} -> "
                  f"{(r.get('target_session') or '')[:8]}  [{r.get('lang')}]")
        return 0
    if action == "stop":
        if not daemon_running():
            print("xbridge: daemon not running")
            return 0
        _send_request({"cmd": "stop"})
        print("xbridge: stop requested")
        return 0
    print(f"xbridge: unknown daemon action {action!r}", file=sys.stderr)
    return 2


def cmd_register(args: argparse.Namespace) -> int:
    if not ensure_daemon():
        print("xbridge: failed to start daemon", file=sys.stderr)
        return 1
    resp = _send_request(
        {
            "cmd": "register",
            "source": args.source,
            "target_session": args.target_session,
            "lang": args.lang,
        }
    )
    if not resp or not resp.get("ok"):
        err = (resp or {}).get("error", "no response from daemon")
        print(f"xbridge: register failed: {err}", file=sys.stderr)
        return 1
    route = resp["route"]
    print(f"xbridge: registered route {route['id']}: "
          f"{route['source'][:8]} -> {route['target_session'][:8]} [{route['lang']}]")
    return 0


def cmd_ls(args: argparse.Namespace) -> int:
    resp = _send_request({"cmd": "ls"})
    if not resp:
        print("xbridge: daemon not running")
        return 1
    routes = resp.get("routes", [])
    if not routes:
        print("xbridge: no routes")
        return 0
    for r in routes:
        print(f"{r.get('id')}  {(r.get('source') or '')[:8]} -> "
              f"{(r.get('target_session') or '')[:8]}  [{r.get('lang')}]  "
              f"(src={r.get('source_path')})")
    return 0


def cmd_unregister(args: argparse.Namespace) -> int:
    resp = _send_request({"cmd": "unregister", "route_id": args.route_id})
    if not resp:
        print("xbridge: daemon not running", file=sys.stderr)
        return 1
    if not resp.get("ok"):
        print(f"xbridge: {resp.get('error')}", file=sys.stderr)
        return 1
    print(f"xbridge: unregistered route {args.route_id}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="xbridge", description="translate-bridge")
    parser.add_argument("--version", action="version", version=f"xbridge {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_daemon = sub.add_parser("daemon", help="manage the shared daemon")
    p_daemon.add_argument("action", choices=["ensure", "status", "stop", "run"])
    p_daemon.set_defaults(func=cmd_daemon)

    p_sessions = sub.add_parser("sessions", help="list candidate source transcripts")
    p_sessions.add_argument("--limit", type=int, default=20, help="max sessions to show")
    p_sessions.set_defaults(func=cmd_sessions)

    p_reg = sub.add_parser("register", help="register an A->B translation route")
    p_reg.add_argument("--target-session", required=True, help="B (this) session id")
    p_reg.add_argument("--source", required=True, help="A (source) session id")
    p_reg.add_argument("--lang", default="Chinese", help="target language (default Chinese)")
    p_reg.set_defaults(func=cmd_register)

    p_ls = sub.add_parser("ls", help="list registered routes")
    p_ls.set_defaults(func=cmd_ls)

    p_unreg = sub.add_parser("unregister", help="remove a route by id")
    p_unreg.add_argument("route_id")
    p_unreg.set_defaults(func=cmd_unregister)

    p_send = sub.add_parser("send-test", help="deliver one message to a lead inbox (smoke test)")
    p_send.add_argument("--target-session", required=True, help="recipient session id")
    p_send.add_argument("--text", required=True, help="message body")
    p_send.add_argument("--summary", default="xbridge test", help="short UI summary")
    p_send.add_argument("--sender", default="xbridge", help="sender name (free string)")
    p_send.set_defaults(func=cmd_send_test)

    return parser


def main(argv: Optional[list] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
