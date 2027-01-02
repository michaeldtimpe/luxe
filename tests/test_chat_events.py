"""The headless event stream (`luxe.chat.events`): schema, redaction, pipe.

No model and no network: the writer writes to an `os.pipe()`. Every secret here
is FAKE and registered through a monkeypatched environment variable.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import threading
import time

import pytest

import luxe.secrets as secrets
from luxe.chat import events
from luxe.chat.events import EventWriter

FAKE = "abcdef1234567890-fake"
MARK = "[REDACTED:FAKE_TEST_TOKEN]"


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    monkeypatch.setattr(secrets, "SECRETS_PATH", tmp_path / "absent.env")
    monkeypatch.setattr(secrets, "_KEYCHAIN_CACHE", {})
    for k in [k for k in os.environ if secrets.is_secret_name(k)]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("FAKE_TEST_TOKEN", FAKE)
    secrets.clear_cache()
    yield
    secrets.clear_cache()


class Pipe:
    """A writer on a pipe whose read end is drained by a thread."""

    def __init__(self, mode="stream-json", **kw):
        self.r, w = os.pipe()
        self.writer = EventWriter(w, mode, **kw)
        self._data = bytearray()
        self._t = threading.Thread(target=self._read, daemon=True)
        self._t.start()

    def _read(self):
        while chunk := os.read(self.r, 65536):
            self._data += chunk

    def raw(self) -> bytes:
        self.writer.close()
        self._t.join(5)
        assert not self._t.is_alive()
        os.close(self.r)
        return bytes(self._data)

    def events(self) -> list[dict]:
        raw = self.raw()
        assert raw == b"" or raw.endswith(b"\n")
        return [json.loads(line) for line in raw.splitlines()]


def _joined(evs) -> str:
    return "".join(e["text"] for e in evs if e["type"] == "text.delta")


# --- schema ------------------------------------------------------------------

TURN = {"status": "completed", "text": "done", "steps": 2, "tool_calls": 1,
        "tokens": {"prompt": 10, "completion": 5, "cached": 0},
        "context": {"used": 10, "limit": 100}, "wall_s": 1.5}

#: type -> (fields to emit, {field: accepted types} of the v1 event). Removing
#: or renaming an entry here is a MAJOR version bump.
NONE = type(None)
NUM = (int, float)
TURN_V1 = {"turn": int, "status": str, "text": str, "error": (dict, NONE),
           "steps": int, "tool_calls": int, "schema_rejects": int,
           "files_changed": int, "approvals_refused": int, "tokens": dict,
           "context": dict, "cost_usd": NUM, "wall_s": NUM}
V1 = {
    "session.started": (
        {"session_id": "s1", "build": "0.1.0", "repo": "r",
         "modes": {"write": True}, "mcp_servers": [{"name": "m", "up": False}]},
        {"schema": str, "version": str, "build": str, "session_id": str,
         "resumed_from": (str, NONE), "ephemeral": bool, "repo": (str, NONE),
         "project_kind": (str, NONE), "backend": str, "model": str, "modes": dict,
         "mcp_servers": list}),
    "turn.started": (
        {"turn": 1, "run_id": "r1", "slot": "main", "model": "m", "num_ctx": 8},
        {"turn": int, "run_id": str, "slot": str, "model": str, "num_ctx": int,
         "carried": int}),
    "step.started": ({"turn": 1, "step": 1, "ctx_pressure": 0.5},
                     {"turn": int, "step": int, "ctx_pressure": NUM}),
    "text.delta": ({"turn": 1, "step": 1, "text": "hi"},
                   {"turn": int, "step": int, "text": str}),
    "reasoning.progress": ({"turn": 1, "chars": 9}, {"turn": int, "chars": int}),
    "tool.started": ({"turn": 1, "call": 1, "name": "bash", "command": "ls"},
                     {"turn": int, "call": int, "name": str, "command": (str, NONE)}),
    "tool.completed": (
        {"turn": 1, "call": 1, "name": "bash", "args": {"command": "ls"}, "ok": True},
        {"turn": int, "call": int, "name": str, "args": dict, "args_truncated": bool,
         "ok": bool, "error": (str, NONE), "duplicate": bool, "bytes_out": int,
         "wall_s": NUM}),
    "approval.requested": (
        {"turn": 1, "request_id": "q", "call": 1, "tool": "bash", "body": "ls",
         "choices": ("once", "no")},
        {"turn": int, "request_id": str, "call": (int, NONE), "tool": str,
         "body": str, "choices": list, "always_asks": bool}),
    "approval.resolved": (
        {"turn": 1, "request_id": "q", "decision": "no", "reason": "no_channel"},
        {"turn": int, "request_id": str, "decision": str, "reason": str}),
    "notice": ({"source": "loop", "text": "n"},
               {"turn": (int, NONE), "source": str, "text": str}),
    "turn.completed": ({"turn": 1, **TURN}, TURN_V1),
    "protocol.error": ({"message": "bad"}, {"message": str}),
    "session.result": (
        {"turn": 1, **TURN, "session_id": "s1", "resumable": True, "exit_code": 0},
        {**TURN_V1, "session_id": (str, NONE), "resumable": bool, "exit_code": int}),
}
NESTED_V1 = {
    ("session.started", "modes"): {"write", "bash", "web", "approve", "mcp"},
    ("turn.completed", "tokens"): {"prompt", "completion", "cached"},
    ("turn.completed", "context"): {"used", "limit"},
}


def test_every_type_is_pinned():
    assert set(events.BUILDERS) == set(V1)
    assert (events.SCHEMA, events.VERSION) == ("luxe.turn-stream", "1.0")


@pytest.mark.parametrize("type_", V1)
def test_event_shape(type_):
    fields, shape = V1[type_]
    p = Pipe()
    p.writer.emit(type_, **fields)
    [e] = p.events()
    assert (e["v"], e["seq"], e["type"]) == (1, 1, type_)
    assert abs(e["ts"] - time.time()) < 60
    assert set(e) == {"v", "seq", "ts", "type"} | set(shape)
    for name, types in shape.items():
        assert isinstance(e[name], types), name
    for (owner, name), keys in NESTED_V1.items():
        if owner == type_:
            assert set(e[name]) == keys


def test_error_and_mcp_server_shapes():
    p = Pipe()
    p.writer.emit("session.started", session_id="s",
                  mcp_servers=[{"name": "m", "up": False, "reason": "down", "env": "x"}])
    p.writer.emit("turn.completed", turn=1, status="failed",
                  error={"kind": "backend", "message": "m", "trace": "x"})
    started, done = p.events()
    assert started["mcp_servers"] == [{"name": "m", "up": False, "reason": "down"}]
    assert done["error"] == {"kind": "backend", "message": "m", "hint": None}


@pytest.mark.parametrize("field", ["result", "output", "reasoning", "image"])
def test_no_event_accepts_a_body(field):
    p = Pipe()
    for type_, (fields, _) in V1.items():
        p.writer.emit(type_, **fields, **{field: "BODY"})
    assert p.writer.dropped == len(V1)
    assert p.writer.last_error == "session.result: TypeError"
    assert p.raw() == b""


def test_values_that_are_not_json():
    p = Pipe()
    p.writer.emit("tool.completed", turn=1, call=1, name="t", ok=True, wall_s=float("nan"),
                  args={"b": b"\x89PNG", "o": object(), "s": "\ud800", "n": float("inf")})
    [e] = p.events()
    assert e["args"] == {"b": "[bytes omitted]", "o": "[object omitted]",
                         "s": "\ud800", "n": None}
    assert e["wall_s"] is None


def test_args_are_capped_and_flagged():
    p = Pipe()
    p.writer.emit("tool.completed", turn=1, call=1, name="t", ok=True,
                  args={"edits": [{"new": "x" * 2001}], "k": "y" * 2000})
    [e] = p.events()
    assert e["args"] == {"edits": [{"new": "x" * 2000}], "k": "y" * 2000}
    assert e["args_truncated"] is True


# --- redaction ---------------------------------------------------------------

def test_secret_in_any_field_is_redacted():
    p = Pipe()
    p.writer.emit("tool.completed", turn=1, call=1, name="t", ok=False,
                  error=f"bad {FAKE}", args={"h": [{"a": f"x {FAKE}"}], FAKE: 1})
    p.writer.emit("session.result", session_id="s", resumable=False, exit_code=1,
                  status="failed", text=FAKE, error={"kind": "k", "message": FAKE})
    tool, result = p.events()
    assert FAKE not in json.dumps([tool, result])
    assert tool["args"] == {"h": [{"a": f"x {MARK}"}], MARK: 1}
    assert result["error"]["message"] == MARK


def test_the_cap_cannot_cut_a_secret_into_an_unrecognised_piece():
    p = Pipe()
    p.writer.emit("tool.completed", turn=1, call=1, name="t", ok=True,
                  args={"c": "x" * 1990 + FAKE})
    assert FAKE[:8].encode() not in p.raw()


@pytest.mark.parametrize("cut", range(1, len(FAKE)))
def test_secret_split_across_two_deltas(cut):
    p = Pipe(coalesce_s=0)
    p.writer.emit("text.delta", turn=1, step=1, text="key " + FAKE[:cut])
    p.writer.emit("text.delta", turn=1, step=1, text=FAKE[cut:] + " end")
    p.writer.emit("step.started", turn=1, step=2)
    evs = p.events()
    assert _joined(evs) == f"key {MARK} end"


def test_secret_one_character_at_a_time():
    p = Pipe(coalesce_s=0)
    for ch in f"a {FAKE}{FAKE} abcdeX":
        p.writer.emit("text.delta", turn=1, step=1, text=ch)
    assert _joined(p.events()) == f"a {MARK}{MARK} abcdeX"


def test_secret_split_around_another_event():
    """The tail must go out before the tool event, so the REST is withheld."""
    p = Pipe(coalesce_s=0)
    p.writer.emit("text.delta", turn=1, step=1, text="key " + FAKE[:6])
    p.writer.emit("notice", source="loop", text="n")
    p.writer.emit("text.delta", turn=1, step=1, text=FAKE[6:9])
    p.writer.emit("text.delta", turn=1, step=1, text=FAKE[9:] + " end")
    evs = p.events()
    assert [(e["type"], e["text"]) for e in evs] == [
        ("text.delta", "key "), ("text.delta", FAKE[:6]), ("notice", "n"),
        ("text.delta", f"{MARK} end")]


@pytest.mark.parametrize("value,shortest", [(FAKE, 8), ("qrstuvwxyz", 5)])
def test_secret_split_by_another_event_at_every_position(monkeypatch, value, shortest):
    """From 8 characters, or half the value, the tail itself is redacted."""
    monkeypatch.setenv("FAKE_TEST_TOKEN", value)
    for cut in range(1, len(value)):
        p = Pipe(coalesce_s=0)
        p.writer.emit("text.delta", turn=1, step=1, text="key " + value[:cut])
        p.writer.emit("notice", source="loop", text="n")
        p.writer.emit("text.delta", turn=1, step=1, text=value[cut:] + " end")
        evs = p.events()
        assert value[:shortest] not in json.dumps(evs), cut
        at = [e["type"] for e in evs].index("notice")
        before, after = _joined(evs[:at]), _joined(evs[at:])
        if cut < shortest:
            assert (before, after) == (f"key {value[:cut]}", f"{MARK} end")
        else:       # one marker, not a second one after the notice
            assert (before, after) == (f"key {MARK}", " end")


def test_secret_split_by_several_events():
    p = Pipe(coalesce_s=0)
    for part in (FAKE[:4], FAKE[4:9], FAKE[9:15], FAKE[15:] + " end"):
        p.writer.emit("text.delta", turn=1, step=1, text=part)
        p.writer.emit("notice", source="loop", text="n")
    assert [e["text"] for e in p.events() if e["type"] == "text.delta"] == [
        FAKE[:4], MARK, " end"]


def test_text_after_a_redacted_tail_is_kept():
    p = Pipe(coalesce_s=0)
    for part in (FAKE[:9], " and more, then ", FAKE, FAKE[:9]):
        p.writer.emit("text.delta", turn=1, step=1, text=part)
        p.writer.emit("notice", source="loop", text="n")
    assert _joined(p.events()) == f"{MARK} and more, then {MARK}{MARK}"


def test_overlapping_secrets_are_not_split(monkeypatch):
    """A complete value whose end could start another one is held whole."""
    monkeypatch.setenv("FAKE_OTHER_TOKEN", "fake-zzzzzzzz")
    p = Pipe(coalesce_s=0)
    p.writer.emit("text.delta", turn=1, step=1, text=FAKE)
    p.writer.emit("text.delta", turn=1, step=1, text=" ok")
    assert _joined(p.events()) == f"{MARK} ok"


# --- deltas ------------------------------------------------------------------

def test_deltas_are_coalesced_and_flushed_before_the_next_event():
    p = Pipe(coalesce_s=60)
    for t in ("a", "b", "c"):
        p.writer.emit("text.delta", turn=1, step=1, text=t)
    p.writer.emit("tool.started", turn=1, call=1, name="read_file")
    p.writer.emit("text.delta", turn=1, step=2, text="d")
    p.writer.emit("text.delta", turn=1, step=3, text="e")
    p.writer.flush_deltas()
    evs = p.events()
    assert [(e["type"], e.get("step"), e.get("text")) for e in evs] == [
        ("text.delta", 1, "abc"), ("tool.started", None, None),
        ("text.delta", 2, "d"), ("text.delta", 3, "e")]
    assert [e["seq"] for e in evs] == [1, 2, 3, 4]


def test_close_flushes_pending_text():
    p = Pipe(coalesce_s=60)
    p.writer.emit("text.delta", turn=1, step=1, text="tail ab")
    assert _joined(p.events()) == "tail ab"


# --- modes -------------------------------------------------------------------

def _whole_turn(w):
    w.emit("session.started", session_id="s")
    w.emit("text.delta", turn=1, step=1, text="partial")
    w.emit("turn.completed", turn=1, **TURN)
    for _ in range(2):
        w.emit("session.result", turn=1, **TURN, session_id="s", resumable=True,
               exit_code=0)
    w.emit("notice", source="loop", text="late")


def test_json_mode_writes_exactly_the_result():
    p = Pipe("json")
    _whole_turn(p.writer)
    [e] = p.events()
    assert (e["type"], e["seq"], e["text"]) == ("session.result", 1, "done")


def test_text_mode_writes_only_the_answer():
    p = Pipe("text")
    p.writer.emit("notice", source="loop", text="n")
    p.writer.emit("session.result", session_id="s", resumable=True, exit_code=0,
                  status="completed", text=f"é {FAKE}")
    assert p.raw().decode() == f"é {MARK}\n"


def test_session_result_is_the_last_line():
    p = Pipe()
    _whole_turn(p.writer)
    assert [e["type"] for e in p.events()] == [
        "session.started", "text.delta", "turn.completed", "session.result"]


def test_unknown_mode_is_refused():
    with pytest.raises(ValueError):
        EventWriter(1, "xml")


# --- the pipe ----------------------------------------------------------------

def test_two_threads_keep_seq_gapless_and_lines_whole():
    p = Pipe()
    text = "x" * (select.PIPE_BUF + 100)    # more than one write per line

    def run(source):
        for i in range(500):
            p.writer.emit("notice", source=source, text=f"{i} {text}")
    threads = [threading.Thread(target=run, args=(s,)) for s in ("loop", "slots")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    evs = p.events()
    assert [e["seq"] for e in evs] == list(range(1, 1001))
    for s in ("loop", "slots"):
        assert [int(e["text"].split()[0]) for e in evs if e["source"] == s] == list(range(500))


def test_line_longer_than_pipe_buf_arrives_intact():
    body = "0123456789" * 50_000
    p = Pipe()
    p.writer.emit("approval.requested", turn=1, request_id="q", call=1, tool="t",
                  body=body, choices=["no"])
    [e] = p.events()
    assert e["body"] == body


def test_closed_reader_breaks_once_and_never_raises():
    calls = []

    def on_broken():
        calls.append(1)
        raise RuntimeError("must not reach the caller")
    r, w = os.pipe()
    writer = EventWriter(w, "stream-json", on_broken=on_broken)
    os.close(r)
    for _ in range(3):
        writer.emit("notice", source="loop", text="n")
    assert writer.broken is True
    assert calls == [1]
    writer.close()
    writer.close()
    writer.emit("notice", source="loop", text="n")


def test_stalled_reader_is_given_up_on():
    calls = []
    r, w = os.pipe()
    writer = EventWriter(w, "stream-json", on_broken=lambda: calls.append(1),
                         stall_limit_s=0.3)
    t0 = time.monotonic()
    writer.emit("notice", source="loop", text="x" * 1_000_000)
    assert 0.25 < time.monotonic() - t0 < 2
    assert writer.broken is True and calls == [1]
    t0 = time.monotonic()
    writer.emit("notice", source="loop", text="x")
    assert time.monotonic() - t0 < 0.1
    writer.close()
    os.close(r)


def test_an_interrupted_line_is_finished_by_the_next_emit(monkeypatch):
    """`ChatCancelled` is a BaseException raised from a signal: it passes
    through, and must not leave half a line in the stream."""
    p = Pipe()
    real, n = os.write, []

    def write(fd, data):
        n.append(1)
        if len(n) == 2:
            raise KeyboardInterrupt
        return real(fd, data)
    monkeypatch.setattr(events.os, "write", write)
    with pytest.raises(KeyboardInterrupt):
        p.writer.emit("notice", source="loop", text="x" * 5000)
    n.clear()
    with pytest.raises(KeyboardInterrupt):
        p.writer.emit("session.result", session_id="s", resumable=True, exit_code=130,
                      status="interrupted", text="y" * 5000)
    assert [e["type"] for e in p.events()] == ["notice", "session.result"]   # by close()


def test_imports_no_front_end_and_no_agent_code():
    code = ("import sys, luxe.chat; before = set(sys.modules); import luxe.chat.events; "
            "print(*sorted(m for m in set(sys.modules) - before if m.startswith('luxe')))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         check=True, env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    assert not [m for m in out.stdout.split()
                if m.startswith("luxe.agents") or m.rsplit(".", 1)[-1] in
                ("tui", "repl", "launch", "controller")], out.stdout
