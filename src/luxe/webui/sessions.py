"""The in-memory session table of `luxe webui`: who is logged in, and for how long.

Nothing here is written to disk and nothing is logged, so a restart logs everyone out and
removing a record is the whole of revocation. The table holds the SHA-256 of each cookie token,
never the token, and a record does not hold the hash either, so printing one cannot leak it.

Two limits that are easy to mix up are kept apart here:

* **Sessions** (logins): how many can be live, in total and per credential.
* **Children** (the luxe processes behind open pages): how many can run, in total and per session.

This is a plain library. It closes no socket and ends no process: the calls that remove sessions
return their records, and the server acts on them.
"""

from __future__ import annotations

import dataclasses
import hashlib
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

KINDS = ("hardware", "device", "grant")     # "grant": a code from the host's terminal, no key
ROLES = ("guest", "owner")
LIFETIME_SECONDS = 12 * 3600.0
IDLE_SECONDS = 2 * 3600.0
MAX_SESSIONS = 32
MAX_SESSIONS_PER_CREDENTIAL = 8
MAX_CHILDREN = 6
MAX_CHILDREN_PER_SESSION = 3


class SessionLimitError(Exception):
    """A new login was refused because too many sessions are live."""


@dataclass(frozen=True)
class SessionRecord:
    """A snapshot of one session. It is a copy: later changes to the table do not show in it.

    `session_id` names the session in logs. It is drawn separately from the token, so it says
    nothing about the token or its hash. `last_open_*` is when a websocket was last open (the
    login time if none ever was); it only matters while `sockets` is 0.
    """

    session_id: str
    credential_id: str
    kind: str
    created_wall: float
    created_monotonic: float
    expires_wall: float
    expires_monotonic: float
    last_open_wall: float
    last_open_monotonic: float
    sockets: int = 0
    children: int = 0
    role: str = "guest"


def _digest(token: str | None) -> bytes | None:
    """The key a token is stored under. A missing cookie has none."""
    if not token:
        return None
    # surrogatepass: a cookie full of rubbish must be unknown, not an exception.
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).digest()


