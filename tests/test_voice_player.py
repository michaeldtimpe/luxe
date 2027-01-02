"""The player runs the operator's speak program: one at a time, and nothing is left behind.

The programs here are fakes written into a temp folder. Each records its pid, argv, environment and
what happened to it in `<pid>.<what>` files, so the tests look at real processes."""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from luxe.voice import player as player_mod
from luxe.voice.player import GRACE_S, Player, SpeakResult

MARKER = "zebra-marker-text"
TEXT = f"{MARKER}: Grüße, 日本語, naïve\nsecond line"

FAKE = r'''
import json, os, signal, subprocess, sys, time
mode, folder = sys.argv[1], sys.argv[2]

def record(what, value):
    target = os.path.join(folder, f"{os.getpid()}.{what}")
    with open(target + ".part", "w", encoding="utf-8") as f:
        json.dump(value, f)
    os.replace(target + ".part", target)

def on_term(signum, frame):
    record("term", time.time())
    if mode != "stubborn":
        sys.exit(143)

signal.signal(signal.SIGTERM, on_term)
if mode in ("parent", "leaves-child"):
    child = subprocess.Popen([sys.executable, sys.argv[0], "stubborn-child" if mode == "parent" else "sleep", folder],
                             stdin=subprocess.DEVNULL)
    record("child", child.pid)
record("start", {"argv": sys.argv, "env": dict(os.environ), "cwd": os.getcwd(), "pgid": os.getpgid(0)})
if mode in ("sleep", "stubborn", "stubborn-child"):       # never reads stdin
    end = time.time() + 60
    while time.time() < end:
        time.sleep(0.05)
if mode == "flood":
    for _ in range(40):
        os.write(1, b"o" * 65536)
        os.write(2, b"e" * 65536)
text = sys.stdin.buffer.read().decode("utf-8")
record("text", text)
if mode == "parent":
    child.wait()
if mode == "ok":
    time.sleep(0.1)
if mode == "slow":
    time.sleep(60)
if mode == "line":
    print("\x1b[31mno such voice\x1b[0m\nmore")
if mode == "blank":
    print()
if mode == "exit3":
    sys.exit(3)
if mode == "line3":
    print("bad key")
    sys.exit(3)
if mode == "notice":
    print("quota is low", file=sys.stderr)
'''


