"""Unit tests for the pure/deterministic parts of the xbridge single-file script.

The target is an executable Python file without a .py extension, so it is loaded
via importlib. We deliberately avoid the asyncio daemon / unix-socket surface and
focus on the deterministic helpers and the SourceReader state machine.
"""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Load the script (xbridge.py) as a module by path.
# ---------------------------------------------------------------------------
XB = Path(__file__).resolve().parents[1] / "plugins/translate-bridge/skills/translate-bridge/scripts/xbridge.py"


def _load_xbridge():
    spec = importlib.util.spec_from_file_location("xbridge", XB)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


xbridge = _load_xbridge()


# ---------------------------------------------------------------------------
# Helpers for building transcript jsonl lines.
# ---------------------------------------------------------------------------
def jline(uuid, role, content, etype=None, **extra):
    """Serialize one transcript entry (with trailing newline)."""
    entry = {
        "type": etype or role,
        "uuid": uuid,
        "message": {"role": role, "content": content},
    }
    entry.update(extra)
    return json.dumps(entry) + "\n"


# ---------------------------------------------------------------------------
# team_name_for_session
# ---------------------------------------------------------------------------
def test_team_name_uses_first_eight_chars_of_uuid():
    """A full session UUID maps to session-<first 8 chars> (which is the first
    UUID segment for standard UUIDs)."""
    assert (
        xbridge.team_name_for_session("27ee5de1-c1ac-498d-b759-83e226d445c0")
        == "session-27ee5de1"
    )


def test_team_name_normalizes_uppercase_to_lowercase():
    """Uppercase hex in the UUID is lowercased before forming the team name."""
    assert (
        xbridge.team_name_for_session("27EE5DE1-C1AC-498D-B759-83E226D445C0")
        == "session-27ee5de1"
    )


def test_team_name_empty_string_raises_value_error():
    """An empty / whitespace-only session id has no usable prefix -> ValueError."""
    with pytest.raises(ValueError):
        xbridge.team_name_for_session("")
    with pytest.raises(ValueError):
        xbridge.team_name_for_session("   ")


# ---------------------------------------------------------------------------
# now_iso
# ---------------------------------------------------------------------------
def test_now_iso_matches_native_format():
    """Timestamp matches the native millisecond-precision UTC Z format."""
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$", xbridge.now_iso())


# ---------------------------------------------------------------------------
# _content_texts
# ---------------------------------------------------------------------------
def test_content_texts_yields_plain_string():
    """A plain string content is a single translatable unit."""
    assert list(xbridge._content_texts("hello")) == ["hello"]


def test_content_texts_skips_whitespace_only_string():
    """Whitespace-only string content yields nothing."""
    assert list(xbridge._content_texts("   \n\t ")) == []


def test_content_texts_yields_text_blocks_from_list():
    """`text` blocks in a content list are yielded in order."""
    content = [
        {"type": "text", "text": "first"},
        {"type": "text", "text": "second"},
    ]
    assert list(xbridge._content_texts(content)) == ["first", "second"]


def test_content_texts_skips_non_text_blocks():
    """tool_use / tool_result / thinking blocks are not translatable."""
    content = [
        {"type": "tool_use", "name": "Bash", "input": {}},
        {"type": "tool_result", "content": "stdout"},
        {"type": "thinking", "thinking": "secret"},
        {"type": "text", "text": "keep me"},
    ]
    assert list(xbridge._content_texts(content)) == ["keep me"]


def test_content_texts_skips_empty_text_blocks():
    """Empty / whitespace-only text blocks are dropped."""
    content = [
        {"type": "text", "text": ""},
        {"type": "text", "text": "   "},
        {"type": "text", "text": "real"},
    ]
    assert list(xbridge._content_texts(content)) == ["real"]


# ---------------------------------------------------------------------------
# iter_translatable_units
# ---------------------------------------------------------------------------
def test_iter_units_user_plain_text():
    """A user entry with string content yields one ('user', text) unit."""
    entry = {"type": "user", "message": {"role": "user", "content": "hi there"}}
    assert list(xbridge.iter_translatable_units(entry)) == [("user", "hi there")]


def test_iter_units_user_tool_result_yields_nothing():
    """A user entry that only carries a tool_result block is not translatable."""
    entry = {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]},
    }
    assert list(xbridge.iter_translatable_units(entry)) == []


