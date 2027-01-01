"""Image operations — plain functions, no MCP imports.

Every function here writes a NEW file: it never writes over its input or any
existing file, and raises `ImageToolError` with a remedy on failure. The MCP
server in `server.py` is a thin wrapper; the tests drive this module directly.

Python extra (`uv sync --extra image`): pillow. It is imported inside the
functions, so importing this package without it does not fail.

What a derived file carries over from its input: the ICC colour profile, and
EXIF (without the orientation tag, which is applied to the pixels first).
Comments, XMP and text chunks are not carried over; `image_strip_metadata`
drops EXIF as well. No EXIF is carried out of a TIFF (there it shares its tag
table with the file's own layout) or into one (libtiff rejects nested blocks).
"""

from __future__ import annotations

import os
import shutil
import tempfile
import warnings
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

__all__ = [
    "ImageToolError",
    "image_convert",
    "image_resize",
    "image_crop",
    "image_rotate",
    "image_strip_metadata",
]


class ImageToolError(RuntimeError):
    """An image operation failed. The message always names the remedy."""


# --- dependency plumbing ---------------------------------------------------

def _require_py(module: str):
    try:
        return __import__(module)
    except ImportError as exc:
        raise ImageToolError(
            f"python package `{module}` is missing — install the image extra: "
            f"uv sync --extra image  (or: pip install '.[image]')"
        ) from exc


# --- bounds ----------------------------------------------------------------

#: Largest input file any tool will open.
MAX_INPUT_BYTES = 200 * 1024 * 1024
#: Largest image, input or output, in pixels. A small compressed file can
#: decode to gigabytes, so the file size cap alone does not bound memory.
MAX_PIXELS = 200_000_000

#: Decoders Pillow may try. Pillow picks one from the file's CONTENT, and some
#: (EPS runs ghostscript) must not be reachable by renaming a file.
_DECODERS = ("PNG", "JPEG", "WEBP", "TIFF", "GIF", "BMP")
_IN_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".gif",
                ".bmp")
#: Formats we write -> accepted output suffixes (the first is the default).
_FORMATS = {
    "png": (".png",),
    "jpeg": (".jpg", ".jpeg"),
    "webp": (".webp",),
    "tiff": (".tiff", ".tif"),
}
#: Quality for a lossy re-encode by the tools that take no `quality`.
_REENCODE_QUALITY = 95

_ORIENTATION = 0x0112
_EXIF_SUB_IFDS = (0x8769, 0x8825)  # Exif, GPS
#: TIFF tags that describe the pixel layout (plus the ICC profile). In a TIFF
#: these sit in the same table as EXIF, so stripping cannot mean "no tags".
_TIFF_STRUCTURAL = frozenset({
    254, 256, 257, 258, 259, 262, 266, 273, 277, 278, 279, 282, 283, 284, 296,
    317, 320, 322, 323, 324, 325, 332, 338, 339, 347, 529, 530, 531, 532, 34675,
})


# --- path plumbing ---------------------------------------------------------

def _in_path(path: str) -> Path:
    p = Path(path).expanduser()
    if not p.is_file():
        raise ImageToolError(f"input not found: {p}")
    if p.suffix.lower() not in _IN_SUFFIXES:
        raise ImageToolError(
            f"not a supported image: {p} — expected one of "
            f"{', '.join(_IN_SUFFIXES)}")
    size = p.stat().st_size
    if size > MAX_INPUT_BYTES:
        raise ImageToolError(
            f"input too large: {p} is {size} bytes, the cap is "
            f"{MAX_INPUT_BYTES}")
    return p.resolve()


def _resolve_out(src: Path, out: str, op: str, fmt: str) -> Path:
    """`out`, or a free sibling `<stem>-<op>[-N]<suffix>`. Never the input,
    never an existing path."""
    suffixes = _FORMATS[fmt]
    if not out:
        suffix = src.suffix if src.suffix.lower() in suffixes else suffixes[0]
        dest = src.with_name(f"{src.stem}-{op}{suffix}")
        n = 2
        while os.path.lexists(dest):
            dest = src.with_name(f"{src.stem}-{op}-{n}{suffix}")
            n += 1
        return dest
    dest = Path(out).expanduser()
    dest = dest if dest.is_absolute() else (Path.cwd() / dest)
    if dest.resolve() == src.resolve():
        raise ImageToolError(
            f"output would overwrite the input ({src}) — these tools never "
            f"modify an original; pass a different `output` path")
    if os.path.lexists(dest):  # a dangling symlink is something to keep too
        raise ImageToolError(
            f"output already exists: {dest} — pass a different `output` path")
    if dest.suffix.lower() not in suffixes:
        raise ImageToolError(
            f"output suffix of {dest.name} does not match the {fmt} format — "
            f"use {' or '.join(suffixes)} (image_convert changes formats)")
    return dest


