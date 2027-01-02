"""The in-memory session table of `luxe webui`: clocks are injected, nothing sleeps."""

from __future__ import annotations

import hashlib
import threading

import pytest

from luxe.webui.sessions import SessionLimitError, Sessions

HOUR = 3600.0


class Clock:
    """A wall clock and a monotonic clock that a test moves separately or together."""

    def __init__(self) -> None:
        self.wall = 1_000_000.0
        self.mono = 500.0

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds


def table(clock: Clock | None = None, **kwargs) -> Sessions:
    clock = clock or Clock()
    return Sessions(wall=lambda: clock.wall, monotonic=lambda: clock.mono, **kwargs)


# --- tokens ---


def test_issue_then_lookup():
    sessions = table()
    token = sessions.issue("cred-a", "hardware")
    record = sessions.lookup(token)
    assert record is not None
    assert (record.credential_id, record.kind) == ("cred-a", "hardware")
    assert record.sockets == 0 and record.children == 0
    assert record.expires_wall - record.created_wall == 12 * HOUR
    assert record.expires_monotonic - record.created_monotonic == 12 * HOUR


@pytest.mark.parametrize("bad", ["", "nope", None, "\udcff", "é" * 50])
def test_unknown_token_is_not_found_and_not_created(bad):
    sessions = table()
    sessions.issue("cred-a", "device")
    assert sessions.lookup(bad) is None
    assert sessions.socket_opened(bad) is False
    sessions.socket_closed(bad)
    assert sessions.may_start_child(bad) is False
    assert sessions.child_started(bad) is False
    assert sessions.child_ended(bad) is False
    assert sessions.revoke(bad) == []
    assert len(sessions) == 1


def test_each_login_gets_a_new_token_and_session_id():
    sessions = table()
    first = sessions.issue("cred-a", "hardware")
    second = sessions.issue("cred-a", "hardware")
    assert first != second
    assert len(first) >= 43  # 32 bytes as URL-safe base64
    assert set(first) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
    a, b = sessions.lookup(first), sessions.lookup(second)
    assert a.session_id != b.session_id
    digest = hashlib.sha256(first.encode()).hexdigest()
    assert a.session_id not in first and a.session_id not in digest


def test_unknown_kind_is_refused():
    sessions = table()
    with pytest.raises(ValueError):
        sessions.issue("cred-a", "password")
    assert len(sessions) == 0


@pytest.mark.parametrize("kind, role, got", [
    ("device", "owner", "owner"), ("device", "guest", "guest"), ("hardware", "owner", "guest"),
    ("device", "admin", "guest"), ("device", None, "guest"), ("device", ["owner"], "guest"),
])
def test_role_is_guest_unless_a_device_is_an_owner(kind, role, got):
    sessions = table()
    assert sessions.lookup(sessions.issue("cred-a", kind, role)).role == got
    assert sessions.lookup(sessions.issue("cred-b", kind)).role == "guest"


def test_the_table_does_not_store_the_token():
    sessions = table()
    token = sessions.issue("cred-a", "hardware")
    sessions.child_started(token)
    stored = repr(vars(sessions))
    assert token not in stored
    assert token.encode() not in stored.encode()
    assert hashlib.sha256(token.encode()).digest() in sessions._records


def test_repr_has_neither_token_nor_hash():
    sessions = table()
    token = sessions.issue("cred-a", "hardware")
    sessions.child_started(token)
    digest = hashlib.sha256(token.encode()).digest()
    for text in (repr(sessions), str(sessions), repr(sessions.lookup(token))):
        assert token not in text
        assert digest.hex() not in text
        assert repr(digest) not in text


# --- lifetime ---


def test_expiry_by_the_wall_clock_alone():
    """A sleeping Mac: the monotonic clock stops, the wall clock moves on."""
    clock = Clock()
    sessions = table(clock, idle_seconds=100 * HOUR)
    token = sessions.issue("cred-a", "hardware")
    clock.wall += 12 * HOUR - 1
    assert sessions.lookup(token) is not None
    clock.wall += 1
    assert sessions.lookup(token) is None


def test_expiry_by_the_monotonic_clock_alone():
    clock = Clock()
    sessions = table(clock, idle_seconds=100 * HOUR)
    token = sessions.issue("cred-a", "hardware")
    clock.mono += 12 * HOUR - 1
    assert sessions.lookup(token) is not None
    clock.mono += 1
    assert sessions.lookup(token) is None


