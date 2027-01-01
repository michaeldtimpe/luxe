"""PDF pages as text (`pypdf`, else `pdftotext`) or as one image (`pdftoppm`)."""

from __future__ import annotations

import contextlib
import logging
import shutil
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

from luxe.media.images import MediaError
from luxe.web.proc import Finished, run_argv

TEXT_TIMEOUT_S = 60.0
RENDER_TIMEOUT_S = 60.0
LOOK_PX = 1568          # the long side of a rendered page, for a look …
OCR_PX = 3508           # … and for OCR (A4 at 300 dpi)
_NOTE_BYTES = 400       # kept free for the closing note

_PASSWORD = ("the PDF is password-protected and does not open without its "
             "password. Tell the user; they can save an unlocked copy")
_BLANK = "(no text on this page)"


@contextlib.contextmanager
def scratch() -> Iterator[Path]:
    """A fresh temporary directory, gone afterwards whatever happened."""
    folder = tempfile.mkdtemp(prefix="luxe-media-")
    try:
        yield Path(folder)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def check_pdf(file: Path) -> None:
    with open(file, "rb") as f:
        if b"%PDF-" not in f.read(1024):
            raise MediaError("not a PDF file")


def _check(name: str, done: Finished) -> None:
    """MediaError with the reason a poppler program gave."""
    if "incorrect password" in done.stderr_tail.lower():
        raise MediaError(_PASSWORD)
    if done.returncode:
        raise MediaError(f"{name} failed (exit {done.returncode}): "
                         f"{done.stderr_tail or 'no message'}")


def render_page(file: Path, page: int, *, program: str, side: int,
                folder: Path, cancel=None) -> Path:
    """One page as a PNG inside `folder`. The size is given in pixels, so a page
    with absurd dimensions cannot fill the disk."""
    check_pdf(file)
    done = run_argv(
        [program, "-png", "-f", str(page), "-l", str(page), "-singlefile",
         "-scale-to", str(side), str(file), str(folder / "page")],
        name="pdftoppm", cwd=str(folder), timeout_s=RENDER_TIMEOUT_S,
        cancel=cancel)
    _check("pdftoppm", done)
    image = folder / "page.png"
    if not image.is_file():
        raise MediaError(f"pdftoppm made no image of page {page}: "
                         f"{done.stderr_tail or 'is the page number right?'}")
    return image


def _bounds(first: int, last: int, total: int) -> tuple[int, int]:
    if first > total:
        raise MediaError(f"the PDF has {total} page(s); there is no page {first}")
    return first, total if last <= 0 else min(last, total)


def _pypdf_pages(file: Path, first: int, last: int, cancel
                 ) -> Iterator[tuple[int, int | None, str | None]]:
    """Past the time limit, the next page's text is None."""
    import pypdf

    # Its warnings would be printed over the chat screen.
    logging.getLogger("pypdf").setLevel(logging.CRITICAL)
    deadline = time.monotonic() + TEXT_TIMEOUT_S
    with open(file, "rb") as f:
        reader = pypdf.PdfReader(f)
        if reader.is_encrypted and not reader.decrypt(""):
            raise MediaError(_PASSWORD)
        total = len(reader.pages)
        first, last = _bounds(first, last, total)
        for n in range(first, last + 1):
            if getattr(cancel, "requested", False):
                raise MediaError("read_pdf cancelled by user")
            if n > first and time.monotonic() > deadline:
                yield n, total, None
                return
            try:
                text = reader.pages[n - 1].extract_text() or ""
            except Exception as e:
                text = f"(this page could not be read: {type(e).__name__})"
            yield n, total, text


def _pdftotext_pages(file: Path, first: int, last: int, cancel, program: str,
                     limit: int) -> Iterator[tuple[int, int | None, str | None]]:
    """A text of None: that page is there, but past `limit` bytes."""
    with scratch() as folder:
        out = folder / "text.txt"
        argv = [program, "-layout", "-enc", "UTF-8", "-f", str(first)]
        if last > 0:
            argv += ["-l", str(last)]
        done = run_argv([*argv, str(file), str(out)], name="pdftotext",
                        cwd=str(folder), timeout_s=TEXT_TIMEOUT_S, cancel=cancel)
        _check("pdftotext", done)
        try:
            with open(out, "rb") as f:
                raw = f.read(limit + 1)
        except FileNotFoundError:
            raise MediaError("pdftotext wrote no text") from None
    pages = raw.decode("utf-8", errors="replace").split("\f")
    if len(raw) > limit:
        if len(pages) > 1:
            pages[-1] = None
        else:
            pages[0] += "\n[cut at the size limit]"
    elif len(pages) > 1:
        pages.pop()                     # every page ends with a form feed
    for n, text in enumerate(pages, start=first):
        yield n, None, text


def clip(text: str, limit: int) -> str:
    """At most `limit` bytes of `text`."""
    return text.encode("utf-8", "replace")[:max(0, limit)].decode("utf-8", "ignore")


def read(file: Path, first: int, last: int, *, limit: int, use_pypdf: bool,
         pdftotext: str | None, instead: list[str], cancel=None) -> str:
    """The text of pages `first`..`last` (0 = to the end) in at most `limit`
    bytes. `instead` names the tools to try on a PDF without text."""
    check_pdf(file)
    if last > 0 and last < first:
        raise MediaError("`last_page` is before `first_page`")
    if not use_pypdf:
        return _join(_pdftotext_pages(file, first, last, cancel, pdftotext, limit),
                     limit, instead)
    try:
        return _join(_pypdf_pages(file, first, last, cancel), limit, instead)
    except MediaError:
        raise
    except Exception as e:      # a damaged file, or a cipher pypdf has no code for
        if not pdftotext:
            raise MediaError(f"the PDF could not be read ({type(e).__name__}: "
                             f"{str(e)[:200]})") from e
        return _join(_pdftotext_pages(file, first, last, cancel, pdftotext, limit),
                     limit, instead)


def _join(pages, limit: int, instead: list[str]) -> str:
    room = limit - _NOTE_BYTES
    parts: list[str] = []
    note = ""
    blank: list[int] = []
    for n, total, text in pages:
        past_limit = text is None
        text = (text or "").strip("\n\r ")
        of = f" of {total}" if total else ""
        if not text and not past_limit:
            blank.append(n)
        block = f"--- page {n}{of} ---\n{text or _BLANK}\n"
        size = len(block.encode("utf-8", "replace"))
        if size <= room and not past_limit:
            parts.append(block)
            room -= size
            continue
        if parts:
            note = f"[stopped at the size or time limit; go on with first_page={n}]"
        else:
            parts.append(clip(block, room) + "\n")
            note = (f"[page {n} is over the size limit and was cut here; the next "
                    f"page is first_page={n + 1}]")
        break
    hint = f" Try {' or '.join(instead)} on a page." if instead else ""
    if not parts:
        return "No text found: the PDF has no pages in that range."
    if blank and len(blank) == len(parts):
        return (f"No text found in page(s) {blank[0]}-{blank[-1]}: they are "
                f"probably scanned images.{hint}" + (f"\n{note}" if note else ""))
    if blank:
        note = "\n".join(x for x in (
            note, f"[{len(blank)} page(s) have no text and may be images.{hint}]") if x)
    return "\n".join(parts) + (f"\n{note}" if note else "")
