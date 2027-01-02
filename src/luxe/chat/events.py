"""The headless turn event stream: schema, redaction and writer.

Schema `luxe.turn-stream` 1.0: one JSON object per line, for a program that
runs `luxe chat -p` / `luxe code -p`. Design and contract:
`docs/plans/2027-01-01-headless-event-stream.md`. Not the same thing as
`~/.luxe/runs/<id>/events.jsonl`, which a turn's `run_id` points to.

Every event has `v`, `seq` (gapless from 1), `ts` (epoch seconds) and `type`.
Field names live in the builders below and nowhere else. Within major 1, fields
and types are only ever ADDED; tests/test_chat_events.py pins the sets.

There is deliberately no field for a tool's result body, reasoning text, the
prompt or image bytes, and an unknown field is refused rather than passed on.

`EventWriter.emit` NEVER raises an `Exception`. It runs inside the loop's
`on_token`, where an exception is taken for a dead model server and starts
self-repair or a model degrade. A consumer that closed the pipe or stopped
reading sets `.broken` instead. (`ChatCancelled` and `KeyboardInterrupt` are
BaseExceptions and do pass through; the rest of a half-written line is then
written by the next emit.)

What counts as a secret is decided in `luxe.secrets` only. A secret luxe does
not know can still appear in args or prose.
"""

from __future__ import annotations

import json
import math
import os
import select
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import PurePath
from typing import Any

from luxe.secrets import known_secret_values, redact

SCHEMA = "luxe.turn-stream"
VERSION = "1.0"
MAJOR = 1

MODES = ("text", "json", "stream-json")
TURN_STATUSES = ("completed", "failed", "interrupted", "refused")

ARG_CAP = 2000          # chars per string in `tool.completed.args`
COALESCE_S = 0.1        # token text is grouped into one `text.delta` per this
STALL_LIMIT_S = 30.0    # below the backend's 120 s decode stall limit
TAIL_MIN = 8            # chars of a secret's start that are never released
_PIPE_BUF = select.PIPE_BUF


# -- outgoing values --------------------------------------------------------