def test_wall_clock_set_back_does_not_extend_a_session():
    clock = Clock()
    sessions = table(clock)
    token = sessions.issue("cred-a", "hardware")
    assert sessions.socket_opened(token)
    clock.advance(12 * HOUR)
    clock.wall -= 24 * HOUR
    assert sessions.lookup(token) is None
    assert [r.credential_id for r in sessions.expire_due()] == ["cred-a"]


def test_lifetime_is_a_constructor_argument_and_open_sockets_do_not_extend_it():
    clock = Clock()
    sessions = table(clock, lifetime_seconds=60)
    token = sessions.issue("cred-a", "hardware")
    sessions.socket_opened(token)
    clock.advance(60)
    assert sessions.lookup(token) is None
    assert sessions.socket_opened(token) is False
    assert sessions.may_start_child(token) is False
    assert sessions.child_started(token) is False


def test_lookup_of_an_expired_session_leaves_it_for_expire_due():
    """The server closes sockets from what expire_due returns, so lookup must not drop it."""
    clock = Clock()
    sessions = table(clock)
    token = sessions.issue("cred-a", "hardware")
    sessions.socket_opened(token)
    clock.advance(12 * HOUR)
    assert sessions.lookup(token) is None
    removed = sessions.expire_due()
    assert [r.sockets for r in removed] == [1]
    assert sessions.expire_due() == []


# --- idle end ---


@pytest.mark.parametrize("moving", ["both", "wall", "mono"])
def test_idle_end_with_no_socket(moving):
    clock = Clock()
    sessions = table(clock)
    token = sessions.issue("cred-a", "device")

    def move(seconds):
        if moving in ("both", "wall"):
            clock.wall += seconds
        if moving in ("both", "mono"):
            clock.mono += seconds

    move(2 * HOUR - 1)
    assert sessions.lookup(token) is not None  # looking up is not activity
    assert sessions.expire_due() == []
    move(1)
    assert sessions.lookup(token) is None
    assert len(sessions.expire_due()) == 1


def test_no_idle_end_while_a_socket_is_open_and_the_clock_restarts_after_the_last():
    clock = Clock()
    sessions = table(clock)
    token = sessions.issue("cred-a", "hardware")
    assert sessions.socket_opened(token)
    assert sessions.socket_opened(token)
    clock.advance(5 * HOUR)
    sessions.socket_closed(token)
    clock.advance(3 * HOUR)
    assert sessions.lookup(token).sockets == 1
    sessions.socket_closed(token)
    clock.advance(2 * HOUR - 1)
    record = sessions.lookup(token)
    assert record is not None and record.sockets == 0
    assert clock.wall - record.last_open_wall == 2 * HOUR - 1
    clock.advance(1)
    assert sessions.lookup(token) is None


def test_unbalanced_socket_closed_does_not_go_negative_or_restart_the_idle_clock():
    clock = Clock()
    sessions = table(clock)
    token = sessions.issue("cred-a", "hardware")
    clock.advance(HOUR)
    sessions.socket_closed(token)
    sessions.socket_closed(token)
    assert sessions.lookup(token).sockets == 0
    sessions.socket_opened(token)
    assert sessions.lookup(token).sockets == 1
    sessions.socket_closed(token)
    clock.advance(HOUR)
    sessions.socket_closed(token)
    clock.advance(HOUR)
    assert sessions.lookup(token) is None


def test_socket_closed_after_revoke_is_harmless():
    sessions = table()
    token = sessions.issue("cred-a", "hardware")
    sessions.socket_opened(token)
    sessions.revoke(token)
    sessions.socket_closed(token)
    assert len(sessions) == 0


# --- limits ---


def test_session_limit_per_credential():
    sessions = table()
    for _ in range(8):
        sessions.issue("cred-a", "hardware")
    with pytest.raises(SessionLimitError):
        sessions.issue("cred-a", "hardware")
    assert len(sessions) == 8
    sessions.issue("cred-b", "device")


def test_session_limit_in_total():
    sessions = table()
    for i in range(32):
        sessions.issue(f"cred-{i}", "hardware")
    with pytest.raises(SessionLimitError):
        sessions.issue("cred-new", "hardware")
    assert len(sessions) == 32


def test_an_expired_session_does_not_count_towards_a_limit():
    clock = Clock()
    sessions = table(clock, max_sessions=1, max_sessions_per_credential=1)
    sessions.issue("cred-a", "hardware")
    clock.advance(2 * HOUR)
    sessions.issue("cred-a", "hardware")
    assert len(sessions.expire_due()) == 1
    assert len(sessions) == 1