class Fakes:
    """The fake program, and what its runs recorded."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder / "runs"
        self.folder.mkdir()
        self.script = folder / "fake_speak_program.py"
        self.script.write_text(FAKE, encoding="utf-8")

    def argv(self, mode: str) -> list[str]:
        return [sys.executable, str(self.script), mode, str(self.folder)]

    def records(self, what: str) -> dict[int, object]:
        return {int(p.stem): json.loads(p.read_text(encoding="utf-8")) for p in self.folder.glob(f"*.{what}")}

    def wait_start(self, count: int = 1) -> dict[int, dict]:
        until(lambda: len(self.records("start")) >= count, f"{count} programs started")
        return self.records("start")

    def living(self) -> list[int]:
        return [pid for pid in self.records("start") if alive(pid)]


class Results:
    def __init__(self) -> None:
        self.items: list[SpeakResult] = []
        self.threads: list[threading.Thread] = []

    def __call__(self, result: SpeakResult) -> None:
        self.threads.append(threading.current_thread())
        self.items.append(result)

    def one(self, timeout: float = 8) -> SpeakResult:
        until(lambda: self.items, "a result", timeout)
        time.sleep(0.1)
        assert len(self.items) == 1
        return self.items[0]


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def until(check, what: str, timeout: float = 8) -> float:
    start = time.monotonic()
    while not check():
        assert time.monotonic() - start < timeout, f"waited {timeout} s for: {what}"
        time.sleep(0.01)
    return time.monotonic() - start


@pytest.fixture(autouse=True)
def hard_timeout():
    def expired(signum, frame):
        raise TimeoutError("the test hung")
    before = signal.signal(signal.SIGALRM, expired)
    signal.alarm(20)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, before)


@pytest.fixture(autouse=True)
def text_is_never_logged(caplog):
    caplog.set_level(logging.DEBUG)
    yield
    for record in caplog.get_records("call"):
        assert MARKER not in logging.Formatter().format(record)


@pytest.fixture
def fakes(tmp_path):
    made = Fakes(tmp_path)
    yield made
    for pid in made.living():                       # a failed test must not leave one behind
        os.kill(pid, signal.SIGKILL)


@pytest.fixture
def player(fakes):
    made = Player()
    yield made
    made.close()


def speak(player: Player, argv: list[str], **kw) -> SpeakResult:
    done = Results()
    assert player.say(TEXT, argv, **{"timeout_s": 10, "on_done": done, **kw}) is True
    return done.one()


# --- the contract -----------------------------------------------------------------

def test_the_text_arrives_on_stdin_and_not_in_the_argv(player, fakes, tmp_path):
    done = Results()
    player.say(TEXT, fakes.argv("ok"), cwd=tmp_path, timeout_s=10, on_done=done)
    assert player.speaking
    result = done.one()
    assert (result.spoken, result.message, result.notice) == (True, None, None)
    assert 0.1 <= result.seconds < 8
    assert not player.speaking
    assert done.threads[0] is not threading.current_thread()
    assert list(fakes.records("text").values()) == [TEXT]
    (pid, start), = fakes.records("start").items()
    assert MARKER not in " ".join(start["argv"])
    assert os.path.samefile(start["cwd"], tmp_path)
    assert start["pgid"] == pid != os.getpgid(0)


@pytest.mark.parametrize("mode, spoken, message, notice", [
    ("line", False, "no such voice", None),
    ("line3", False, "bad key", None),
    ("exit3", False, "failed with exit code 3", None),
    ("blank", False, "wrote to stdout without a message", None),
    ("notice", True, None, "quota is low"),
])
def test_each_outcome(player, fakes, mode, spoken, message, notice):
    result = speak(player, fakes.argv(mode))
    assert result.spoken is spoken
    assert result.notice == notice
    if message is None:
        assert result.message is None
    else:
        assert message in result.message and "\n" not in result.message and "\x1b" not in result.message


def test_megabytes_of_output_do_not_deadlock_and_are_not_kept(player, fakes):
    result = speak(player, fakes.argv("flood"))
    assert not result.spoken
    assert 0 < len(result.message) <= 4096
    assert 0 < len(result.notice) <= 4096
    assert list(fakes.records("text").values()) == [TEXT]


def test_the_environment(player, fakes, monkeypatch):
    for name in ("VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME"):
        monkeypatch.setenv(name, str(fakes.folder))
    monkeypatch.setenv("FAKE_TEST_TOKEN", "not-a-real-one")
    monkeypatch.setenv("FAKE_PLAIN", "kept")
    assert speak(player, fakes.argv("ok")).spoken
    (start,) = fakes.records("start").values()
    assert not {"VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME", "FAKE_TEST_TOKEN"} & set(start["env"])
    assert start["env"]["FAKE_PLAIN"] == "kept"
    assert start["env"]["PATH"] and start["env"]["HOME"]


# --- failures of the machinery ------------------------------------------------------

def test_what_cannot_be_started_is_a_failed_result(player, fakes, tmp_path):
    plain = tmp_path / "plain_file"
    plain.write_text("not a program")
    for argv, kw, expected in [
        ([str(tmp_path / "absent_program"), "--flag-value"], {}, "absent_program was not found"),
        ([str(plain), "--flag-value"], {}, "plain_file is not executable"),
        (fakes.argv("ok"), {"cwd": tmp_path / "absent_folder"}, "working directory"),
        (["bad\0name", "--flag-value"], {}, "could not be started"),
        ([], {}, "no speak program"),
    ]:
        result = speak(player, argv, **kw)
        assert not result.spoken
        assert expected in result.message
        assert "--flag-value" not in result.message and str(tmp_path) not in result.message
    assert speak(player, fakes.argv("ok")).spoken       # and the player still works


def test_timeout_is_a_failure_and_leaves_no_process(player, fakes):
    result = speak(player, fakes.argv("sleep"), timeout_s=0.7)
    assert not result.spoken
    assert "did not finish within 0.7 s" in result.message
    assert fakes.records("term") and not fakes.living()


# --- cancel -------------------------------------------------------------------------

def test_cancel_sends_sigterm_and_the_program_goes(player, fakes):
    done = Results()
    player.cancel()                                 # nothing runs: a no-op
    player.say(TEXT, fakes.argv("slow"), timeout_s=30, on_done=done)
    until(lambda: fakes.records("text"), "the text was read")
    player.cancel()
    assert not player.speaking
    assert until(lambda: not fakes.living(), "the program is gone") < GRACE_S
    assert len(fakes.records("term")) == 1
    time.sleep(0.2)
    assert done.items == []


def test_a_program_that_ignores_sigterm_is_killed_after_the_grace(player, fakes):
    player.say(TEXT, fakes.argv("stubborn"), timeout_s=30)
    fakes.wait_start()
    start = time.monotonic()
    player.cancel()
    assert time.monotonic() - start < 0.5
    took = until(lambda: not fakes.living(), "the program is killed")
    assert GRACE_S - 0.1 <= took < GRACE_S + 1
    assert len(fakes.records("term")) == 1          # SIGTERM came first


def test_the_child_of_the_program_goes_too(player, fakes):
    player.say(TEXT, fakes.argv("parent"), timeout_s=30)
    pids = set(fakes.wait_start(2))
    assert set(fakes.records("child").values()) < pids
    player.close()                                  # waits, so nothing may be left right after it
    assert until(lambda: not fakes.living(), "both are gone", 1) < 1
    assert set(fakes.records("term")) == pids


def test_a_child_left_behind_by_a_normal_exit_is_stopped(player, fakes):
    done = Results()
    player.say(TEXT, fakes.argv("leaves-child"), timeout_s=30, on_done=done)
    done.one()
    assert len(fakes.records("child")) == 1
    assert not alive(next(iter(fakes.records("child").values())))


def test_a_program_that_never_reads_stdin_hangs_nothing(player, fakes):
    start = time.monotonic()
    player.say(TEXT + "x" * 2_000_000, fakes.argv("sleep"), timeout_s=30)     # far over a pipe buffer
    assert time.monotonic() - start < 0.5
    fakes.wait_start()
    time.sleep(0.2)
    start = time.monotonic()
    player.cancel()
    assert time.monotonic() - start < 0.5
    until(lambda: not fakes.living(), "the program is gone", GRACE_S)
    player.say(TEXT + "x" * 2_000_000, fakes.argv("sleep"), timeout_s=30)
    fakes.wait_start(2)
    start = time.monotonic()
    player.close()
    assert time.monotonic() - start < GRACE_S
    assert not fakes.living()


def test_the_timeout_holds_while_the_text_is_not_read(player, fakes):
    done = Results()                                # a blocking write would never get to the timeout
    player.say(TEXT + "x" * 2_000_000, fakes.argv("sleep"), timeout_s=0.7, on_done=done)
    assert "did not finish" in done.one().message
    assert not fakes.living()


def test_cancel_while_the_program_is_being_started(player, fakes, monkeypatch):
    spawning, go, done = threading.Event(), threading.Event(), Results()
    real = subprocess.Popen

    def slow_spawn(*args, **kw):
        spawning.set()
        go.wait(5)
        return real(*args, **kw)
    monkeypatch.setattr(player_mod.subprocess, "Popen", slow_spawn)
    player.say(TEXT, fakes.argv("slow"), timeout_s=30, on_done=done)
    assert spawning.wait(5)
    player.cancel()
    go.set()
    player.close()
    assert not fakes.living() and done.items == []


# --- replacement --------------------------------------------------------------------

def test_ten_in_a_row_leave_one_program(player, fakes):
    done = [Results() for _ in range(10)]
    for i in range(10):
        player.say(f"{MARKER} {i}", fakes.argv("slow"), timeout_s=30, on_done=done[i])
    until(lambda: f"{MARKER} 9" in fakes.records("text").values(), "the last one runs")
    assert len(fakes.living()) == 1
    player.cancel()
    until(lambda: not fakes.living(), "none is left", GRACE_S)
    time.sleep(0.2)
    assert [d.items for d in done] == [[]] * 10


def test_a_running_program_is_replaced_without_overlap(player, fakes):
    replaced, last = Results(), Results()
    for i in range(1, 4):
        player.say(TEXT, fakes.argv("slow"), timeout_s=30, on_done=replaced)
        fakes.wait_start(i)
        assert len(fakes.living()) == 1             # the one before was gone before this one started
    player.say(TEXT, fakes.argv("ok"), timeout_s=30, on_done=last)
    assert last.one().spoken
    assert replaced.items == [] and not fakes.living()


def test_on_done_may_start_the_next_one(player, fakes):
    done = Results()
    player.say(TEXT, fakes.argv("ok"), timeout_s=10,
               on_done=lambda _: player.say(TEXT, fakes.argv("notice"), timeout_s=10, on_done=done))
    assert done.one().notice == "quota is low"


# --- close --------------------------------------------------------------------------

def test_close_twice_and_say_after_close(player, fakes):
    done = Results()
    player.say(TEXT, fakes.argv("slow"), timeout_s=30, on_done=done)
    fakes.wait_start()
    player.close()
    assert not fakes.living()
    player.close()
    assert player.closed and not player.speaking
    assert player.say(TEXT, fakes.argv("ok"), timeout_s=10, on_done=done) is False
    player.cancel()
    time.sleep(0.3)
    assert done.items == [] and len(fakes.records("start")) == 1


def test_close_from_on_done_does_not_wait_for_itself(player, fakes):
    took = []

    def close(_):
        start = time.monotonic()
        player.close()
        took.append(time.monotonic() - start)
    player.say(TEXT, fakes.argv("ok"), timeout_s=10, on_done=close)
    until(lambda: took, "close returned")
    assert took[0] < 0.3


def test_an_exception_in_on_done_is_contained(player, fakes, caplog):
    called = threading.Event()

    def broken(_):
        called.set()
        raise RuntimeError(f"about {TEXT}")
    player.say(TEXT, fakes.argv("ok"), timeout_s=10, on_done=broken)
    assert called.wait(8)
    assert speak(player, fakes.argv("ok")).spoken
    assert "RuntimeError" in caplog.text


def test_a_forgotten_player_leaves_nothing_at_exit(fakes):
    owner = fakes.folder.parent / "fake_speak_owner.py"
    owner.write_text(
        "import sys, time, pathlib\n"
        "from luxe.voice.player import Player\n"
        "def start():\n"
        "    Player().say('hello', sys.argv[2:], timeout_s=50)\n"
        "start()\n"
        "while len(list(pathlib.Path(sys.argv[1]).glob('*.start'))) < 2: time.sleep(0.01)\n")
    env = {**os.environ, "PYTHONPATH": str(Path(player_mod.__file__).parents[2])}
    out = subprocess.run([sys.executable, str(owner), str(fakes.folder), *fakes.argv("parent")],
                         env=env, capture_output=True, text=True, timeout=15)
    assert (out.returncode, out.stderr) == (0, "")
    assert len(fakes.records("start")) == 2
    until(lambda: not fakes.living(), "both are gone", 1)
    assert len(fakes.records("term")) == 2


def test_the_package_never_imports_chat():
    code = "import sys, luxe.voice.player; print([m for m in sys.modules if m.startswith('luxe.chat')])"
    env = {**os.environ, "PYTHONPATH": str(Path(player_mod.__file__).parents[2])}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=15)
    assert out.stdout.strip() == "[]", out.stderr
