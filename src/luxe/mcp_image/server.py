"""`luxe-image-mcp` — stdio MCP server exposing the image tools.

Opt in from an interactive session:

    luxe chat --mcp image --mcp-config <config with an image server entry>

Tools arrive namespaced `mcp__image__<tool>`. Every one writes a file, so all
five belong in the server entry's `gate_tools`, and `luxe chat` then
withholds them until `/mcp ask|all`.

Tool docstrings are the model's documentation — they say what the tool does,
what it will not do, and what to run when it fails.
"""

from __future__ import annotations

import json
import sys

from luxe.mcp_image import ops


def _wrap(fn, **kwargs) -> str:
    """Call an ops function and render JSON, turning errors into text."""
    try:
        return json.dumps(fn(**kwargs), indent=2, default=str)
    except ops.ImageToolError as exc:
        return f"ERROR: {exc}"
    except Exception as exc:  # noqa: BLE001 - never kill the session
        return f"ERROR: {type(exc).__name__}: {exc}"


def build_server():
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("luxe-image")

    @mcp.tool()
    def image_convert(path: str, format: str, output: str = "",  # noqa: A002
                      quality: int = 90) -> str:
        """Convert an image to png, jpeg, webp or tiff.

        `quality` (1-100) applies to jpeg and webp. Converting something
        transparent to jpeg flattens it onto white, and the result says so.
        Writes a NEW file (`<name>-converted.<ext>` by default) and never
        overwrites one. Only the first frame of an animated image is used."""
        return _wrap(ops.image_convert, path=path, format=format,
                     output=output, quality=quality)

    @mcp.tool()
    def image_resize(path: str, max_side: int = 0, width: int = 0,
                     height: int = 0, output: str = "",
                     allow_upscale: bool = False) -> str:
        """Resize an image. Pass `max_side` to fit the longer edge (keeps the
        aspect ratio), or `width` and/or `height` (both = that exact size, one
        = keeps the ratio).

        Never enlarges unless `allow_upscale=true`. Writes a NEW file
        (`<name>-resized.<ext>` by default) and never overwrites one."""
        return _wrap(ops.image_resize, path=path, max_side=max_side,
                     width=width, height=height, output=output,
                     allow_upscale=allow_upscale)

    @mcp.tool()
    def image_crop(path: str, left: int, top: int, right: int, bottom: int,
                   output: str = "") -> str:
        """Crop to a pixel box. Origin is the TOP-LEFT of the image as it is
        displayed; `right` and `bottom` are exclusive, so the result is
        (right-left) x (bottom-top). The box must lie inside the image.

        Writes a NEW file (`<name>-cropped.<ext>` by default) and never
        overwrites one."""
        return _wrap(ops.image_crop, path=path, left=left, top=top,
                     right=right, bottom=bottom, output=output)

    @mcp.tool()
    def image_rotate(path: str, angle: int, output: str = "") -> str:
        """Rotate an image CLOCKWISE by 90, 180 or 270 degrees.

        The EXIF orientation is applied first and removed, so the angle is
        relative to how the picture is displayed. Writes a NEW file
        (`<name>-rotated.<ext>` by default) and never overwrites one."""
        return _wrap(ops.image_rotate, path=path, angle=angle, output=output)

    @mcp.tool()
    def image_strip_metadata(path: str, output: str = "") -> str:
        """Remove EXIF (including GPS location), XMP, comments and text chunks,
        keeping the ICC colour profile — for a picture about to be shared.

        Re-encodes the pixels, then re-reads the output; if any of that
        metadata is still there the output is deleted and this errors. It does
        not remove anything visible in the picture itself. Writes a NEW file
        (`<name>-stripped.<ext>` by default) and never overwrites one."""
        return _wrap(ops.image_strip_metadata, path=path, output=output)

    return mcp


def main() -> None:
    try:
        ops._require_py("PIL")  # say so at startup, not on the first call
    except ops.ImageToolError as exc:
        sys.exit(f"luxe-image-mcp: {exc}")
    build_server().run(transport="stdio")


if __name__ == "__main__":
    main()