def test_child_limit_per_session():
    sessions = table()
    token = sessions.issue("cred-a", "hardware")
    for _ in range(3):
        assert sessions.may_start_child(token)
        assert sessions.child_started(token)
    assert sessions.may_start_child(token) is False
    assert sessions.child_started(token) is False
    assert sessions.lookup(token).children == 3
    assert sessions.child_ended(token)
    assert sessions.may_start_child(token)


def test_child_limit_in_total_and_unbalanced_child_ended():
    sessions = table()
    tokens = [sessions.issue("cred-a", "hardware") for _ in range(3)]
    assert sessions.child_ended(tokens[2]) is False
    for token in tokens[:2]:
        for _ in range(3):
            assert sessions.child_started(token)
    assert sessions.may_start_child(tokens[2]) is False
    assert sessions.child_started(tokens[2]) is False
    assert sessions.child_ended(tokens[0])
    assert sessions.child_started(tokens[2])


def test_a_child_counts_until_it_ends_even_after_its_session_is_gone():
    sessions = table(max_children=1)
    old = sessions.issue("cred-a", "hardware")
    assert sessions.child_started(old)
    assert [r.children for r in sessions.revoke(old)] == [1]
    new = sessions.issue("cred-a", "hardware")
    assert sessions.may_start_child(new) is False
    assert sessions.child_ended(old)
    assert sessions.child_ended(old) is False
    assert sessions.child_started(new)


@pytest.mark.parametrize("name", [
    "lifetime_seconds", "idle_seconds", "max_sessions", "max_sessions_per_credential",
    "max_children", "max_children_per_session",
])
def test_a_limit_that_is_not_positive_is_refused(name):
    with pytest.raises(ValueError):
        table(**{name: 0})


# --- revocation ---


def test_revoke_returns_the_removed_record_once():
    sessions = table()
    token = sessions.issue("cred-a", "hardware")
    other = sessions.issue("cred-a", "hardware")
    wanted = sessions.lookup(token)
    assert sessions.revoke(token) == [wanted]
    assert sessions.revoke(token) == []
    assert sessions.lookup(token) is None
    assert sessions.lookup(other) is not None


def test_revoke_credential_removes_all_of_that_key_only():
    sessions = table()
    a = [sessions.issue("cred-a", "hardware") for _ in range(2)]
    b = sessions.issue("cred-b", "device")
    ids = {sessions.lookup(t).session_id for t in a}
    assert {r.session_id for r in sessions.revoke_credential("cred-a")} == ids
    assert sessions.revoke_credential("cred-a") == []
    assert all(sessions.lookup(t) is None for t in a)
    assert sessions.lookup(b) is not None


def test_revoke_all():
    sessions = table()
    tokens = [sessions.issue(c, "hardware") for c in ("cred-a", "cred-b")]
    assert {r.credential_id for r in sessions.revoke_all()} == {"cred-a", "cred-b"}
    assert sessions.revoke_all() == []
    assert all(sessions.lookup(t) is None for t in tokens)


def test_expire_due_returns_only_the_expired():
    clock = Clock()
    sessions = table(clock)
    idle = sessions.issue("cred-idle", "device")
    busy = sessions.issue("cred-busy", "hardware")
    sessions.socket_opened(busy)
    clock.advance(2 * HOUR)
    fresh = sessions.issue("cred-fresh", "hardware")
    assert [r.credential_id for r in sessions.expire_due()] == ["cred-idle"]
    assert sessions.expire_due() == []
    assert sessions.lookup(idle) is None
    assert sessions.lookup(busy) and sessions.lookup(fresh)


# --- threads ---


def test_threads_issuing_and_looking_up_leave_a_consistent_table():
    sessions = table(max_sessions=10_000, max_sessions_per_credential=10_000, max_children=10_000)
    errors: list[BaseException] = []
    issued: list[str] = []

    def hammer(credential: str) -> None:
        try:
            for i in range(300):
                token = sessions.issue(credential, "hardware")
                assert sessions.lookup(token).credential_id == credential
                assert sessions.socket_opened(token)
                assert sessions.child_started(token)
                sessions.expire_due()
                sessions.socket_closed(token)
                assert sessions.child_ended(token)
                if i % 3 == 0:
                    assert len(sessions.revoke(token)) == 1
                else:
                    issued.append(token)
        except BaseException as exc:  # surfaced in the main thread
            errors.append(exc)

    threads = [threading.Thread(target=hammer, args=(c,)) for c in ("cred-a", "cred-b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len(sessions) == len(issued) == 400
    assert all(sessions.lookup(t).sockets == 0 for t in issued)
    assert len(sessions.revoke_all()) == 400
