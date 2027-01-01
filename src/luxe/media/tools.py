"""The chat-only media tools, as (def, fn) pairs for the extra-tool seam.

`availability()` is the one place that decides who gets what; `media_tools()`
and `/tools` both read it. Every fn returns `(text, error)` and never raises,
except that a cancelled turn's `ChatCancelled` passes through, as it must.
"""

from __future__ import annotations

import base64
import importlib.util
import re
import shutil
from collections.abc import Callable
from pathlib import Path

from luxe.agents import prompts
from luxe.cancel import raise_if_cancelled
from luxe.media import images, pdf
from luxe.media.images import MediaError
from luxe.textfmt import strip_leaked_reasoning
from luxe.tools import fs
from luxe.tools.base import ToolDef
from luxe.web.fetch import WebError
from luxe.web.proc import _STDOUT_BYTES, run_argv

LOOK_MAX_TOKENS = 1500
OCR_TIMEOUT_S = 120.0
_MAX_QUESTION_CHARS = 2000
_LANG_RE = re.compile(r"[a-z_+]{2,40}")

#: `look(image bytes, question) -> text`; raises MediaError.
Look = Callable[[bytes, str], str]


def _which(program: str) -> str | None:
    return shutil.which(program)


def _importable(library: str) -> bool:
    return importlib.util.find_spec(library) is not None


# --- who gets what -----------------------------------------------------------

def availability(no_vision: str = "") -> dict[str, str]:
    """Tool name -> "" when it can be offered, else why not. `no_vision` is the
    reason this session's model cannot be shown an image, "" when it can."""
    no_ppm = "" if _which("pdftoppm") else "pdftoppm (poppler) is not installed"
    no_ocr = "" if _which("tesseract") else "tesseract is not installed"
    no_text = ("" if _importable("pypdf") or _which("pdftotext")
               else "needs pypdf or pdftotext (poppler)")
    return {
        "read_pdf": no_text,
        "view_image": no_vision,
        "view_pdf_page": no_vision or no_ppm,
        "ocr_image": no_ocr,
        "ocr_pdf_page": no_ocr or no_ppm,
        "image_info": "" if _importable("PIL") else "needs Pillow",
    }


# --- the look call -----------------------------------------------------------

def _without_image_data(text: str) -> str:
    """A server error can quote the request back: drop the image from it."""
    return re.sub(r"[A-Za-z0-9+/=]{80,}", "[image data]", text)[:400]


def make_look(backend, *, cancel=None) -> Look:
    """One tool-less call to the model this turn already runs on. The image
    lives in this request only; the caller gets text."""
    def _look(data: bytes, question: str) -> str:
        mime, body = images.for_model(data, pillow=_importable("PIL"))
        url = f"data:{mime};base64,{base64.b64encode(body).decode('ascii')}"
        question = (question.strip() or prompts.LOOK_DEFAULT_QUESTION)
        kw: dict = {}
        if cancel is not None:
            raise_if_cancelled(cancel)
            kw = {"stream": True, "on_token": lambda _t: raise_if_cancelled(cancel)}
        try:
            resp = backend.chat(
                [{"role": "system", "content": prompts.LOOK_SYSTEM},
                 {"role": "user", "content": [
                     {"type": "text", "text": question[:_MAX_QUESTION_CHARS]},
                     {"type": "image_url", "image_url": {"url": url}}]}],
                tools=None, max_tokens=LOOK_MAX_TOKENS, temperature=0.0, **kw)
        except Exception as e:
            raise MediaError("the model call for the image failed: "
                             + _without_image_data(f"{type(e).__name__}: {e}")
                             ) from None
        text = strip_leaked_reasoning(resp.text or "").strip()
        cut = resp.finish_reason == "length"
        if not text:
            raise MediaError("the model gave no answer about the image"
                             + (f" within {LOOK_MAX_TOKENS} tokens; ask something "
                                "narrower" if cut else ""))
        return text + ("\n[the answer was cut off at its length limit]" if cut else "")
    return _look


# --- shared by the tool fns --------------------------------------------------

def _tool(call: Callable[[Path, dict], str]):
    """`call(file, args)` as a tool fn. The path is resolved, and refused, by
    `read_file`'s own rule, with the error text that tool would give."""
    def _fn(args: dict) -> tuple[str, str | None]:
        try:
            file, _canon = fs._resolve_rel(args["path"])
            if not file.is_file():
                return "", f"File not found: {args['path']}"
            return call(file, args), None
        except WebError as e:           # MediaError, and run_argv's own
            return "", str(e)
        except Exception as e:
            return "", f"{type(e).__name__}: {e}"
    return _fn


def _int(args: dict, key: str, default: int) -> int:
    try:
        return int(args.get(key) or default)
    except (TypeError, ValueError):
        raise MediaError(f"`{key}` must be a number") from None


def _page(args: dict) -> int:
    page = _int(args, "page", 0)
    if page < 1:
        raise MediaError("`page` must be 1 or more")
    return page


def _lang(args: dict) -> str:
    lang = str(args.get("lang") or "eng")
    if not _LANG_RE.fullmatch(lang):
        raise MediaError("`lang` must be tesseract language codes such as eng or "
                         "eng+deu (a-z, _ and +, 2 to 40 characters)")
    return lang


def _marked(text: str) -> str:
    """Text taken from an image, after the line that says so, within the turn's
    read budget."""
    text = f"{prompts.IMAGE_TEXT_NOTE}\n{text}"
    limit = fs.read_limit()
    if len(text.encode("utf-8", "replace")) <= limit:
        return text
    return pdf.clip(text, limit - 60) + "\n[cut at the size limit]"