def test_iter_units_assistant_text_and_tool_use_yields_only_text():
    """For an assistant turn mixing text and tool_use, only the text survives."""
    entry = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "let me run that"},
                {"type": "tool_use", "name": "Bash", "input": {}},
            ],
        },
    }
    assert list(xbridge.iter_translatable_units(entry)) == [
        ("assistant", "let me run that")
    ]


def test_iter_units_assistant_thinking_only_yields_nothing():
    """A thinking-only assistant turn produces no translatable units."""
    entry = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [{"type": "thinking", "thinking": "hmm"}],
        },
    }
    assert list(xbridge.iter_translatable_units(entry)) == []


def test_iter_units_sidechain_skipped():
    """Subagent (isSidechain) entries are skipped entirely."""
    entry = {
        "type": "user",
        "isSidechain": True,
        "message": {"role": "user", "content": "subagent text"},
    }
    assert list(xbridge.iter_translatable_units(entry)) == []


def test_iter_units_non_user_assistant_type_skipped():
    """Entries whose type is not user/assistant (e.g. summary) are skipped."""
    entry = {"type": "summary", "message": {"role": "user", "content": "x"}}
    assert list(xbridge.iter_translatable_units(entry)) == []


def test_iter_units_message_not_dict_skipped():
    """A malformed entry whose message is not a dict yields nothing."""
    entry = {"type": "user", "message": "not-a-dict"}
    assert list(xbridge.iter_translatable_units(entry)) == []


# ---------------------------------------------------------------------------
# build_message
# ---------------------------------------------------------------------------
def test_build_message_shape_and_defaults():
    """The message object carries the native fields, read=False, default sender."""
    msg = xbridge.build_message("body text", "short summary")
    assert set(msg) == {"from", "text", "summary", "timestamp", "type", "read"}
    assert msg["from"] == "xbridge"
    assert msg["text"] == "body text"
    assert msg["summary"] == "short summary"
    assert msg["type"] == "message"
    assert msg["read"] is False
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$", msg["timestamp"])


def test_build_message_respects_sender():
    """A custom sender is preserved in the `from` field."""
    msg = xbridge.build_message("t", "s", sender="alice")
    assert msg["from"] == "alice"


# ---------------------------------------------------------------------------
# format_delivery
# ---------------------------------------------------------------------------
def test_format_delivery_body_is_role_tagged():
    """The body prefixes the text with a [role] tag on its own line."""
    body, _ = xbridge.format_delivery("user", "hello world")
    assert body == "[user]\nhello world"


def test_format_delivery_summary_collapses_whitespace_and_truncates():
    """The summary collapses internal whitespace and is capped at _SUMMARY_MAX."""
    text = "a   b\n\tc " + "x" * 200
    _, summary = xbridge.format_delivery("assistant", text)
    assert summary.startswith("a b c")
    assert "\n" not in summary and "\t" not in summary
    assert len(summary) == xbridge._SUMMARY_MAX


def test_format_delivery_empty_text_summary_placeholder():
    """Empty text yields the '(translate)' placeholder summary."""
    body, summary = xbridge.format_delivery("user", "")
    assert body == "[user]\n"
    assert summary == "(translate)"


# ---------------------------------------------------------------------------
# append_inbox_message
# ---------------------------------------------------------------------------
SESSION = "27ee5de1-c1ac-498d-b759-83e226d445c0"


def _make_team_dir(claude_home: Path, session_id: str = SESSION) -> Path:
    """Create the native team directory tree for a session under CLAUDE_HOME."""
    team = xbridge.team_name_for_session(session_id)
    team_root = claude_home / "teams" / team
    team_root.mkdir(parents=True, exist_ok=True)
    return team_root


def test_append_inbox_missing_team_raises(tmp_path, monkeypatch):
    """Writing to a session with no native team dir raises FileNotFoundError."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    with pytest.raises(FileNotFoundError):
        xbridge.append_inbox_message(SESSION, "text", "summary")


def test_append_inbox_appends_message(tmp_path, monkeypatch):
    """With the team dir present, a message is written into the lead inbox."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _make_team_dir(tmp_path)
    path = xbridge.append_inbox_message(SESSION, "hello", "hi")
    arr = json.loads(path.read_text(encoding="utf-8"))
    assert len(arr) == 1
    assert arr[0]["text"] == "hello"
    assert arr[0]["type"] == "message"