# --- reading ---------------------------------------------------------------

@contextmanager
def _pixel_cap():
    """Pillow's decompression-bomb check at MAX_PIXELS, as an error."""
    _require_py("PIL")
    from PIL import Image  # noqa: PLC0415 - guarded above

    previous = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            yield
    except (Image.DecompressionBombError,
            Image.DecompressionBombWarning) as exc:
        raise ImageToolError(
            f"image is over the {MAX_PIXELS} pixel cap: {exc}") from exc
    finally:
        Image.MAX_IMAGE_PIXELS = previous


def _webp_is_lossless(src: Path) -> bool:
    """Walk the RIFF chunks for `VP8L`, so a lossless WebP is not silently
    re-encoded lossy."""
    with open(src, "rb") as fh:
        fh.seek(12)
        while len(head := fh.read(8)) == 8:
            if head[:4] in (b"VP8L", b"VP8 "):
                return head[:4] == b"VP8L"
            length = int.from_bytes(head[4:], "little")
            fh.seek(length + (length & 1), os.SEEK_CUR)
    return False


def _carried_exif(img) -> bytes:
    """EXIF to write into a derived file. Re-serialised rather than copied:
    that leaves out the embedded thumbnail, which would still show what a crop
    removed."""
    exif = img.getexif()
    exif.pop(_ORIENTATION, None)
    if not exif:
        return b""
    for tag in _EXIF_SUB_IFDS:
        if tag in exif:
            exif.get_ifd(tag)
    return exif.tobytes()


def _load(src: Path) -> tuple[Any, dict[str, Any]]:
    """First frame of `src`, upright, plus what we know about the source."""
    from PIL import Image, ImageOps  # noqa: PLC0415 - _pixel_cap checked

    notes: list[str] = []
    try:
        with Image.open(src, formats=_DECODERS) as opened:
            if opened.width * opened.height > MAX_PIXELS:
                raise ImageToolError(
                    f"{src.name} is {opened.width}x{opened.height}, over the "
                    f"{MAX_PIXELS} pixel cap")
            # MPO is a phone JPEG with extra pictures appended.
            fmt = (opened.format or "").lower().replace("mpo", "jpeg")
            if getattr(opened, "is_animated", False):
                opened.seek(0)
                notes.append("input has several frames; only the first frame "
                             "was used")
            opened.load()
            # Read before transposing: the copy has no TIFF tag table.
            if fmt == "tiff" and (set(opened.getexif()) - _TIFF_STRUCTURAL
                                  - {_ORIENTATION}):
                notes.append("TIFF metadata tags were not carried over")
            img = ImageOps.exif_transpose(opened)
    except (OSError, SyntaxError, ValueError) as exc:
        raise ImageToolError(
            f"cannot read {src.name} as an image: {exc}") from exc

    exif = b""
    try:
        if fmt != "tiff":
            exif = _carried_exif(img)
    except Exception:  # noqa: BLE001 - malformed EXIF raises assorted types
        notes.append("EXIF was unreadable and was not carried over")
    return img, {"format": fmt, "exif": exif,
                 "icc": img.info.get("icc_profile"), "notes": notes,
                 "lossless_webp": fmt == "webp" and _webp_is_lossless(src)}


# --- writing ---------------------------------------------------------------

def _has_alpha(img) -> bool:
    return "A" in img.getbands() or "transparency" in img.info


def _family(mode: str) -> str:
    if mode in ("1", "L", "LA", "F") or mode.startswith("I"):
        return "gray"
    if mode in ("RGB", "RGBA", "P", "PA"):
        return "rgb"
    return mode


def _for_format(img, fmt: str, notes: list[str]):
    """`img` in a mode that `fmt` can store."""
    from PIL import Image  # noqa: PLC0415 - _pixel_cap checked

    mode = img.mode
    deep = mode.startswith("I") or mode == "F"
    if deep and (fmt in ("jpeg", "webp") or (fmt == "png" and mode == "F")):
        raise ImageToolError(
            f"a {mode} (16-bit or float) image cannot be written as {fmt} "
            f"without losing range — convert to png or tiff"
            if mode != "F" else
            f"a float image cannot be written as {fmt} — convert to tiff")
    gray = _family(mode) == "gray"

    if fmt == "jpeg":
        if _has_alpha(img):
            rgba = img.convert("RGBA")
            if rgba.getchannel("A").getextrema()[0] < 255:
                notes.append("transparency was flattened onto white")
            white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            white.alpha_composite(rgba)
            return white.convert("L" if gray else "RGB")
        if mode in ("RGB", "L", "CMYK"):
            return img
        return img.convert("L" if gray else "RGB")
    if fmt == "webp":
        want = "RGBA" if _has_alpha(img) else "RGB"
        return img if mode == want else img.convert(want)
    if fmt == "png":
        if mode in ("1", "L", "LA", "P", "RGB", "RGBA") or deep:
            return img
        return img.convert("RGBA" if _has_alpha(img) else "RGB")
    # tiff has nowhere to keep a transparency key: make it an alpha channel
    if mode == "PA" or "transparency" in img.info:
        return img.convert("LA" if gray else "RGBA")
    return img


