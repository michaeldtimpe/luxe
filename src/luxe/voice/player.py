"""Run the operator's speak program in the background, one utterance at a time.

The contract with the program (docs/plans/2027-01-01-voice.md, section 2): the text arrives on
stdin; spoken = exit code 0 and nothing on stdout; stderr with exit code 0 is a notice. The text
never goes on the command line, to disk, or into a log record.

One worker thread runs at most one program, in its own session and process group, and does all its
pipe I/O without blocking, so a program that never reads or never stops writing cannot hang luxe.
`say` only fills a one-place slot: a newer `say` replaces what waits there and cancels what runs, and
the worker starts the next program only when the last group is gone, so two voices never overlap.

POSIX only. Without process groups (Windows) every utterance is a failed result that says so.

Known limits: a program that moves itself or a child into another process group is out of reach, and
luxe being killed by a signal runs no exit hook, so the program then speaks to its end.
"""

from __future__ import annotations

import atexit
import logging
import os
import re
import selectors
import signal
import subprocess
import threading
import time
import weakref
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from luxe.secrets import scrubbed_env

log = logging.getLogger(__name__)

GRACE_S = 2.0           # between SIGTERM and SIGKILL: the program cleans up on SIGTERM
_KILL_WAIT_S = 1.0      # how long to wait for a group to disappear after SIGKILL
_TICK_S = 0.05
_KEEP_BYTES = 4096      # of stdout and of stderr; the rest is read and dropped
_MESSAGE_CHARS = 300
_DROP_ENV = ("VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


@dataclass(frozen=True)
class SpeakResult:
    """How one utterance ended. `message` is set exactly when `spoken` is False."""

    spoken: bool
    message: str | None
    notice: str | None
    seconds: float


OnDone = Callable[[SpeakResult], object]


class _Job:
    """One utterance. `cancelled` and `term_at` are guarded by the player's lock."""

    def __init__(self, text: str, argv: Sequence[str], cwd: str | os.PathLike[str] | None,
                 timeout_s: float, on_done: OnDone | None) -> None:
        self.data = text.encode("utf-8", "replace")
        self.argv = list(argv)
        self.cwd = cwd
        self.timeout_s = timeout_s
        self.on_done = on_done
        self.cancelled = False
        self.term_at: float | None = None


class Player:
    """Speaks one utterance at a time. Every method is safe from any thread."""

    def __init__(self) -> None:
        self._cond = threading.Condition()          # an RLock: a signal handler may call cancel()
        self._pending: _Job | None = None
        self._current: _Job | None = None           # until its group is gone
        self._proc: subprocess.Popen[bytes] | None = None   # set = its group may be signalled
        self._worker: threading.Thread | None = None
        self._delivering = False
        self._closed = False
        _players.add(self)

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def speaking(self) -> bool:
        """An utterance is running or about to start. False at once after `cancel()`."""
        with self._cond:
            return self._pending is not None or (self._current is not None and not self._current.cancelled)

    def say(self, text: str, argv: Sequence[str], *, cwd: str | os.PathLike[str] | None = None,
            timeout_s: float, on_done: OnDone | None = None) -> bool:
        """Speak `text` with the program `argv`, replacing whatever is being spoken. Returns at once.

        False means nothing will be spoken and `on_done` will not be called: the player is closed
        (see `closed`), or no thread could be started. Every other failure reaches `on_done`."""
        job = _Job(text, argv, cwd, timeout_s, on_done)
        with self._cond:
            if self._closed:
                return False
            self._cancel_locked()
            self._pending = job
            if self._worker is None:
                worker = threading.Thread(target=self._work, name="luxe-voice", daemon=True)
                try:
                    worker.start()
                except RuntimeError:
                    self._pending = None
                    log.warning("voice: no thread could be started")
                    return False
                self._worker = worker
            return True

    def cancel(self) -> None:
        """Stop speaking. SIGTERM is sent before this returns; it does not wait for the program to
        end. The worker sends SIGKILL to whatever is left of the group after `GRACE_S`."""
        with self._cond:
            self._cancel_locked()

    def close(self) -> None:
        """Cancel, and wait (bounded by the grace plus a margin) until the group is gone."""
        with self._cond:
            self._closed = True
            self._cancel_locked()
            if threading.current_thread() is self._worker:
                return                              # called from on_done: no program is running
            if not self._cond.wait_for(lambda: self._current is None, GRACE_S + _KILL_WAIT_S + 0.5):
                self._signal_locked(signal.SIGKILL)
            # A callback that already began may finish. Short, because it may be waiting for the
            # very thread that is in here.
            self._cond.wait_for(lambda: not self._delivering, 0.5)

    # --- with the lock held ---------------------------------------------------

    def _cancel_locked(self) -> None:
        self._pending = None
        if self._current is not None:
            self._current.cancelled = True
            self._terminate_locked(self._current)

    def _terminate_locked(self, job: _Job) -> None:
        if self._proc is not None and job.term_at is None:
            job.term_at = time.monotonic()
            self._signal_locked(signal.SIGTERM)

    def _signal_locked(self, sig: int) -> None:
        if self._proc is not None:
            try:
                os.killpg(self._proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                pass                                # gone, or (macOS) nothing left but zombies

    def _group_alive_locked(self, proc: subprocess.Popen[bytes]) -> bool:
        if proc.poll() is None:
            return True
        # The group outlives its leader while a child is in it, and its number is not reused.
        try:
            os.killpg(proc.pid, 0)
        except (ProcessLookupError, PermissionError):
            return False
        return True

    # --- the worker thread ----------------------------------------------------

    def _work(self) -> None:
        while True:
            with self._cond:
                job, self._pending = self._pending, None
                if job is None:
                    self._worker = None
                    return
                self._current = job
            started = time.monotonic()
            try:
                result = self._run(job)
            except Exception as e:                  # the type only: a message could quote the text
                log.warning("voice: the player failed (%s)", type(e).__name__)
                result = _failed(f"voice failed ({type(e).__name__})", started)
            with self._cond:
                self._current = None
                deliver = self._delivering = not job.cancelled and job.on_done is not None
                self._cond.notify_all()
            if deliver:
                try:
                    job.on_done(result)
                except BaseException as e:          # also SystemExit: the worker must survive
                    log.warning("voice: the on_done callback raised %s", type(e).__name__)
                with self._cond:
                    self._delivering = False
                    self._cond.notify_all()
            del job, result                         # do not hold the text while idle

    def _run(self, job: _Job) -> SpeakResult:
        started = time.monotonic()
        if not hasattr(os, "killpg"):
            return _failed("voice needs process groups, which this platform does not have", started)
        if not job.argv:
            return _failed("no speak program is given", started)
        name = _clean(os.path.basename(job.argv[0])) or "the speak program"
        if job.cwd is not None and not os.path.isdir(job.cwd):
            return _failed("the working directory for voice does not exist", started)
        env = scrubbed_env()
        for var in _DROP_ENV:
            env.pop(var, None)
        try:
            proc = subprocess.Popen(
                job.argv, cwd=job.cwd, env=env, bufsize=0, start_new_session=True,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except FileNotFoundError:
            return _failed(f"{name} was not found (or the interpreter it names)", started)
        except PermissionError:
            return _failed(f"{name} is not executable", started)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as e:
            why = e.strerror if isinstance(e, OSError) and e.strerror else type(e).__name__
            return _failed(f"{name} could not be started ({why})", started)

        pipes = None
        try:
            with self._cond:
                self._proc = proc
                if job.cancelled:                   # cancelled while it was being started
                    self._terminate_locked(job)
            pipes = _Pipes(proc, job.data)
            job.data = b""
            timed_out, ended = self._watch(job, proc, pipes, started + job.timeout_s)
            pipes.drain()
        finally:
            with self._cond:
                self._signal_locked(signal.SIGKILL)     # only after an exception above
                self._proc = None
            if pipes is not None:
                pipes.close()

        seconds = ended - started
        code = proc.returncode
        if timed_out or code is None:               # None: it survived even SIGKILL
            return SpeakResult(False, f"{name} did not finish within {job.timeout_s:g} s", None, seconds)
        notice = (_clean(pipes.err.decode("utf-8", "replace")) or None) if code == 0 else None
        if code == 0 and not pipes.out:
            return SpeakResult(True, None, notice, seconds)
        lines = _clean(pipes.out.decode("utf-8", "replace")).splitlines()
        if lines:
            message = lines[0][:_MESSAGE_CHARS]
        elif code == 0:
            message = f"{name} wrote to stdout without a message (exit code 0)"
        elif code < 0:
            message = f"{name} was stopped by signal {-code}"
        else:
            message = f"{name} failed with exit code {code}"
        return SpeakResult(False, message, notice, seconds)

    def _watch(self, job: _Job, proc: subprocess.Popen[bytes], pipes: _Pipes,
               deadline: float) -> tuple[bool, float]:
        """Serve the pipes until the whole group is gone. Returns (timed out, when it ended).

        The program's own exit ends the utterance, so a child it leaves behind is stopped too."""
        timed_out = killed = False
        ended: float | None = None
        while True:
            pipes.pump(_TICK_S)
            with self._cond:
                alive = self._group_alive_locked(proc)
                now = time.monotonic()
                if proc.returncode is not None and ended is None:
                    ended = now
                if not alive:
                    self._proc = None               # from here on nothing signals this number
                    return timed_out, ended or now
                if job.term_at is None:
                    if ended is None and now >= deadline:
                        timed_out = True
                    if ended is not None or timed_out:
                        self._terminate_locked(job)
                elif not killed and now >= job.term_at + GRACE_S:
                    killed = True
                    self._signal_locked(signal.SIGKILL)
                elif killed and now >= job.term_at + GRACE_S + _KILL_WAIT_S:
                    log.warning("voice: a process survived SIGKILL")
                    self._proc = None
                    return timed_out, ended or now


class _Pipes:
    """The three pipes of one program, served without ever blocking."""

    def __init__(self, proc: subprocess.Popen[bytes], data: bytes) -> None:
        self.out = bytearray()
        self.err = bytearray()
        self._data = memoryview(data)
        self._files = (proc.stdin, proc.stdout, proc.stderr)
        self._sel = selectors.DefaultSelector()
        for f in self._files:
            os.set_blocking(f.fileno(), False)
        self._sel.register(proc.stdout, selectors.EVENT_READ, self.out)
        self._sel.register(proc.stderr, selectors.EVENT_READ, self.err)
        self._sel.register(proc.stdin, selectors.EVENT_WRITE)

    def pump(self, timeout: float) -> bool:
        """One round of reads and writes, waiting at most `timeout`. False when nothing was ready."""
        ready = self._sel.select(timeout)
        for key, _ in ready:
            if key.data is None:
                self._feed(key)
                continue
            try:
                chunk = os.read(key.fd, 65536)
            except BlockingIOError:
                continue
            key.data.extend(chunk[:max(0, _KEEP_BYTES - len(key.data))])
            if not chunk:
                self._finish(key)
        return bool(ready)

    def _feed(self, key: selectors.SelectorKey) -> None:
        try:
            if self._data:
                self._data = self._data[os.write(key.fd, self._data):]
        except BlockingIOError:
            return
        except OSError:                             # it stopped reading: its exit code decides
            self._data = memoryview(b"")
        if not self._data:
            self._finish(key)

    def _finish(self, key: selectors.SelectorKey) -> None:
        self._sel.unregister(key.fileobj)
        key.fileobj.close()

    def drain(self) -> None:
        """Read what a finished program left in the pipes. Timed: an escaped child may hold them."""
        end = time.monotonic() + 0.25
        while self._sel.get_map() and time.monotonic() < end and self.pump(0):
            pass

    def close(self) -> None:
        self._data = memoryview(b"")
        self._sel.close()
        for f in self._files:
            f.close()


def _failed(message: str, started: float) -> SpeakResult:
    return SpeakResult(False, message, None, time.monotonic() - started)


def _clean(text: str) -> str:
    """Printable text only: this ends up on the operator's terminal."""
    text = _ANSI.sub("", text).replace("\t", " ")
    return "".join(c for c in text if c == "\n" or c.isprintable()).strip()


_players: weakref.WeakSet[Player] = weakref.WeakSet()
_owner_pid = os.getpid()


@atexit.register
def _close_all() -> None:
    """An orphaned speaker keeps talking after luxe exits."""
    if os.getpid() != _owner_pid:
        return                                      # a forked copy does not own the programs
    players = list(_players)
    for player in players:
        player.cancel()
    for player in players:
        player.close()