def test_append_inbox_two_calls_append_two(tmp_path, monkeypatch):
    """Two appends accumulate two messages in order."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _make_team_dir(tmp_path)
    xbridge.append_inbox_message(SESSION, "first", "1")
    path = xbridge.append_inbox_message(SESSION, "second", "2")
    arr = json.loads(path.read_text(encoding="utf-8"))
    assert [m["text"] for m in arr] == ["first", "second"]


def test_append_inbox_writes_raw_non_ascii_utf8(tmp_path, monkeypatch):
    """Non-ASCII (Japanese) text is stored raw (not \\u escaped) and round-trips."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _make_team_dir(tmp_path)
    jp = "こんにちは世界"
    path = xbridge.append_inbox_message(SESSION, jp, "挨拶")
    raw = path.read_text(encoding="utf-8")
    assert jp in raw  # raw, non-escaped non-ASCII
    assert "\\u" not in raw
    arr = json.loads(raw)
    assert arr[0]["text"] == jp


def test_append_inbox_lock_lives_at_team_root_not_inboxes(tmp_path, monkeypatch):
    """The filelock sits at team root as .xbridge.lock, never inside inboxes/."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    team_root = _make_team_dir(tmp_path)
    xbridge.append_inbox_message(SESSION, "x", "s")
    inboxes = team_root / "inboxes"
    assert list(inboxes.glob("*.lock")) == []
    assert (team_root / ".xbridge.lock").exists()


# ---------------------------------------------------------------------------
# SourceReader
# ---------------------------------------------------------------------------
def test_source_reader_init_at_eof_returns_empty_until_appended(tmp_path):
    """init_at_eof skips existing content; nothing is read until new lines land."""
    f = tmp_path / "a.jsonl"
    f.write_text(jline("u1", "user", "old line"), encoding="utf-8")
    reader = xbridge.SourceReader(str(f))
    reader.init_at_eof()
    assert reader.read_new_units() == []  # historical content not backfilled

    with f.open("a", encoding="utf-8") as fh:
        fh.write(jline("u2", "user", "new line"))
    assert reader.read_new_units() == [("user", "new line")]


def test_source_reader_partial_line_not_consumed_until_newline(tmp_path):
    """A line without a trailing newline is buffered, not emitted, until complete."""
    f = tmp_path / "a.jsonl"
    f.write_text(jline("u1", "user", "first"), encoding="utf-8")
    reader = xbridge.SourceReader(str(f))
    reader.init_at_eof()

    full = jline("u2", "user", "partial then complete")
    with f.open("a", encoding="utf-8") as fh:
        fh.write(full[:-1])  # everything except the trailing "\n"
    assert reader.read_new_units() == []  # incomplete line: wait

    with f.open("a", encoding="utf-8") as fh:
        fh.write("\n")
    assert reader.read_new_units() == [("user", "partial then complete")]


def test_source_reader_uuid_dedup(tmp_path):
    """The same uuid appearing twice is emitted only once."""
    f = tmp_path / "a.jsonl"
    f.write_text("", encoding="utf-8")
    reader = xbridge.SourceReader(str(f))
    reader.init_at_eof()
    with f.open("a", encoding="utf-8") as fh:
        fh.write(jline("dup", "user", "one"))
        fh.write(jline("dup", "user", "two"))
    assert reader.read_new_units() == [("user", "one")]


def test_source_reader_rewrite_resets_but_dedups_seen(tmp_path):
    """A shorter rewrite re-scans from 0 yet skips already-seen uuids and emits
    only genuinely new ones."""
    f = tmp_path / "a.jsonl"
    # A long historical line so the later rewrite is guaranteed smaller.
    f.write_text(jline("old", "user", "x" * 500), encoding="utf-8")
    reader = xbridge.SourceReader(str(f))
    reader.init_at_eof()  # offset = size of the long line; seen empty

    # Append a line we DO read -> it enters `seen`.
    with f.open("a", encoding="utf-8") as fh:
        fh.write(jline("b", "user", "bee"))
    assert reader.read_new_units() == [("user", "bee")]

    # Rewrite the file shorter: a seen uuid + a brand new uuid.
    f.write_text(jline("b", "user", "bee again") + jline("c", "user", "see"), encoding="utf-8")
    # size < offset triggers reset to 0; re-scan skips "b", emits "c".
    assert reader.read_new_units() == [("user", "see")]


# ---------------------------------------------------------------------------
# Translation contract
# ---------------------------------------------------------------------------
def test_contract_dir_uses_full_session_id(tmp_path, monkeypatch):
    """contract_dir is xbridge_dir()/<full session id> (not the first-8 team name)."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    d = xbridge.contract_dir(SESSION)
    assert d == tmp_path / "xbridge" / SESSION
    # full id, not the truncated "session-<first8>" form
    assert d.name == SESSION
    assert "session-" not in d.name