def _clean(obj: Any) -> Any:
    """`obj` as JSON-safe data with every string (dict keys too) redacted.
    Bytes and unknown objects become a placeholder, never their contents: a
    repr could carry a result body or an image."""
    if isinstance(obj, str):
        return redact(obj)
    if obj is None or isinstance(obj, (bool, int)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, Mapping):
        return {redact(str(k)): _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [_clean(v) for v in obj]
    if isinstance(obj, PurePath):
        return redact(str(obj))
    return f"[{type(obj).__name__} omitted]"


def _cap(obj: Any) -> tuple[Any, bool]:
    """Cleaned data with long strings cut to ARG_CAP, and whether any was."""
    if isinstance(obj, str):
        return obj[:ARG_CAP], len(obj) > ARG_CAP
    if isinstance(obj, dict):
        pairs = {k: _cap(v) for k, v in obj.items()}
        return {k: v for k, (v, _) in pairs.items()}, any(c for _, c in pairs.values())
    if isinstance(obj, list):
        items = [_cap(v) for v in obj]
        return [v for v, _ in items], any(c for _, c in items)
    return obj, False


def _pick(src: Mapping | None, *names: str) -> dict:
    """Exactly `names` from `src`: a missing one is null, an extra one dropped."""
    src = src or {}
    return {n: src.get(n) for n in names}


def _before_secret(buf: str, at: int, secrets) -> int:
    """`at`, moved left until no whole secret in `buf` straddles it."""
    moved = True
    while moved:
        moved = False
        for s in secrets:
            i = buf.find(s, max(0, at - len(s) + 1), at + len(s) - 1)
            if i >= 0:
                at, moved = i, True
    return at


def _open_tails(buf: str, secrets) -> list[tuple[int, str]]:
    """(start, secret) for each secret the end of `buf` could be beginning."""
    out = []
    for s in secrets:
        for n in range(min(len(s) - 1, len(buf)), 0, -1):
            if buf.endswith(s[:n]):
                out.append((len(buf) - n, s))
                break
    return out


def _telling(n: int, secret: str) -> bool:
    """Whether the first `n` characters give away too much of `secret`."""
    return n >= TAIL_MIN or 2 * n >= len(secret)


# -- builders, one per event type -------------------------------------------

def _session_started(*, session_id: str, build: str = "", resumed_from: str | None = None,
                     ephemeral: bool = False, repo: str | None = None,
                     project_kind: str | None = None, backend: str = "", model: str = "",
                     modes: Mapping | None = None, mcp_servers=()) -> dict:
    return {"schema": SCHEMA, "version": VERSION, "build": build,
            "session_id": session_id, "resumed_from": resumed_from,
            "ephemeral": ephemeral, "repo": repo, "project_kind": project_kind,
            "backend": backend, "model": model,
            "modes": _pick(modes, "write", "bash", "web", "approve", "mcp"),
            "mcp_servers": [_pick(s, "name", "up", "reason") for s in mcp_servers]}


def _turn_started(*, turn: int, run_id: str, slot: str, model: str, num_ctx: int,
                  carried: int = 0) -> dict:
    return {"turn": turn, "run_id": run_id, "slot": slot, "model": model,
            "num_ctx": num_ctx, "carried": carried}


def _step_started(*, turn: int, step: int, ctx_pressure: float | None = None) -> dict:
    return {"turn": turn, "step": step, "ctx_pressure": ctx_pressure}


def _text_delta(*, turn: int, step: int, text: str) -> dict:
    return {"turn": turn, "step": step, "text": text}


def _reasoning_progress(*, turn: int, chars: int) -> dict:
    return {"turn": turn, "chars": chars}


def _tool_started(*, turn: int, call: int, name: str, command: str | None = None) -> dict:
    """`command` is for bash only."""
    return {"turn": turn, "call": call, "name": name, "command": command}


def _tool_completed(*, turn: int, call: int, name: str, args: Mapping | None, ok: bool,
                    error: str | None = None, duplicate: bool = False,
                    bytes_out: int = 0, wall_s: float = 0.0) -> dict:
    # Redact BEFORE the cap: a cut through a secret would leave an
    # unrecognisable, and so unredacted, piece of it.
    capped, cut = _cap(_clean(args or {}))
    return {"turn": turn, "call": call, "name": name, "args": capped,
            "args_truncated": cut, "ok": ok, "error": error, "duplicate": duplicate,
            "bytes_out": bytes_out, "wall_s": wall_s}


def _approval_requested(*, turn: int, request_id: str, call: int | None, tool: str,
                        body: str, choices, always_asks: bool = False) -> dict:
    return {"turn": turn, "request_id": request_id, "call": call, "tool": tool,
            "body": body, "choices": list(choices), "always_asks": always_asks}


def _approval_resolved(*, turn: int, request_id: str, decision: str, reason: str) -> dict:
    """`reason`: no_channel, answered, cancelled or channel_closed."""
    return {"turn": turn, "request_id": request_id, "decision": decision,
            "reason": reason}


def _notice(*, source: str, text: str, turn: int | None = None) -> dict:
    """`source`: loop, session or slots. `turn` is null outside a turn."""
    return {"turn": turn, "source": source, "text": text}


def _turn_completed(*, turn: int | None, status: str, text: str = "",
                    error: Mapping | None = None, steps: int = 0, tool_calls: int = 0,
                    schema_rejects: int = 0, files_changed: int = 0,
                    approvals_refused: int = 0, tokens: Mapping | None = None,
                    context: Mapping | None = None, cost_usd: float = 0.0,
                    wall_s: float = 0.0) -> dict:
    return {"turn": turn, "status": status, "text": text,
            "error": _pick(error, "kind", "message", "hint") if error else None,
            "steps": steps, "tool_calls": tool_calls, "schema_rejects": schema_rejects,
            "files_changed": files_changed, "approvals_refused": approvals_refused,
            "tokens": _pick(tokens, "prompt", "completion", "cached"),
            "context": _pick(context, "used", "limit"),
            "cost_usd": cost_usd, "wall_s": wall_s}


def _session_result(*, session_id: str | None, resumable: bool, exit_code: int,
                    turn: int | None = None, **last_turn: Any) -> dict:
    """The last turn's `turn.completed` fields plus three. `turn` is null when
    no turn ran."""
    return {**_turn_completed(turn=turn, **last_turn), "session_id": session_id,
            "resumable": resumable, "exit_code": exit_code}


def _protocol_error(*, message: str) -> dict:
    return {"message": message}


BUILDERS: dict[str, Callable[..., dict]] = {
    "session.started": _session_started,
    "turn.started": _turn_started,
    "step.started": _step_started,
    "text.delta": _text_delta,
    "reasoning.progress": _reasoning_progress,
    "tool.started": _tool_started,
    "tool.completed": _tool_completed,
    "approval.requested": _approval_requested,
    "approval.resolved": _approval_resolved,
    "notice": _notice,
    "turn.completed": _turn_completed,
    "session.result": _session_result,
    "protocol.error": _protocol_error,
}


# -- writer -----------------------------------------------------------------

class EventWriter:
    """Writes the stream to `fd`, which it owns: `close()` closes it.

    `text` mode writes only `session.result`'s text, `json` only that object,
    `stream-json` every event. `session.result` is the last line: any emit
    after it is a no-op, as is any emit once `.broken` is set.

    `on_broken` is called once, on the emitting thread and outside the lock.
    An event that could not be built (unknown type or field) is counted in
    `.dropped` and described in `.last_error`, which is how a caller's bug
    shows. Do not emit from a signal handler: the lock is not reentrant.

    There is no timer thread, so text waits for the next emit once
    `coalesce_s` has passed, not for the clock."""

    def __init__(self, fd: int, mode: str, *,
                 on_broken: Callable[[], None] | None = None,
                 stall_limit_s: float = STALL_LIMIT_S,
                 coalesce_s: float = COALESCE_S) -> None:
        if mode not in MODES:
            raise ValueError(f"unknown output mode {mode!r}")
        self.mode = mode
        self.broken = False
        self.dropped = 0
        self.last_error = ""
        self._fd = fd
        self._on_broken = on_broken
        self._notified = False
        self._stall_limit_s = stall_limit_s
        self._coalesce_s = coalesce_s
        self._lock = threading.Lock()
        self._poll = select.poll()
        self._poll.register(fd, select.POLLOUT)
        self._seq = 0
        self._out = bytearray()     # queued whole lines, minus what was written
        self._done = False          # session.result queued, or closed
        self._pending = ""          # raw token text not written yet
        self._pending_at = 0.0
        self._pending_key: tuple = (None, None)     # (turn, step)
        self._spilled = ""          # see _take_text
        self._spill_marked = False  # a marker went out in place of its end

    def emit(self, type: str, /, **fields: Any) -> None:
        self._guarded(type, lambda: self._emit(type, fields))

    def flush_deltas(self) -> None:
        """Write all pending token text now."""
        self._guarded("text.delta", self._release_text)

    def close(self) -> None:
        """Flush pending text, finish an interrupted line, close the fd. Safe
        to call twice."""
        self.flush_deltas()
        with self._lock:
            self._done = True
            fd, self._fd = self._fd, -1
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _guarded(self, what: str, fn: Callable[[], None]) -> None:
        notify = False
        with self._lock:
            if self.broken or self._fd < 0:
                return
            try:
                if not self._done:
                    fn()
            except Exception as e:
                # The exception's text could quote a value; its type cannot.
                self.dropped += 1
                self.last_error = f"{what}: {type(e).__name__}"
            try:
                self._drain()
            except Exception:       # closed pipe, or TimeoutError for a stall
                self.broken = True
                self._out.clear()
                self._pending = ""
            if self.broken and not self._notified:
                self._notified = notify = True
        if notify and self._on_broken is not None:
            try:
                self._on_broken()
            except Exception:
                pass

    # Everything below runs under the lock.

    def _emit(self, type: str, fields: dict) -> None:
        if type == "text.delta":
            self._add_text(**fields)
            return
        self._release_text()
        body = BUILDERS[type](**fields)
        if self.mode == "stream-json":
            self._queue(type, body)
        elif type == "session.result":
            if self.mode == "json":
                self._queue(type, body)
            elif body["text"]:
                text = redact(body["text"])
                self._out += text.encode("utf-8", "replace")
                self._out += b"" if text.endswith("\n") else b"\n"
        if type == "session.result":
            self._done = True

    def _queue(self, type: str, body: dict) -> None:
        seq = self._seq + 1
        event = {"v": MAJOR, "seq": seq, "ts": round(time.time(), 3), "type": type,
                 **_clean(body)}
        # ASCII escapes: a lone surrogate in model output still encodes.
        self._out += json.dumps(event, allow_nan=False).encode("ascii") + b"\n"
        self._seq = seq

    def _add_text(self, *, turn: int, step: int, text: str) -> None:
        if self.mode != "stream-json" or not text:
            return
        if self._pending_key != (turn, step):
            self._release_text()
            self._pending_key = (turn, step)
        now = time.monotonic()
        if not self._pending:
            self._pending_at = now
        self._pending += text
        if now - self._pending_at >= self._coalesce_s:
            self._pending_at = now
            self._queue_text(self._take_text(final=False))

    def _release_text(self) -> None:
        if self._pending:
            self._queue_text(self._take_text(final=True))

    def _queue_text(self, text: str) -> None:
        if text:
            turn, step = self._pending_key
            self._queue("text.delta", _text_delta(turn=turn, step=step, text=text))

    def _take_text(self, *, final: bool) -> str:
        """Redacted text that may go out now, taken off `_pending`.

        A tail that could be the start of a known secret stays behind until
        more text settles it. `final` lets it go, because another event is
        about to follow: a short tail as it is, a telling one (`_telling`) as
        the secret's redaction marker. That over-redacts ordinary text which
        happens to end, just before another event, in that much of a secret's
        start; the trade is intended. The raw tail is remembered in `_spilled`,
        so if the secret does continue afterwards its rest is withheld too,
        without a second marker when one already stands for it."""
        secrets = known_secret_values()
        buf, base = self._spilled + self._pending, len(self._spilled)
        tails = _open_tails(buf, secrets)
        hold = _before_secret(buf, min([at for at, _ in tails], default=len(buf)), secrets)
        cut = len(buf) if final else hold
        if cut <= base:
            return ""
        start = _before_secret(buf, base, secrets)
        end, marker = cut, ""
        telling = [t for t in tails if _telling(len(buf) - t[0], t[1])]
        if final and telling:
            # Longest tail first, then the first value in sort order.
            at, secret = min(telling)
            marker = redact(secret)
            end = _before_secret(buf, at, secrets)
        marked = bool(marker)
        out = redact(buf[start:end])
        if self._spill_marked:
            if out and start < base:
                whole = max((s for s in secrets if buf.startswith(s, start)), key=len)
                out = out.removeprefix(redact(whole))
            elif end < base:
                marker = ""
        self._spilled = buf[hold:] if final else ""
        self._spill_marked = marked
        self._pending = buf[cut:]
        return out + marker

    def _drain(self) -> None:
        """Write `_out` in chunks a writable pipe takes without blocking. The
        limit is time without PROGRESS, so a slow reader is not cut off."""
        last = time.monotonic()
        while self._out:
            left = last + self._stall_limit_s - time.monotonic()
            if left <= 0:
                raise TimeoutError("consumer stopped reading")
            if not self._poll.poll(max(1, math.ceil(left * 1000))):
                continue
            # Any other poll answer (hang-up, or macOS refusing to poll a
            # terminal) is settled by the write itself.
            try:
                n = os.write(self._fd, self._out[:_PIPE_BUF])
            except BlockingIOError:
                time.sleep(0.005)
                continue
            del self._out[:n]
            last = time.monotonic()