def _leftover_metadata(path: Path) -> list[str]:
    """Names of the metadata fields still present in a written file."""
    from PIL import Image  # noqa: PLC0415 - _pixel_cap checked

    found: list[str] = []
    with Image.open(path, formats=_DECODERS) as img:
        img.load()
        tags = set(img.getexif())
        if img.format == "TIFF":
            tags |= set(img.tag_v2)
            tags -= _TIFF_STRUCTURAL
        if tags:
            found.append(f"EXIF tags {sorted(tags)}")
        found += [k for k in ("exif", "xmp", "XML:com.adobe.xmp", "comment",
                              "photoshop")
                  if k in img.info and not (k == "exif" and img.format == "TIFF")]
        if getattr(img, "text", None):
            found.append(f"text chunks {sorted(img.text)}")
        found += [name for name, _ in getattr(img, "applist", [])
                  if name in ("APP1", "APP13", "COM")]
    return found


def _write(img, dest: Path, fmt: str, *, icc: bytes | None, exif: bytes,
           quality: int, lossless: bool,
           check: Callable[[Path], None] | None = None) -> None:
    """Encode into a private directory beside `dest`, then `os.replace`."""
    # Pillow's savers fall back to `info` for comments, XMP and the like, so
    # only what the pixels need survives; metadata is passed explicitly.
    img.info = {k: v for k, v in img.info.items() if k == "transparency"}
    kwargs: dict[str, Any] = {}
    if icc:
        kwargs["icc_profile"] = icc
    if exif:
        kwargs["exif"] = exif
    if fmt in ("jpeg", "webp"):
        kwargs["quality"] = quality
    if fmt == "webp" and lossless:
        kwargs["lossless"] = True
        kwargs["exact"] = True  # keep the colour of fully transparent pixels
    if fmt == "tiff":
        kwargs["compression"] = "tiff_deflate"

    dest.parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix=".luxe-image-", dir=dest.parent))
    try:
        tmp = scratch / f"out{_FORMATS[fmt][0]}"
        img.save(tmp, fmt.upper(), **kwargs)
        if check:
            check(tmp)
        if os.path.lexists(dest):  # it appeared while we were encoding
            raise ImageToolError(f"output already exists: {dest}")
        os.replace(tmp, dest)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _produce(path: str, output: str, op: str,
             transform: Callable[[Any, list[str]], Any], *,
             fmt: str = "", quality: int = _REENCODE_QUALITY,
             strip: bool = False) -> dict[str, Any]:
    """The one pipeline every tool runs: load, transform, write, report."""
    src = _in_path(path)
    with _pixel_cap():
        img, info = _load(src)
        notes: list[str] = info["notes"]
        if not fmt:
            fmt = info["format"] if info["format"] in _FORMATS else "png"
            if fmt != info["format"]:
                notes.append(f"{info['format']} is not written here; the "
                             f"output is png")
        dest = _resolve_out(src, output, op, fmt)

        def verify(tmp: Path) -> None:
            left = _leftover_metadata(tmp)
            if left:
                raise ImageToolError(
                    f"metadata is still present after stripping "
                    f"({', '.join(left)}); the output was deleted")

        try:
            img = transform(img, notes)
            icc = info["icc"]
            source_family = _family(img.mode)
            img = _for_format(img, fmt, notes)
            if icc and _family(img.mode) != source_family:
                icc = None
                notes.append("the ICC profile does not fit the new colour "
                             "mode and was dropped")
            exif = b"" if strip else info["exif"]
            if exif and fmt == "tiff":
                exif = b""
                notes.append("EXIF was not carried into the TIFF")
            _write(img, dest, fmt, icc=icc, exif=exif, quality=quality,
                   lossless=info["lossless_webp"],
                   check=verify if strip else None)
            size = dest.stat().st_size
        except ImageToolError:
            raise
        except (OSError, RuntimeError, ValueError, SyntaxError) as exc:
            raise ImageToolError(f"could not write {dest}: {exc}") from exc

    result: dict[str, Any] = {
        "input": str(src), "output": str(dest), "format": fmt,
        "width": img.width, "height": img.height, "bytes": size,
    }
    if notes:
        result["note"] = "; ".join(notes)
    return result