def test_contract_dir_empty_session_raises(tmp_path, monkeypatch):
    """An empty / whitespace-only session id raises ValueError."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    with pytest.raises(ValueError):
        xbridge.contract_dir("")
    with pytest.raises(ValueError):
        xbridge.contract_dir("   ")


def test_contract_file_path(tmp_path, monkeypatch):
    """contract_file lives under the session dir as session_start_instruction.txt."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    path = xbridge.contract_file(SESSION)
    assert path == tmp_path / "xbridge" / SESSION / "session_start_instruction.txt"
    assert str(path).endswith(f"{SESSION}/session_start_instruction.txt")


def test_build_contract_includes_lang_and_directives():
    """The contract text names the target language and the translation directives."""
    text = xbridge.build_contract("Japanese")
    assert "Japanese" in text
    assert "[user]" in text and "[assistant]" in text
    assert "translate" in text.lower()


def test_build_contract_defaults_to_chinese():
    """Empty / None lang falls back to the default 'Chinese'."""
    assert "Chinese" in xbridge.build_contract("")
    assert "Chinese" in xbridge.build_contract(None)


def test_write_contract_creates_file_and_round_trips(tmp_path, monkeypatch):
    """write_contract creates the dir+file, returns the path, and round-trips."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    path = xbridge.write_contract(SESSION, "Japanese")
    assert path == xbridge.contract_file(SESSION)
    assert path.is_file()
    assert path.read_text(encoding="utf-8") == xbridge.build_contract("Japanese")


def test_write_contract_overwrites_not_appends(tmp_path, monkeypatch):
    """Writing twice overwrites the contract rather than appending."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    xbridge.write_contract(SESSION, "Japanese")
    path = xbridge.write_contract(SESSION, "French")
    assert path.read_text(encoding="utf-8") == xbridge.build_contract("French")
    assert "Japanese" not in path.read_text(encoding="utf-8")


def test_remove_contract_deletes_file_and_empty_dir(tmp_path, monkeypatch):
    """remove_contract deletes the contract file and its now-empty session dir."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    xbridge.write_contract(SESSION, "Japanese")
    cdir = xbridge.contract_dir(SESSION)
    assert cdir.is_dir()
    xbridge.remove_contract(SESSION)
    assert not xbridge.contract_file(SESSION).exists()
    assert not cdir.exists()


def test_remove_contract_is_noop_when_absent(tmp_path, monkeypatch):
    """Removing a contract that was never written raises no exception."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    xbridge.remove_contract(SESSION)  # must not raise
    assert not xbridge.contract_dir(SESSION).exists()


def test_remove_contract_keeps_dir_with_other_files(tmp_path, monkeypatch):
    """If the session dir still holds another file, the dir is preserved."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    xbridge.write_contract(SESSION, "Japanese")
    cdir = xbridge.contract_dir(SESSION)
    (cdir / "other.txt").write_text("keep me", encoding="utf-8")
    xbridge.remove_contract(SESSION)
    assert not xbridge.contract_file(SESSION).exists()  # contract removed
    assert cdir.is_dir()  # dir kept (non-empty)
    assert (cdir / "other.txt").exists()


# ---------------------------------------------------------------------------
# Final-review gap tests
# ---------------------------------------------------------------------------

# 1. Inbox cap -----------------------------------------------------------------
def test_append_inbox_caps_at_inbox_cap(tmp_path, monkeypatch):
    """A never-drained inbox is bounded to _INBOX_CAP, keeping the newest msgs."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _make_team_dir(tmp_path)
    cap = xbridge._INBOX_CAP
    total = cap + 5
    path = None
    for i in range(total):
        path = xbridge.append_inbox_message(SESSION, f"msg-{i}", f"s-{i}")
    arr = json.loads(path.read_text(encoding="utf-8"))
    assert len(arr) == cap
    # Oldest were evicted; the last entry is the most recently appended.
    assert arr[-1]["text"] == f"msg-{total - 1}"
    assert arr[0]["text"] == f"msg-{total - cap}"


