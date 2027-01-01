"""`web_download`: save one video (yt-dlp) or one file into a fixed folder.

The folder is the operator's (`download_dir`). The model gives a URL and two
choices; it never names a file or an option. A file comes through the pinned
transport of `fetch.py`. A video is yt-dlp's own network traffic: only the URL
it starts from is checked (web.sdd, known residual).
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import time
import unicodedata
from collections.abc import Callable
from email.message import Message
from pathlib import Path
from urllib.parse import unquote, urlsplit

from luxe.web.fetch import WebError, guarded_stream, resolve_public
from luxe.web.proc import run_argv

KINDS = ("video", "file")

#: quality -> yt-dlp options (none = its default, best video + audio). Both
#: are preferences that still download when a site lists no height or no
#: separate sound: 1080p sorts by resolution with 1080 as the ceiling it
#: prefers; audio takes the best sound-only stream, else the best file.
QUALITIES: dict[str, tuple[str, ...]] = {
    "best": (),
    "1080p": ("--format-sort", "res:1080"),
    "audio": ("--format", "ba/b"),
}

_MB = 1_000_000
VIDEO_MIN_FREE = 2_000 * _MB
MAX_NAME_CHARS = 120
#: Room for `.part` under the usual 255-byte limit of a file name.
_MAX_NAME_BYTES = 240
_CHUNK = 1 << 16


def download_folder(configured: str) -> Path:
    """The downloads folder, created on first use."""
    folder = Path(configured).expanduser() if configured else Path()
    if not folder.is_absolute():
        raise WebError(f"download_dir must be an absolute path or start with "
                       f"~ (it is {configured!r}); the user has to fix it")
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise WebError(f"cannot create the downloads folder {folder}: "
                       f"{e.strerror or type(e).__name__}") from e
    return folder


def _need_free(folder: Path, need: int, why: str) -> None:
    free = shutil.disk_usage(folder).free
    if free < need:
        raise WebError(f"not enough free space in {folder}: {free / _MB:,.0f} MB "
                       f"free, {need / _MB:,.0f} MB needed ({why})")


# --- video -------------------------------------------------------------------

def video_argv(program: str, folder: Path, url: str, quality: str) -> list[str]:
    """Everything is fixed except `url`, which follows `--`."""
    return [
        program,
        "--ignore-config", "--no-plugin-dirs", "--no-remote-components",
        "--no-cookies", "--no-cookies-from-browser", "--no-exec",
        # --no-playlist covers a video that is part of a list; a URL that IS
        # a list would still be fetched whole without the item limit.
        "--no-playlist", "--playlist-items", "1",
        # A live stream has no end: it would record until the time limit.
        "--match-filters", "!is_live",
        "--restrict-filenames", "--no-overwrites", "--no-progress",
        "--paths", f"home:{folder}",
        "--output", "%(title).100B-%(id).60B.%(ext)s",
        "--print", "after_move:filepath",
        *QUALITIES[quality],
        "--", url,
    ]


def download_video(url: str, quality: str, *, folder: str, timeout_s: float,
                   cancel=None, on_start: Callable[[], None] = lambda: None) -> str:
    target = resolve_public(url)
    program = shutil.which("yt-dlp")
    if program is None:
        raise WebError("yt-dlp is not installed on this machine. Tell the user "
                       "to run `brew install yt-dlp`; do not install it yourself")
    dest = download_folder(folder)
    _need_free(dest, VIDEO_MIN_FREE, "minimum for a video")
    on_start()
    # An empty working directory: nothing in the repo can be picked up.
    with tempfile.TemporaryDirectory(prefix="luxe-dl-") as cwd:
        done = run_argv(video_argv(program, dest, target.url, quality),
                        name="yt-dlp", cwd=cwd, timeout_s=timeout_s, cancel=cancel)
    if done.returncode != 0:
        hint = ("\nThis yt-dlp is too old for luxe; the user should upgrade it."
                if "no such option" in done.stderr_tail else "")
        raise WebError(f"yt-dlp failed (exit code {done.returncode}); unfinished "
                       f"parts may remain in {dest}:\n{done.stderr_tail}{hint}")
    printed = [line for line in done.stdout.splitlines() if line.strip()]
    saved = Path(printed[-1]) if printed else None
    if (saved is None or not saved.is_file()
            or not saved.resolve().is_relative_to(dest.resolve())):
        raise WebError(f"yt-dlp finished but reported no file in {dest}"
                       + (f":\n{done.stderr_tail}" if done.stderr_tail else ""))
    return f"saved to {saved}\nsize: {saved.stat().st_size:,} bytes"


# --- file --------------------------------------------------------------------

def _fit(stem: str, tail: str) -> str:
    """`stem` + `tail`, the stem cut to keep the whole within both limits."""
    stem = stem[:MAX_NAME_CHARS - len(tail)]
    while len((stem + tail).encode("utf-8")) > _MAX_NAME_BYTES:
        stem = stem[:-1]
    return stem + tail


def _split_ext(name: str) -> tuple[str, str]:
    stem, ext = os.path.splitext(name)
    return (stem, ext) if len(ext) <= 16 else (name, "")


def _numbered(name: str, n: int) -> str:
    """`name` for n=1, else "stem (n).ext", within the same limits."""
    stem, ext = _split_ext(name)
    return _fit(stem, ext if n == 1 else f" ({n}){ext}")


def _clean(name: str) -> str:
    """A bare file name, or "" when nothing usable is left. Unicode category C
    holds control characters, bidi overrides and lone surrogates."""
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name
                   if unicodedata.category(c)[0] != "C"
                   and unicodedata.category(c) not in ("Zl", "Zp"))
    name = unicodedata.normalize("NFC", name.replace(":", "_"))
    name = name.lstrip(". ").rstrip()
    return _numbered(name, 1) if name else ""


def file_name(disposition: str, url: str) -> str:
    """The name to save under: Content-Disposition, else the URL's last path
    segment, else "download"."""
    header = Message()
    header["Content-Disposition"] = disposition
    last = urlsplit(url).path.rsplit("/", 1)[-1]
    return (_clean(header.get_filename() or "") or _clean(unquote(last))
            or "download")


def _create_new(folder: Path, name: str, suffix: str = "") -> tuple[int, Path]:
    """Create a file that did not exist (a symlink counts as existing) and
    return (fd, path), numbering the name until one is free."""
    for n in range(1, 10_000):
        p = folder / (_numbered(name, n) + suffix)
        try:
            return os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644), p
        except FileExistsError:
            continue
    raise WebError(f"no free file name for {name} in {folder}")


def _open_part(folder: Path, name: str) -> tuple[int, Path]:
    return _create_new(folder, name, ".part")


def _publish(part: Path, folder: Path, name: str) -> Path:
    """Move `part` to a free name. The name is claimed first, so the replace
    can only ever hit our own empty file."""
    fd, final = _create_new(folder, name)
    os.close(fd)
    try:
        os.replace(part, final)
    except BaseException:
        final.unlink(missing_ok=True)
        raise
    return final


def _declared_size(headers) -> int | None:
    raw = headers.get("content-length", "")
    return int(raw) if raw.isascii() and raw.isdigit() else None


def download_file(url: str, *, folder: str, max_mb: float, timeout_s: float,
                  cancel=None, on_start: Callable[[], None] = lambda: None) -> str:
    resolve_public(url)
    dest = download_folder(folder)
    cap = int(max_mb * _MB)
    too_big = f"over the {max_mb:g} MB limit (download_max_mb); nothing was saved"
    deadline = time.monotonic() + timeout_s
    on_start()
    with guarded_stream(url, deadline=deadline) as resp:
        if resp.status_code != 200:
            raise WebError(f"HTTP {resp.status_code} from {resp.url}; "
                           "nothing was saved")
        size = _declared_size(resp.headers)
        if size is not None and size > cap:
            raise WebError(f"the file is {size / _MB:,.1f} MB, {too_big}")
        _need_free(dest, size or 0, "the file's size")
        name = file_name(resp.headers.get("content-disposition", ""), str(resp.url))
        content_type = resp.headers.get("content-type", "") or "not given"
        encoding = resp.headers.get("content-encoding", "identity")
        digest, total = hashlib.sha256(), 0
        fd, part = _open_part(dest, name)
        try:
            with os.fdopen(fd, "wb") as f:
                for chunk in resp.iter_raw(_CHUNK):
                    if getattr(cancel, "requested", False):
                        raise WebError("download cancelled by user; "
                                       "nothing was saved")
                    if time.monotonic() > deadline:
                        raise WebError(f"download timed out after {timeout_s:g}s; "
                                       "nothing was saved")
                    total += len(chunk)
                    if total > cap:
                        raise WebError(f"the file is {too_big}")
                    f.write(chunk)
                    digest.update(chunk)
            final = _publish(part, dest, name)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
    note = ("" if encoding.lower() in ("", "identity") else
            f"\nnote: saved as sent, still {encoding}-compressed")
    return (f"saved to {final}\nsize: {total:,} bytes\n"
            f"content type: {content_type}\nsha256: {digest.hexdigest()}{note}")