# --- tools -----------------------------------------------------------------

def image_convert(path: str, format: str, output: str = "",  # noqa: A002
                  quality: int = 90) -> dict[str, Any]:
    """Re-encode as png, jpeg, webp or tiff. `quality` (1-100) applies to jpeg
    and webp. Transparency is flattened onto white for jpeg."""
    if format not in _FORMATS:
        raise ImageToolError(
            f"format must be one of {', '.join(_FORMATS)}, got {format!r}")
    if not 1 <= int(quality) <= 100:
        raise ImageToolError(f"quality must be 1-100, got {quality}")
    return _produce(path, output, "converted", lambda img, _notes: img,
                    fmt=format, quality=int(quality))


def image_resize(path: str, max_side: int = 0, width: int = 0,
                 height: int = 0, output: str = "",
                 allow_upscale: bool = False) -> dict[str, Any]:
    """Resize to fit `max_side`, or to `width` and/or `height` (both = exact).

    Without `allow_upscale`, an image already within `max_side` is written at
    its own size, and an explicit width/height larger than the input is an
    error.
    """
    if (min(max_side, width, height) < 0
            or bool(max_side) == bool(width or height)):
        raise ImageToolError(
            "pass either max_side, or width and/or height, as positive pixel "
            "counts")

    def resize(img, notes: list[str]):
        from PIL import Image  # noqa: PLC0415 - _pixel_cap checked

        w, h = img.size
        if max_side:
            scale = max_side / max(w, h)
            if scale > 1 and not allow_upscale:
                notes.append("already within max_side; not upscaled (pass "
                             "allow_upscale=true to enlarge)")
                return img
            size = (max(1, round(w * scale)), max(1, round(h * scale)))
        else:
            if (width > w or height > h) and not allow_upscale:
                raise ImageToolError(
                    f"that would upscale a {w}x{h} image — pass "
                    f"allow_upscale=true if you mean it")
            size = (width or max(1, round(w * height / h)),
                    height or max(1, round(h * width / w)))
        if size[0] * size[1] > MAX_PIXELS:
            raise ImageToolError(
                f"{size[0]}x{size[1]} is over the {MAX_PIXELS} pixel cap")
        # Palette and 1-bit images would be resampled nearest-neighbour.
        if img.mode in ("P", "PA"):
            img = img.convert("RGBA" if _has_alpha(img) else "RGB")
        elif img.mode == "1":
            img = img.convert("L")
        return img.resize(size, Image.Resampling.LANCZOS)

    return _produce(path, output, "resized", resize)


def image_crop(path: str, left: int, top: int, right: int, bottom: int,
               output: str = "") -> dict[str, Any]:
    """Keep the pixel box from (left, top) up to, not including,
    (right, bottom). Origin is the top-left of the upright image."""
    def crop(img, _notes):
        w, h = img.size
        if not (0 <= left < right <= w and 0 <= top < bottom <= h):
            raise ImageToolError(
                f"invalid crop box ({left}, {top}, {right}, {bottom}) for a "
                f"{w}x{h} image — need 0 <= left < right <= {w} and "
                f"0 <= top < bottom <= {h}")
        return img.crop((left, top, right, bottom))

    return _produce(path, output, "cropped", crop)


def image_rotate(path: str, angle: int, output: str = "") -> dict[str, Any]:
    """Rotate clockwise by 90, 180 or 270 degrees, after applying the EXIF
    orientation (which the output no longer carries)."""
    if angle not in (90, 180, 270):
        raise ImageToolError(f"angle must be 90, 180 or 270 (got {angle})")

    def rotate(img, _notes):
        from PIL import Image  # noqa: PLC0415 - _pixel_cap checked

        # Pillow's names count counter-clockwise.
        t = Image.Transpose
        return img.transpose(
            {90: t.ROTATE_270, 180: t.ROTATE_180, 270: t.ROTATE_90}[angle])

    return _produce(path, output, "rotated", rotate)


def image_strip_metadata(path: str, output: str = "") -> dict[str, Any]:
    """Re-encode the pixels without EXIF, GPS, XMP, comments or text chunks
    (the ICC profile stays), and check the written file before keeping it."""
    return _produce(path, output, "stripped", lambda img, _notes: img,
                    strip=True)