# 2. SourceReader deferred-EOF (_pending_eof) ----------------------------------
def test_source_reader_pending_eof_on_missing_path(tmp_path):
    """init_at_eof on a missing path defers; the first read seeks EOF (no
    backfill) and clears the flag, then later appends are delivered."""
    f = tmp_path / "late.jsonl"  # does not exist yet
    reader = xbridge.SourceReader(str(f))
    reader.init_at_eof()
    assert reader._pending_eof is True

    # File appears with pre-existing content -> first read backfills nothing.
    f.write_text(jline("u1", "user", "historical"), encoding="utf-8")
    assert reader.read_new_units() == []
    assert reader._pending_eof is False

    # Content appended after the deferred EOF seek is delivered.
    with f.open("a", encoding="utf-8") as fh:
        fh.write(jline("u2", "user", "fresh"))
    assert reader.read_new_units() == [("user", "fresh")]


# 3. SourceReader malformed input ----------------------------------------------
def test_source_reader_skips_malformed_and_empty_lines(tmp_path):
    """Non-JSON and blank lines in the chunk are skipped; valid lines still yield."""
    f = tmp_path / "a.jsonl"
    f.write_text("", encoding="utf-8")
    reader = xbridge.SourceReader(str(f))
    reader.init_at_eof()
    with f.open("a", encoding="utf-8") as fh:
        fh.write(jline("u1", "user", "before"))
        fh.write("this is not json\n")
        fh.write("\n")  # blank line
        fh.write(jline("u2", "user", "after"))
    assert reader.read_new_units() == [("user", "before"), ("user", "after")]


# 4. _deliver_units error isolation --------------------------------------------
def test_deliver_units_isolates_failing_target(tmp_path, monkeypatch):
    """If one target raises on append, the other target still receives the unit."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    state = xbridge.DaemonState()
    source_path = str(tmp_path / "A.jsonl")
    state.add_route("srcA", source_path, "targetA", "Chinese")
    state.add_route("srcA", source_path, "targetB", "Chinese")

    delivered = []

    def fake_append(target, body, summary, sender="xbridge"):
        if target == "targetA":
            raise RuntimeError("targetA inbox is gone")
        delivered.append((target, body, summary))
        return Path("/dev/null")

    monkeypatch.setattr(xbridge, "append_inbox_message", fake_append)
    xbridge._deliver_units(state, source_path, [("user", "hello")])

    assert delivered == [("targetB", "[user]\nhello", "hello")]


# 5. register self-mirror / unsafe-target guards -------------------------------
def test_register_rejects_self_mirror(tmp_path, monkeypatch):
    """Registering a route whose source == target is rejected (loop guard)."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setattr(xbridge, "find_session_path", lambda s: "/proj/X.jsonl")
    state = xbridge.DaemonState()
    resp = xbridge._handle_command(
        state, {"cmd": "register", "source": "X", "target_session": "X", "lang": "Chinese"}
    )
    assert resp["ok"] is False


@pytest.mark.parametrize("bad_target", ["a/b", "..", "../escape", "x/../y"])
def test_register_rejects_unsafe_target(tmp_path, monkeypatch, bad_target):
    """A target_session with path separators / traversal is rejected."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setattr(xbridge, "find_session_path", lambda s: "/proj/src.jsonl")
    state = xbridge.DaemonState()
    resp = xbridge._handle_command(
        state,
        {"cmd": "register", "source": "srcid", "target_session": bad_target, "lang": "Chinese"},
    )
    assert resp["ok"] is False


def test_register_accepts_distinct_resolvable_sessions(tmp_path, monkeypatch):
    """source != target, both resolvable to different transcripts -> ok=True."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    paths = {"srcid": "/proj/a.jsonl", "tgtid": "/proj/b.jsonl"}
    monkeypatch.setattr(xbridge, "find_session_path", lambda s: paths.get(s))
    state = xbridge.DaemonState()
    resp = xbridge._handle_command(
        state,
        {"cmd": "register", "source": "srcid", "target_session": "tgtid", "lang": "Chinese"},
    )
    assert resp["ok"] is True
    assert resp["route"]["source"] == "srcid"
    assert resp["route"]["target_session"] == "tgtid"
    # The per-session contract was written as a side effect.
    assert xbridge.contract_file("tgtid").is_file()