class Sessions:
    """The session table. Every method is safe to call from any thread.

    A session ends 12 hours after login, or after 2 hours with no open websocket (a browser that
    restores its tabs also restores session cookies, so "closed the browser" cannot be trusted).
    An ended session is unusable at once, but stays in the table until `expire_due` or a
    `revoke*` call hands it back, so that the server can still close its sockets.
    """

    def __init__(
        self,
        *,
        lifetime_seconds: float = LIFETIME_SECONDS,
        idle_seconds: float = IDLE_SECONDS,
        max_sessions: int = MAX_SESSIONS,
        max_sessions_per_credential: int = MAX_SESSIONS_PER_CREDENTIAL,
        max_children: int = MAX_CHILDREN,
        max_children_per_session: int = MAX_CHILDREN_PER_SESSION,
        wall: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        limits = (lifetime_seconds, idle_seconds, max_sessions, max_sessions_per_credential,
                  max_children, max_children_per_session)
        if not all(limit > 0 for limit in limits):
            raise ValueError("session limits must be positive")
        self._lifetime = lifetime_seconds
        self._idle = idle_seconds
        self._max_sessions = max_sessions
        self._max_per_credential = max_sessions_per_credential
        self._max_children = max_children
        self._max_children_per_session = max_children_per_session
        self._wall = wall
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._records: dict[bytes, SessionRecord] = {}
        # Running processes by token hash. Kept apart from the records on purpose: a child of a
        # revoked session is still running until the server has ended it, and still counts.
        self._children: dict[bytes, int] = {}

    def __repr__(self) -> str:
        with self._lock:
            return f"Sessions(held={len(self._records)}, children={sum(self._children.values())})"

    def __len__(self) -> int:
        """Records held, including ended ones that `expire_due` has not collected yet."""
        with self._lock:
            return len(self._records)

    def _now(self) -> tuple[float, float]:
        return self._wall(), self._monotonic()

    def _expired(self, record: SessionRecord, now: tuple[float, float]) -> bool:
        # Either clock can end it. The monotonic clock can stop while a Mac sleeps, and the wall
        # clock can be set back, so neither may be the only judge.
        wall, mono = now
        if wall >= record.expires_wall or mono >= record.expires_monotonic:
            return True
        idle_for = max(wall - record.last_open_wall, mono - record.last_open_monotonic)
        return record.sockets == 0 and idle_for >= self._idle

    def _live(self, key: bytes | None, now: tuple[float, float]) -> SessionRecord | None:
        """The record under `key` if it has not ended. Call with the lock held."""
        record = self._records.get(key) if key is not None else None
        if record is None or self._expired(record, now):
            return None
        return record

    def _snapshot(self, key: bytes, record: SessionRecord) -> SessionRecord:
        return dataclasses.replace(record, children=self._children.get(key, 0))

    def _remove(self, keys: list[bytes]) -> list[SessionRecord]:
        return [self._snapshot(key, self._records.pop(key)) for key in keys]

    # --- logins ---

    def issue(self, credential_id: str, kind: str, role: str = "guest") -> str:
        """Start a session and return its new cookie token (32 random bytes, URL-safe).

        Raises `SessionLimitError` at either session limit. Nothing is evicted to make room.
        An unknown role is a guest, and so is every hardware key: it can be plugged in anywhere.
        """
        if kind not in KINDS:
            raise ValueError(f"session kind must be one of {KINDS}")
        token = secrets.token_urlsafe(32)
        wall, mono = now = self._now()
        record = SessionRecord(
            session_id=secrets.token_hex(8),
            credential_id=credential_id,
            kind=kind,
            created_wall=wall,
            created_monotonic=mono,
            expires_wall=wall + self._lifetime,
            expires_monotonic=mono + self._lifetime,
            last_open_wall=wall,
            last_open_monotonic=mono,
            role=role if role in ROLES and kind != "hardware" else "guest",
        )
        with self._lock:
            live = [r for r in self._records.values() if not self._expired(r, now)]
            if len(live) >= self._max_sessions:
                raise SessionLimitError("too many sessions")
            if sum(r.credential_id == credential_id for r in live) >= self._max_per_credential:
                raise SessionLimitError("too many sessions for this credential")
            self._records[_digest(token)] = record
        return token

    def lookup(self, token: str | None) -> SessionRecord | None:
        """The live session for a cookie token, or None. Looking up is not activity."""
        key, now = _digest(token), self._now()
        with self._lock:
            record = self._live(key, now)
            return None if record is None else self._snapshot(key, record)

    # --- websockets ---

    def socket_opened(self, token: str | None) -> bool:
        """Count one open websocket. False: no live session, so close the socket."""
        key, now = _digest(token), self._now()
        with self._lock:
            record = self._live(key, now)
            if record is None:
                return False
            self._records[key] = dataclasses.replace(record, sockets=record.sockets + 1)
            return True

    def socket_closed(self, token: str | None) -> None:
        """Uncount one websocket. The idle clock starts when the last one closes.

        A close with nothing open, or for a removed session, does nothing: it must neither raise
        into the server nor push the idle end further away.
        """
        key, (wall, mono) = _digest(token), self._now()
        with self._lock:
            record = self._records.get(key) if key is not None else None
            if record is None or record.sockets == 0:
                return
            self._records[key] = dataclasses.replace(
                record, sockets=record.sockets - 1, last_open_wall=wall, last_open_monotonic=mono)

    # --- children ---

    def _room_for_child(self, key: bytes | None, now: tuple[float, float]) -> bool:
        return (
            self._live(key, now) is not None
            and sum(self._children.values()) < self._max_children
            and self._children.get(key, 0) < self._max_children_per_session
        )

    def may_start_child(self, token: str | None) -> bool:
        """Whether a child could start now. Advisory: `child_started` is what decides."""
        key, now = _digest(token), self._now()
        with self._lock:
            return self._room_for_child(key, now)

    def child_started(self, token: str | None) -> bool:
        """Take a child slot, checking and counting in one step. False: do not start it."""
        key, now = _digest(token), self._now()
        with self._lock:
            if not self._room_for_child(key, now):
                return False
            self._children[key] = self._children.get(key, 0) + 1
            return True

    def child_ended(self, token: str | None) -> bool:
        """Give a slot back, also after the session is gone. False: there was none to give."""
        key = _digest(token)
        with self._lock:
            count = self._children.get(key, 0) if key is not None else 0
            if count == 0:
                return False
            if count == 1:
                del self._children[key]
            else:
                self._children[key] = count - 1
            return True

    # --- endings: each returns what it removed, for the server to close ---

    def revoke(self, token: str | None) -> list[SessionRecord]:
        """End one session (logout). The list is empty if there was none."""
        key = _digest(token)
        with self._lock:
            return self._remove([key] if key in self._records else [])

    def revoke_credential(self, credential_id: str) -> list[SessionRecord]:
        """End every session of one credential (a revoked key)."""
        with self._lock:
            return self._remove(
                [k for k, r in self._records.items() if r.credential_id == credential_id])

    def revoke_all(self) -> list[SessionRecord]:
        """End every session."""
        with self._lock:
            return self._remove(list(self._records))

    def expire_due(self) -> list[SessionRecord]:
        """Remove every session that has ended by age or idleness. The server calls this often."""
        now = self._now()
        with self._lock:
            return self._remove([k for k, r in self._records.items() if self._expired(r, now)])
