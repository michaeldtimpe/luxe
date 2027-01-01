"""`web_capture`: read a page through the operator's own capture command.

The command is named in the private site file (`capture:`) and nowhere else.
Contract: exit 0 and a path on the first line of stdout, either a directory
holding `text_file` or the text file itself. It does its own network I/O,
outside the egress guard; only the first URL is checked (web.sdd).
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from luxe.config import CaptureConfig
from luxe.web.fetch import WebError, resolve_public
from luxe.web.proc import run_argv


def program(capture: CaptureConfig | None) -> str | None:
    """The configured program's full path; None = not set or not installed."""
    if capture is None:
        return None
    return shutil.which(os.path.expanduser(capture.command[0]))


def _text_file(printed: str, text_file: str) -> tuple[Path, Path]:
    """(what the program printed, the text file to read), both checked."""
    kept = Path.home() / printed
    if not kept.exists():
        raise WebError(f"the capture command printed a path that does not "
                       f"exist: {printed[:300]}")
    if not kept.is_dir():
        if kept.is_symlink() or not kept.is_file():
            raise WebError("the capture command printed a path that is a "
                           "symlink or not a regular file")
        return kept, kept
    try:
        text = (kept / text_file).resolve(strict=True)
    except OSError:
        raise WebError(f"the capture has no {text_file} (in {kept})") from None
    if not text.is_relative_to(kept.resolve()):
        raise WebError(f"{text_file} points outside the capture directory {kept}")
    if not text.is_file():
        raise WebError(f"{text_file} in {kept} is not a regular file")
    return kept, text


def capture_page(url: str, capture: CaptureConfig, *, max_chars: int,
                 cancel=None) -> str:
    target = resolve_public(url)
    exe = program(capture)
    if exe is None:
        raise WebError("the capture command is not installed on this machine")
    argv = [exe, *(target.url if arg == "{url}" else arg
                   for arg in capture.command[1:])]
    done = run_argv(argv, name="the capture command", cwd=str(Path.home()),
                    timeout_s=capture.timeout_s, cancel=cancel)
    if done.returncode != 0:
        raise WebError(f"the capture command failed (exit code "
                       f"{done.returncode}):\n{done.stderr_tail}")
    printed = done.stdout.split("\n", 1)[0].strip()
    if not printed:
        raise WebError("the capture command printed no path on its first line")
    kept, text_path = _text_file(printed, capture.text_file)
    with open(text_path, "rb") as f:
        # A character is at most 4 bytes, so this always shows a cut.
        text = f.read(4 * max_chars + 4).decode("utf-8", errors="replace")
    if not text.strip():
        raise WebError(f"the capture is empty ({text_path})")
    note = ""
    if len(text) > max_chars:
        text, note = text[:max_chars], f"\n\n[truncated to {max_chars} chars]"
    return f"{text.rstrip()}{note}\n\n[capture kept at {kept}]"
