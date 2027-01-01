"""Image files: what is accepted, what is sent to the model, what is in them.

Pillow is optional and imported lazily. It only ever gets the formats in
`_FORMATS`, and the pixel count is checked from the header, before decoding.
"""

from __future__ import annotations

import io
import re
import warnings
from pathlib import Path

from luxe.web.fetch import WebError

MAX_BYTES = 20 * 1024 * 1024
MAX_BYTES_RAW = 5 * 1024 * 1024     # sent as it is, without Pillow
MAX_SIDE = 1568
MAX_PIXELS = 89_000_000             # just under Pillow's own warning threshold

_FORMATS = ("PNG", "JPEG", "WEBP", "GIF", "BMP", "TIFF")
_MAGIC = ((b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpeg"),
          (b"GIF87a", "gif"), (b"GIF89a", "gif"), (b"BM", "bmp"),
          (b"II*\0", "tiff"), (b"MM\0*", "tiff"))


class MediaError(WebError):
    """A message for the model. It is a `WebError` so that `web_page`, and
    callers of `run_argv`, handle one type."""


def kind_of(head: bytes) -> str | None:
    """The image type the first bytes declare, or None."""
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return next((kind for magic, kind in _MAGIC if head.startswith(magic)), None)


def check_file(file: Path) -> str:
    """The image type of `file`; MediaError when it is not one, or too big."""
    size = file.stat().st_size
    if size > MAX_BYTES:
        raise MediaError(f"the image is {size:,} bytes; the limit is 20 MB")
    with open(file, "rb") as f:
        kind = kind_of(f.read(16))
    if kind is None:
        raise MediaError("not a supported image (png, jpeg, webp, gif, bmp, tiff)")
    return kind


def _open(source):
    """A Pillow image with its header read and its pixel count checked."""
    from PIL import Image
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            im = Image.open(source, formats=_FORMATS)
    except Image.DecompressionBombError as e:
        raise MediaError("the image has too many pixels to open") from e
    except Exception as e:
        raise MediaError(f"the image could not be read ({type(e).__name__})") from e
    if im.width * im.height > MAX_PIXELS:
        im.close()
        raise MediaError(f"the image has too many pixels ({im.width} x "
                         f"{im.height}; the limit is {MAX_PIXELS:,})")
    return im


def for_model(data: bytes, *, pillow: bool) -> tuple[str, bytes]:
    """(mime type, bytes) to send: upright, at most MAX_SIDE on the long side,
    first frame, no metadata. Without Pillow: a small png or jpeg as it is."""
    kind = kind_of(data[:16])
    if kind is None:
        raise MediaError("not a supported image (png, jpeg, webp, gif, bmp, tiff)")
    if not pillow:
        if kind not in ("png", "jpeg"):
            raise MediaError(f"reading a {kind} image needs Pillow, which is not "
                             "installed; only png and jpeg work without it")
        if len(data) > MAX_BYTES_RAW:
            raise MediaError("without Pillow, which is not installed, an image "
                             "can be at most 5 MB")
        return f"image/{kind}", data

    from PIL import Image, ImageOps
    with _open(io.BytesIO(data)) as im:
        try:
            im.draft("RGB", (MAX_SIDE, MAX_SIDE))    # jpeg: decode smaller
            out = ImageOps.exif_transpose(im)
            if "A" in out.getbands() or "transparency" in out.info:
                out = out.convert("RGBA")
                flat = Image.new("RGB", out.size, "white")
                flat.paste(out, mask=out.getchannel("A"))
                out = flat
            out = out.convert("RGB")
            out.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
            out.info.clear()                         # exif, colour profile
            photo = kind in ("jpeg", "webp")
            buf = io.BytesIO()
            if photo:
                out.save(buf, "JPEG", quality=90)
            else:
                out.save(buf, "PNG")
        except Exception as e:
            raise MediaError("the image could not be read "
                             f"({type(e).__name__})") from e
    return ("image/jpeg" if photo else "image/png"), buf.getvalue()


def _plain(value) -> str:
    """Metadata is written by strangers: one short line, no control characters."""
    return re.sub(r"[^\x20-\x7e\u00a0-\u024f]+", " ", str(value)).strip()[:120]


def _degrees(parts, ref) -> float:
    d, m, s = (float(x) for x in parts)
    value = d + m / 60 + s / 3600
    return round(-value if str(ref).strip("\0 ").upper() in ("S", "W") else value, 6)


def _gps(exif) -> str:
    gps = exif.get_ifd(0x8825)
    if not gps:
        return "none"
    try:
        out = f"{_degrees(gps[2], gps[1])}, {_degrees(gps[4], gps[3])}"
    except Exception:
        return "present, but without a readable position"
    try:
        below = gps.get(5) in (1, b"\x01")
        out += f", altitude {-float(gps[6]) if below else float(gps[6]):g} m"
    except Exception:
        pass
    return f"{out} (latitude, longitude)"


def describe(file: Path) -> str:
    """Format, size and metadata of an image file, one fact per line."""
    with open(file, "rb") as f:
        if kind_of(f.read(16)) is None:
            raise MediaError(
                "not a supported image (png, jpeg, webp, gif, bmp, tiff)")
    with _open(file) as im:
        try:
            lines = [f"format: {im.format}", f"size: {im.width} x {im.height} pixels",
                     f"mode: {im.mode}", f"frames: {getattr(im, 'n_frames', 1)}",
                     f"file size: {file.stat().st_size} bytes"]
            exif = im.getexif()
            taken = exif.get_ifd(0x8769).get(36867) or exif.get(306)
            for label, value in (("camera make", exif.get(271)),
                                 ("camera model", exif.get(272)),
                                 ("date taken", taken),
                                 ("orientation", exif.get(274))):
                if value not in (None, ""):
                    lines.append(f"{label}: {_plain(value)}")
            lines.append(f"GPS: {_gps(exif)}")
            other = []
            if "icc_profile" in im.info:
                other.append("ICC profile")
            text = getattr(im, "text", None) or {}      # png: reads to the end
            if "xmp" in im.info or "XML:com.adobe.xmp" in text or 700 in exif:
                other.append("XMP")
            if "photoshop" in im.info or 33723 in exif:
                other.append("IPTC/Photoshop")
            if "comment" in im.info:
                other.append("comment")
            other += [f"text chunk {_plain(k)!r}" for k in list(text)[:20]
                      if k != "XML:com.adobe.xmp"]
        except Exception as e:
            raise MediaError("the image could not be read "
                             f"({type(e).__name__})") from e
    lines.append("other metadata: " + (", ".join(other) or "none"))
    return "\n".join(lines)
