"""Run one external program for a web tool (`web_download`, `web_capture`).

An argv list, never a shell; `scrubbed_env()`, so the child sees no key; its
own process group, so a cancelled turn or the time limit takes its children
(ffmpeg, a browser) with it. Output goes to temp files and is read back
bounded: a chatty program can neither fill a pipe nor a chat turn.
"""

from __future__ import annotations

import subprocess
import tempfile
import time
from dataclasses import dataclass

from luxe.secrets import scrubbed_env
from luxe.tools.shell import _CANCEL_POLL_S, _kill_group, _reap
from luxe.web.fetch import WebError

_STDOUT_BYTES = 65_536
_STDERR_BYTES = 8_192
_TAIL_LINES = 10
_TAIL_CHARS = 1_500


@dataclass
class Finished:
    returncode: int
    stdout: str          # the first _STDOUT_BYTES
    stderr_tail: str     # the last lines, for an error message


def run_argv(argv: list[str], *, name: str, cwd: str, timeout_s: float,
             cancel=None) -> Finished:
    """Run `argv` to its end. WebError when it cannot start, runs past
    `timeout_s`, or `cancel.requested` turns true; `name` is how messages
    call the program."""
    deadline = time.monotonic() + timeout_s
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out,
                                    stderr=err, cwd=cwd, env=scrubbed_env(),
                                    start_new_session=True)
        except OSError as e:
            raise WebError(f"could not start {name}: "
                           f"{e.strerror or type(e).__name__}") from e
        try:
            while True:
                try:
                    proc.wait(timeout=_CANCEL_POLL_S)
                    break
                except subprocess.TimeoutExpired:
                    if getattr(cancel, "requested", False):
                        raise WebError(f"{name} cancelled by user") from None
                    if time.monotonic() >= deadline:
                        raise WebError(f"{name} timed out after "
                                       f"{timeout_s:g}s") from None
        except BaseException:
            _kill_group(proc)
            _reap(proc)
            raise
        out.seek(0)
        head = out.read(_STDOUT_BYTES).decode("utf-8", errors="replace")
        err.seek(max(0, err.seek(0, 2) - _STDERR_BYTES))
        lines = err.read().decode("utf-8", errors="replace").strip().splitlines()
    return Finished(proc.returncode, head,
                    "\n".join(lines[-_TAIL_LINES:])[-_TAIL_CHARS:])
