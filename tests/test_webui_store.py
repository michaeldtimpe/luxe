"""The webui login's store: crash safety, two processes, refusals to load, counters, the window, the audit log.

Crash tests kill a real child process at each step (`os._exit`, so no cleanup code runs). Multi-process tests
run small driver scripts against the same folder. Clocks are injected; nothing sleeps.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from luxe.webui import store as store_mod
from luxe.webui.store import (
    AUDIT_KEYS,
    AuditFailed,
    CounterRefused,
    CredentialGone,
    DuplicateCredential,
    Store,
    StoreUntrusted,
    WindowRefused,
)
from luxe.webui.webauthn import G

X, Y = G[:2]                            # any point on the curve will do
KEY_A, KEY_B, KEY_C = "QUFBQQ", "QkJCQg", "Q0NDQw"
SRC = Path(store_mod.__file__).resolve().parents[2]

DRIVER_HEAD = f"""
import os, sys
from pathlib import Path
from luxe.webui import store as m
s = m.Store(Path(sys.argv[1]))
def enroll(i, label="key", counter=0):
    return s.add(credential_id=i, x={X}, y={Y}, counter=counter, label=label, kind="hardware", rp_id="example.com")
"""


class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def folder(tmp_path) -> Path:
    return tmp_path / "home" / "webui"


@pytest.fixture
def clocks() -> tuple[Clock, Clock]:
    return Clock(1_800_000_000.0), Clock(5_000.0)


@pytest.fixture
def s(folder, clocks) -> Store:
    return Store(folder, wall=clocks[0], mono=clocks[1])


def enroll(s: Store, cred_id: str = KEY_A, counter: int = 0, label: str = "key", kind: str = "hardware"):
    return s.add(credential_id=cred_id, x=X, y=Y, counter=counter, label=label, kind=kind, rp_id="example.com")


def child(folder: Path, body: str, *args: str) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    return subprocess.Popen([sys.executable, "-c", DRIVER_HEAD + body, str(folder), *args], env=env, text=True,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def finish(p: subprocess.Popen, code: int = 0) -> str:
    out, err = p.communicate(timeout=60)
    assert p.returncode == code, err
    return out


def start_together(*children: subprocess.Popen) -> None:
    for p in children:
        assert p.stdout.readline() == "ready\n", p.stderr.read()
    for p in children:
        p.stdin.write("go\n")
        p.stdin.flush()


def temps(folder: Path) -> list[str]:
    return [n for n in os.listdir(folder) if n.endswith(".tmp")]


def assert_modes(folder: Path) -> None:
    assert stat.S_IMODE(os.lstat(folder).st_mode) == 0o700
    for name in os.listdir(folder):
        assert stat.S_IMODE(os.lstat(folder / name).st_mode) == 0o600, name


def test_default_folder_is_under_the_luxe_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert Store().folder == tmp_path / ".luxe" / "webui"


def test_round_trip_and_no_folder_made_by_reading(s, folder):
    assert s.load() == {} and s.read_audit() == ([], 0) and s.peek_window() is None and not s.close_window()
    assert not folder.exists()
    a, b = enroll(s, KEY_A, 7), enroll(s, KEY_B, label="phone", kind="device")
    assert list(s.load().values()) == [a, b]
    with pytest.raises(DuplicateCredential):
        enroll(s, KEY_A)
    assert s.revoke(KEY_A) == a
    assert list(s.load()) == [KEY_B]
    with pytest.raises(CredentialGone):
        s.revoke(KEY_A)


@pytest.mark.parametrize("change", [
    {"credential_id": "a b"}, {"credential_id": ""}, {"y": Y + 1}, {"counter": -1}, {"counter": True},
    {"counter": 1 << 32}, {"label": ""}, {"label": "a\nb"}, {"label": "x" * 65}, {"kind": "other"},
    {"rp_id": "https://example.com"},
])
def test_bad_fields_are_not_enrolled(s, change):
    good = {"credential_id": KEY_A, "x": X, "y": Y, "counter": 0, "label": "k", "kind": "hardware",
            "rp_id": "example.com"}
    with pytest.raises(ValueError):
        s.add(**{**good, **change})
    assert s.load() == {}


# ---------------------------------------------------------------- crashes

DIE = {
    "half of the temp file": ("""