def _ocr(image: Path, lang: str, folder: Path, cancel) -> str:
    done = run_argv([_which("tesseract") or "tesseract", str(image), "stdout",
                     "-l", lang],
                    name="tesseract", cwd=str(folder), timeout_s=OCR_TIMEOUT_S,
                    cancel=cancel)
    if done.returncode:
        raise MediaError(f"tesseract failed (exit {done.returncode}): "
                         f"{done.stderr_tail or 'no message'}")
    text = done.stdout.strip()
    cut = len(done.stdout.encode("utf-8", "replace")) >= _STDOUT_BYTES
    if not text:
        return "No text was found in the image."
    if cut:
        text += "\n[cut: the image holds more text than is read back]"
    return _marked(text)


# --- definitions -------------------------------------------------------------

def _params(required: list[str], **properties) -> dict:
    return {"type": "object", "properties": properties, "required": required}


_PATH = {"type": "string", "description": "File path relative to the repo root."}
_PAGE = {"type": "integer", "description": "Page number, from 1."}
_QUESTION = {"type": "string",
             "description": "What you want to know. Default: a careful "
                            "description with all visible text."}
_LANG = {"type": "string",
         "description": "Tesseract language codes, e.g. eng or eng+deu "
                        "(default eng)."}

_DEFS = {d.name: d for d in (
    ToolDef(
        name="read_pdf",
        description=(
            "Read the text of a PDF file, page by page with page markers. Long "
            "documents stop at a size limit and say which first_page to go on "
            "with. A scanned PDF has no text; the result then says so."),
        parameters=_params(
            ["path"], path=_PATH,
            first_page={"type": "integer", "description": "Default 1."},
            last_page={"type": "integer",
                       "description": "Default 0 = to the end."},
            max_chars={"type": "integer",
                       "description": "Lower the size limit of the result "
                                      "(at least 1000)."})),
    ToolDef(
        name="view_image",
        description=(
            "Look at an image file (png, jpeg, webp, gif, bmp, tiff) and answer a "
            "question about it. Each call is a fresh look, so put everything you "
            "want to know in the question."),
        parameters=_params(["path"], path=_PATH, question=_QUESTION)),
    ToolDef(
        name="view_pdf_page",
        description=(
            "Look at ONE page of a PDF as an image and answer a question about "
            "it: layout, tables, charts, signatures, scans. For plain text use "
            "read_pdf, which is faster."),
        parameters=_params(["path", "page"], path=_PATH, page=_PAGE,
                           question=_QUESTION)),
    ToolDef(
        name="ocr_image",
        description="Extract the printed text of an image file with OCR.",
        parameters=_params(["path"], path=_PATH, lang=_LANG)),
    ToolDef(
        name="ocr_pdf_page",
        description=("Extract the printed text of ONE scanned PDF page with OCR. "
                     "Try read_pdf first."),
        parameters=_params(["path", "page"], path=_PATH, page=_PAGE, lang=_LANG)),
    ToolDef(
        name="image_info",
        description=(
            "Facts about an image file without looking at it: format, pixel size, "
            "frames, camera, date taken, GPS position, other metadata present."),
        parameters=_params(["path"], path=_PATH)),
)}


def media_tools(*, look: Look | None = None, cancel=None
                ) -> tuple[list[ToolDef], dict]:
    """The tools this session can use, as (defs, fns). `look` is None when the
    model cannot be shown an image."""
    offered = [name for name, why in
               availability("" if look else "no vision").items() if not why]

    def _read_pdf(file: Path, args: dict) -> str:
        budget = fs.read_limit()
        limit = min(budget, max(1000, _int(args, "max_chars", budget)))
        return pdf.read(
            file, max(1, _int(args, "first_page", 1)), _int(args, "last_page", 0),
            limit=limit, use_pypdf=_importable("pypdf"),
            pdftotext=_which("pdftotext"), cancel=cancel,
            instead=[n for n in ("ocr_pdf_page", "view_pdf_page") if n in offered])

    def _view_image(file: Path, args: dict) -> str:
        images.check_file(file)
        return _marked(look(file.read_bytes(), str(args.get("question") or "")))

    def _render(file: Path, page: int, side: int, folder: Path) -> Path:
        return pdf.render_page(file, page, side=side, folder=folder, cancel=cancel,
                               program=_which("pdftoppm") or "pdftoppm")

    def _view_pdf_page(file: Path, args: dict) -> str:
        page = _page(args)
        with pdf.scratch() as folder:
            data = _render(file, page, pdf.LOOK_PX, folder).read_bytes()
        return _marked(look(data, str(args.get("question") or "")))

    def _ocr_image(file: Path, args: dict) -> str:
        lang = _lang(args)
        # Not only for a clear message: tesseract takes a file it does not know
        # as a LIST of image files to open.
        images.check_file(file)
        with pdf.scratch() as folder:
            return _ocr(file, lang, folder, cancel)

    def _ocr_pdf_page(file: Path, args: dict) -> str:
        page, lang = _page(args), _lang(args)
        with pdf.scratch() as folder:
            return _ocr(_render(file, page, pdf.OCR_PX, folder), lang, folder, cancel)

    calls = {"read_pdf": _read_pdf, "view_image": _view_image,
             "view_pdf_page": _view_pdf_page, "ocr_image": _ocr_image,
             "ocr_pdf_page": _ocr_pdf_page,
             "image_info": lambda file, _args: images.describe(file)}
    return [_DEFS[n] for n in offered], {n: _tool(calls[n]) for n in offered}