def die(fd, data):
    os.write(fd, data[:len(data) // 2]); os._exit(9)
m._write_all = die""", False, True),
    "after temp write": ("m._fsync_file = lambda fd: os._exit(9)", False, True),
    "after fsync": ("os.replace = lambda a, b: os._exit(9)", False, True),
    "after replace": ("""
real = os.replace
def die(a, b):
    real(a, b); os._exit(9)
os.replace = die""", True, False),
    "before folder fsync": ("m._fsync_folder = lambda f: os._exit(9)", True, False),
}


@pytest.mark.parametrize("step", DIE)
def test_killed_at_each_write_step(s, folder, step):
    patch, is_new, leaves_temp = DIE[step]
    enroll(s, KEY_A, 1)
    finish(child(folder, patch + f"\nenroll({KEY_B!r})\n"), 9)
    assert list(s.load()) == ([KEY_A, KEY_B] if is_new else [KEY_A])
    assert bool(temps(folder)) == leaves_temp
    enroll(s, KEY_C)                    # the next run is not confused, and clears up
    assert list(s.load()) == ([KEY_A, KEY_B, KEY_C] if is_new else [KEY_A, KEY_C])
    assert not temps(folder)
    assert_modes(folder)


@pytest.mark.parametrize("where", ["_write_all", "_fsync_file", "os.replace", "_fsync_folder"])
def test_an_io_error_at_each_step_raises_and_cleans_up(s, folder, monkeypatch, where):
    enroll(s, KEY_A, 1)

    def fail(*a):
        raise OSError(28, "No space left on device")
    with monkeypatch.context() as m:
        m.setattr(os if where == "os.replace" else store_mod, where.removeprefix("os."), fail)
        with pytest.raises(OSError):
            s.bump_counter(KEY_A, 2)
    assert s.load()[KEY_A].counter == (2 if where == "_fsync_folder" else 1)
    assert not temps(folder)


def test_write_order(s, monkeypatch):
    """Durable means: data flushed before the rename, folder flushed after it."""
    enroll(s)
    steps = []
    for owner, name in ((store_mod, "_write_all"), (store_mod, "_fsync_file"), (os, "replace"),
                        (store_mod, "_fsync_folder")):
        real = getattr(owner, name)
        monkeypatch.setattr(owner, name, lambda *a, real=real, name=name: (steps.append(name), real(*a))[1])
    s.bump_counter(KEY_A, 5)
    assert steps == ["_write_all", "_fsync_file", "replace", "_fsync_folder"]


def test_sweep_leaves_other_files_alone(s, folder):
    enroll(s)
    (folder / "notes.tmp").write_text("mine")
    (folder / ".credentials.json.0123456789abcdef.tmp").write_text("{")
    s.bump_counter(KEY_A, 1)
    assert temps(folder) == ["notes.tmp"]


# ---------------------------------------------------------------- two processes

def test_a_counter_save_never_brings_back_a_revoked_key(s, folder):
    ids = [f"keyid-{i}" for i in range(10, 30)]
    enroll(s, KEY_A)
    for i in ids:
        enroll(s, i)
    bumper = child(folder, f"""
print("ready", flush=True); sys.stdin.readline()
n = 0
while len(s.load()) > 1:
    n += 1
    s.bump_counter({KEY_A!r}, n)
for _ in range(20):
    n += 1
    s.bump_counter({KEY_A!r}, n)
print(n)
""")
    revoker = child(folder, f"""
print("ready", flush=True); sys.stdin.readline()
for i in {ids!r}:
    s.revoke(i)
    assert i not in s.load(), "came back: " + i
""")
    start_together(bumper, revoker)
    try:
        finish(revoker)
        bumps = int(finish(bumper))
    finally:
        bumper.kill()
        revoker.kill()
    assert list(s.load()) == [KEY_A]
    assert s.load()[KEY_A].counter == bumps
    assert sum(r["event"] == "revocation" for r in s.read_audit().records) == len(ids)


def test_two_processes_adding_keys_lose_none(s, folder):
    body = """
print("ready", flush=True); sys.stdin.readline()
for i in range(10, 25):
    enroll(sys.argv[2] + str(i))
"""
    both = child(folder, body, "aaaaaa"), child(folder, body, "bbbbbb")     # also races to make the folder
    start_together(*both)
    for p in both:
        finish(p)
    assert set(s.load()) == {f"{who}{i}" for who in ("aaaaaa", "bbbbbb") for i in range(10, 25)}
    log = s.read_audit()
    assert len(log.records) == 30 and log.damaged == 0
    assert_modes(folder)


# ---------------------------------------------------------------- refuse to load

def entry(**change) -> dict:
    return {"id": KEY_A, "x": f"{X:064x}", "y": f"{Y:064x}", "counter": 0, "label": "k", "kind": "hardware",
            "rp_id": "example.com", "enrolled_at": "2027-01-01T00:00:00Z", "clone_warning_at": None, **change}


def doc(*entries) -> str:
    return json.dumps({"v": 1, "credentials": list(entries)})


@pytest.mark.parametrize("text", [
    "", "{", "null", "[]", "3", "{}", '"x"', '{"v": 2, "credentials": []}', '{"v": 1, "credentials": {}}',
    '{"v": 1, "credentials": [1]}', "[" * 100_000, doc(entry(), entry()), doc(entry(extra=1)),
    doc(entry(counter="1")), doc(entry(counter=-1)), doc(entry(x="00" * 32)), doc(entry(x=X)), doc(entry(id="a b")),
    doc(entry(id=None)), doc(entry(kind="none")), doc(entry(kind=[])), doc(entry(enrolled_at="yesterday")),
    doc(entry(label=None)), doc({k: v for k, v in entry().items() if k != "y"}),
], ids=lambda t: t[:24])
def test_damaged_file_refuses_and_is_not_overwritten(s, folder, text):
    enroll(s)
    (folder / "credentials.json").write_text(text)
    for call in (s.load, lambda: enroll(s, KEY_B), lambda: s.revoke(KEY_A), lambda: s.bump_counter(KEY_A, 1)):
        with pytest.raises(StoreUntrusted):
            call()
    assert (folder / "credentials.json").read_text() == text


def test_a_well_formed_file_loads(s, folder):
    enroll(s)
    (folder / "credentials.json").write_text(doc(entry()))      # the control for the cases above
    assert list(s.load()) == [KEY_A]


@pytest.mark.parametrize("mode", [0o620, 0o602, 0o666])
@pytest.mark.parametrize("name", ["credentials.json", "."])
def test_writable_by_others_refuses(s, folder, name, mode):
    enroll(s)
    (folder / name).chmod(mode | (0o100 if name == "." else 0))
    for call in (s.load, lambda: s.bump_counter(KEY_A, 1)):
        with pytest.raises(StoreUntrusted, match="written by other users"):
            call()


def test_only_readable_by_others_is_tightened(s, folder):
    enroll(s)
    folder.chmod(0o755)
    (folder / "credentials.json").chmod(0o644)
    assert s.load()
    assert_modes(folder)


@pytest.mark.parametrize("dangling", [False, True])
def test_symlinked_file_refuses(s, folder, tmp_path, dangling):
    enroll(s)
    real = tmp_path / "elsewhere.json"
    (folder / "credentials.json").rename(real)
    (folder / "credentials.json").symlink_to(real)
    if dangling:
        real.unlink()                   # must not read as "no credentials"
    with pytest.raises(StoreUntrusted, match="symlink"):
        s.load()


@pytest.mark.parametrize("dangling", [False, True])
def test_symlinked_folder_refuses(s, folder, tmp_path, dangling):
    enroll(s)
    folder.rename(tmp_path / "elsewhere")
    folder.symlink_to(tmp_path / ("nowhere" if dangling else "elsewhere"))
    for call in (s.load, lambda: enroll(s, KEY_B), s.peek_window, s.read_audit):
        with pytest.raises(StoreUntrusted, match="symlink"):
            call()


def test_a_fifo_refuses_and_does_not_hang(s, folder):
    enroll(s)
    (folder / "credentials.json").unlink()
    os.mkfifo(folder / "credentials.json", 0o600)
    with pytest.raises(StoreUntrusted, match="regular file"):
        s.load()


def test_file_of_another_user_refuses(s, monkeypatch):
    """A file owned by somebody else needs root to make, so the process's own id is moved instead."""
    enroll(s)
    monkeypatch.setattr(os, "geteuid", lambda uid=os.geteuid(): uid + 1)
    with pytest.raises(StoreUntrusted, match="another user"):
        s.load()


# ---------------------------------------------------------------- counters

@pytest.mark.parametrize("stored, new, accepted", [(5, 6, True), (0, 1, True), (0, 0, True),
                                                   (5, 5, False), (5, 4, False), (5, 0, False)])
def test_counter_rule(s, folder, stored, new, accepted):
    before = enroll(s, KEY_A, stored)
    if accepted:
        assert s.bump_counter(KEY_A, new) == s.load()[KEY_A]
        assert s.load()[KEY_A].counter == new and s.load()[KEY_A].clone_warning_at is None
        return
    with pytest.raises(CounterRefused):
        s.bump_counter(KEY_A, new, forwarded_for="192.0.2.7")
    after = s.load()[KEY_A]
    assert after.counter == stored and after.clone_warning_at == before.enrolled_at      # same injected time
    last = s.read_audit().records[-1]
    assert last["event"] == "counter_warning" and last["credential_id"] == KEY_A
    assert last["forwarded_for"] == "192.0.2.7"
    assert s.bump_counter(KEY_A, stored + 1).clone_warning_at      # the owner still gets in, the mark stays


def test_counter_of_a_revoked_key(s):
    enroll(s)
    s.revoke(KEY_A)
    for n in (0, 9):
        with pytest.raises(CredentialGone):
            s.bump_counter(KEY_A, n)
    assert s.load() == {}


def test_a_refused_counter_stays_refused_when_the_log_cannot_be_written(s, folder):
    enroll(s, KEY_A, 5)
    (folder / "audit.jsonl").chmod(0o666)
    with pytest.raises(CounterRefused):
        s.bump_counter(KEY_A, 5)
    assert s.load()[KEY_A].clone_warning_at
    with pytest.raises(AuditFailed, match="the key is revoked, but"):
        s.revoke(KEY_A)
    assert s.load() == {}


# ---------------------------------------------------------------- the window

def refused(s: Store, code: str, kind: str = "hardware", label: str = "key") -> tuple[str, int]:
    with pytest.raises(WindowRefused) as e:
        s.consume_window(code, kind, label)
    return e.value.reason, e.value.attempts_left


def test_window_opened_here_and_consumed_in_another_process(folder):
    s = Store(folder)                   # the real clocks: both must mean the same in the other process
    opened = s.open_window("hardware", "key", recover=True)
    p = child(folder, "w = s.consume_window(sys.argv[2], 'hardware', 'key'); print(w.id, w.recover)", opened.code)
    assert finish(p).split() == [opened.window.id, "True"]
    assert not (folder / "window.json").exists()
    assert refused(s, opened.code) == ("no-window", 0)


def test_the_code_is_in_no_file_and_not_in_the_repr(s, folder):
    opened = s.open_window("device", "phone")
    plain = opened.code.replace("-", "")
    assert re.fullmatch(r"([0-9A-HJKMNP-TV-Z]{4}-){2}[0-9A-HJKMNP-TV-Z]{4}", opened.code)
    refused(s, "0000-0000-0000", "device", "phone")
    for name in os.listdir(folder):
        text = (folder / name).read_text()
        assert opened.code not in text and plain not in text
    assert opened.code not in repr(opened)
    assert_modes(folder)


def test_a_code_may_be_typed_loosely(s, monkeypatch):
    monkeypatch.setattr(store_mod.secrets, "choice", lambda seq: "01"[len(seq) % 2])
    opened = s.open_window("hardware", "key")
    assert opened.code == "0000-0000-0000"
    assert s.consume_window(" oooo oooo-OOOO ", "hardware", "key") == opened.window


def test_five_wrong_codes_close_the_window(s, folder, clocks):
    code = s.open_window("hardware", "key").code
    for left in (4, 3, 2, 1, 0):
        # A new Store each time: the count is on disk, a restart gives no extra tries.
        assert refused(Store(folder, wall=clocks[0], mono=clocks[1]), "wrong") == ("wrong-code", left)
    assert refused(s, code) == ("no-window", 0)
    assert not (folder / "window.json").exists()
    events = [(r["event"], r.get("reason")) for r in s.read_audit().records]
    assert events == [("window_opened", None)] + [("window_failed", "wrong-code")] * 5 \
        + [("window_closed", "too-many-wrong-codes")]


def test_four_wrong_codes_do_not(s):
    opened = s.open_window("hardware", "key")
    for _ in range(4):
        refused(s, "")
    assert s.peek_window().attempts_left == 1
    assert s.consume_window(opened.code, "hardware", "key").id == opened.window.id


@pytest.mark.parametrize("kind, label", [("device", "key"), ("hardware", "other")])
def test_right_code_for_another_kind_or_label(s, kind, label):
    opened = s.open_window("hardware", "key")
    assert refused(s, opened.code, kind, label) == ("wrong-kind-or-label", 4)
    assert s.consume_window(opened.code, "hardware", "key")


@pytest.mark.parametrize("wall, mono, alive", [
    (599, 599, True), (600, 599, False), (599, 600, False), (-9999, 600, False),    # asleep; wall clock set back
    (10, -1, False),                                                                # restarted
])
def test_expiry_by_either_clock(s, folder, clocks, wall, mono, alive):
    opened = s.open_window("hardware", "key")
    clocks[0].t += wall
    clocks[1].t += mono
    if alive:
        assert s.peek_window() == opened.window
        return
    assert refused(s, opened.code) == ("expired", 0)
    assert not (folder / "window.json").exists()
    assert s.read_audit().records[-1]["reason"] == "expired"


def test_peek_removes_an_expired_window(s, folder, clocks):
    s.open_window("hardware", "key", 30)
    clocks[1].t += 30
    assert s.peek_window() is None
    assert not (folder / "window.json").exists()


def test_a_second_window_replaces_the_first(s):
    first = s.open_window("hardware", "key")
    second = s.open_window("hardware", "key")
    assert (first.replaced, second.replaced) == (False, True)
    assert refused(s, first.code) == ("wrong-code", 4)
    assert not s.close_window(first.window.id)          # the first CLI's Ctrl-C leaves the second alone
    assert s.consume_window(second.code, "hardware", "key") == replace(second.window, attempts_left=4)


def test_close_is_idempotent(s, folder):
    opened = s.open_window("hardware", "key")
    assert s.close_window(opened.window.id) is True
    assert s.close_window(opened.window.id) is False and s.close_window() is False
    assert refused(s, opened.code) == ("no-window", 0)


def test_a_damaged_window_grants_nothing_and_can_be_replaced(s, folder):
    code = s.open_window("hardware", "key").code
    row = json.loads((folder / "window.json").read_text())
    (folder / "window.json").write_text(json.dumps({**row, "wrong_codes": -100}))
    with pytest.raises(StoreUntrusted):
        s.consume_window(code, "hardware", "key")
    assert s.open_window("hardware", "key").replaced
    (folder / "window.json").write_text("{")
    assert s.close_window() is True and s.peek_window() is None


def test_a_wrong_try_that_cannot_be_counted_is_not_answered(s, monkeypatch):
    s.open_window("hardware", "key")

    def fail(*a):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(store_mod, "_write_all", fail)
    with pytest.raises(OSError):
        s.consume_window("wrong", "hardware", "key")


def test_a_window_that_cannot_be_logged_is_not_opened(s, folder):
    enroll(s)
    (folder / "audit.jsonl").chmod(0o666)
    with pytest.raises(AuditFailed):
        s.open_window("hardware", "key")
    assert s.peek_window() is None


@pytest.mark.parametrize("args, kw", [(("other", "k"), {}), (("device", ""), {}), (("device", "k", 0), {}),
                                      (("device", "k", 1e9), {}), (("device", "k"), {"recover": True})])
def test_bad_window_arguments(s, args, kw):
    with pytest.raises(ValueError):
        s.open_window(*args, **kw)


# ---------------------------------------------------------------- audit

def test_audit_records_are_whole_lines_with_fixed_keys(s, folder):
    enroll(s, KEY_A, 3, label="häuschen")
    s.audit("login", credential_id=KEY_A, forwarded_for="2001:db8::1")
    s.audit("refusal", reason="bad-signature", credential_id="c2VjcmV0", forwarded_for="<b>hello</b>")
    s.consume_window(s.open_window("hardware", "key").code, "hardware", "key")
    s.revoke(KEY_A)
    raw = (folder / "audit.jsonl").read_bytes()
    assert raw.endswith(b"\n") and b"hello" not in raw and b"c2VjcmV0" not in raw
    records = [json.loads(line) for line in raw.splitlines()]
    assert s.read_audit() == (records, 0)
    assert [r["event"] for r in records] == ["enrollment", "login", "refusal", "window_opened", "window_closed",
                                             "revocation"]
    assert all(set(r) <= set(AUDIT_KEYS) for r in records)
    assert AUDIT_KEYS == ("time", "event", "credential_id", "label", "kind", "role", "forwarded_for",
                          "browser", "reason")
    assert records[1] == {"time": "2027-01-15T08:00:00Z", "event": "login", "credential_id": KEY_A,
                          "label": "häuschen", "kind": "hardware", "role": "guest",
                          "forwarded_for": "2001:db8::1"}
    assert records[2]["forwarded_for"] == "not-an-address" and "credential_id" not in records[2]
    assert_modes(folder)


def test_audit_has_no_way_in_for_text(s):
    for kw in ({"text": "hi"}, {"code": "x"}, {"label": "hi"}):
        with pytest.raises(TypeError):
            s.audit("login", **kw)
    for event, reason in (("login", "hi"), ("refusal", "my chat text"), ("refusal", None), ("chat", None),
                          ("enrollment", None)):
        with pytest.raises(ValueError):
            s.audit(event, reason=reason)
    s.audit("login", forwarded_for="fe80::1%my-chat-text")
    assert s.read_audit().records[-1]["forwarded_for"] == "not-an-address"


def test_truncated_last_line(s, folder):
    enroll(s)
    s.audit("login", credential_id=KEY_A)
    log = folder / "audit.jsonl"
    log.write_bytes(log.read_bytes()[:-20])
    assert [r["event"] for r in s.read_audit().records] == ["enrollment"] and s.read_audit().damaged == 1
    s.audit("login", credential_id=KEY_A)       # not glued to the torn line
    assert [r["event"] for r in s.read_audit().records] == ["enrollment", "login"] and s.read_audit().damaged == 1


def test_a_refusal_can_be_logged_while_the_credentials_are_damaged(s, folder):
    enroll(s)
    (folder / "credentials.json").write_text("{")
    s.audit("refusal", reason="store", credential_id=KEY_A)
    assert s.read_audit().records[-1]["reason"] == "store"


def test_symlinked_audit_log_is_not_followed(s, folder, tmp_path):
    enroll(s)
    (folder / "audit.jsonl").unlink()
    (folder / "audit.jsonl").symlink_to(tmp_path / "target")
    with pytest.raises(AuditFailed):
        s.audit("login", credential_id=KEY_A)
    assert not (tmp_path / "target").exists()


def test_ephemeral_mode_does_not_silence_service_state(s, monkeypatch):
    monkeypatch.setattr("luxe.ephemeral._EPHEMERAL", True)
    enroll(s)
    assert s.load() and s.read_audit().records


def test_modes_after_every_operation_under_an_open_umask(s, folder):
    old = os.umask(0)
    try:
        for step in (lambda: enroll(s), lambda: s.bump_counter(KEY_A, 3), lambda: refused(s, "x"),
                     lambda: s.open_window("hardware", "key"), lambda: refused(s, "x"), s.peek_window,
                     s.close_window, lambda: s.audit("login"), lambda: s.revoke(KEY_A), s.load, s.read_audit):
            step()
            assert_modes(folder)
    finally:
        os.umask(old)


# --- roles, recovery windows, logout-all ---


def test_a_file_from_before_roles_is_read_as_guest(s, folder):
    enroll(s)
    enroll(s, KEY_B, kind="device")
    f = folder / "credentials.json"
    old = json.loads(f.read_text())
    for e in old["credentials"]:
        del e["role"]
    f.write_text(json.dumps(old))
    assert {c.role for c in s.load().values()} == {"guest"}
    assert "role" not in f.read_text()              # reading writes nothing
    s.bump_counter(KEY_A, 1)
    assert [e["role"] for e in json.loads(f.read_text())["credentials"]] == ["guest", "guest"]


@pytest.mark.parametrize("kind, role", [("hardware", "owner"), ("device", "admin"), ("device", None), ("device", 1)])
def test_a_role_that_cannot_be_refuses(s, folder, kind, role):
    with pytest.raises(ValueError):
        s.add(credential_id=KEY_A, x=X, y=Y, counter=0, label="k", kind=kind, rp_id="example.com", role=role)
    with pytest.raises(ValueError):
        s.open_window(kind, "k", role=role)
    enroll(s, kind=kind)
    f = folder / "credentials.json"
    data = json.loads(f.read_text())
    data["credentials"][0]["role"] = role
    f.write_text(json.dumps(data))
    with pytest.raises(StoreUntrusted):
        s.load()


def test_the_window_carries_the_role(s):
    opened = s.open_window("device", "phone", role="owner")
    assert s.peek_window().role == "owner"
    assert s.consume_window(opened.code, "device", "phone").role == "owner"


def test_logout_all_changes_the_mark_every_time(s, folder):
    assert s.logout_mark() is None and not folder.exists()
    s.end_all_sessions()
    first = s.logout_mark()
    s.end_all_sessions()
    assert first and s.logout_mark() not in (None, first)
    assert [r["event"] for r in s.read_audit().records] == ["logout_all"] * 2
    assert_modes(folder)
