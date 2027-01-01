"""Regression tests for the opt-in image capability module (src/luxe/mcp_image/).

Fixtures are authored in-test with Pillow: small images, some carrying EXIF
(orientation, camera, GPS), XMP, comments, PNG text chunks and an ICC profile.

Skipped wholesale when the `[image]` extra is absent, so a lean benchmark
install stays green.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

pytest.importorskip("PIL", reason="needs the [image] extra (uv sync --extra image)")

from PIL import Image, ImageCms, PngImagePlugin  # noqa: E402

from luxe.mcp_image import ops  # noqa: E402

ORIENTATION, MAKE, GPS_IFD, EXIF_IFD = 0x0112, 0x010F, 0x8825, 0x8769

RED, BLUE = (255, 0, 0), (0, 0, 255)


# --- fixtures --------------------------------------------------------------

def _icc() -> bytes:
    return ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


def _exif(orientation: int = 1) -> Image.Exif:
    exif = Image.Exif()
    exif[ORIENTATION] = orientation
    exif[MAKE] = "ExampleCam"
    exif.get_ifd(GPS_IFD).update({1: "N", 2: (12.0, 30.0, 0.0)})
    return exif


def _halves(width: int = 40, height: int = 20) -> Image.Image:
    """Left half red, right half blue — enough to tell rotations apart."""
    img = Image.new("RGB", (width, height), BLUE)
    img.paste(RED, (0, 0, width // 2, height))
    return img


def _make_png(path: Path, size: tuple[int, int] = (40, 20)) -> Path:
    _halves(*size).save(path)
    return path


def _make_tagged_jpeg(path: Path, orientation: int = 1) -> Path:
    _halves().save(path, exif=_exif(orientation), icc_profile=_icc(),
                   comment=b"taken at the example place", quality=95)
    return path


def _make_tagged_png(path: Path) -> Path:
    info = PngImagePlugin.PngInfo()
    info.add_text("Description", "taken at the example place")
    info.add_itxt("XML:com.adobe.xmp", "<x:xmpmeta xmlns:x='adobe:ns:meta/'/>")
    _halves().save(path, pnginfo=info, exif=_exif(), icc_profile=_icc())
    return path


def _open(path: str | Path) -> Image.Image:
    img = Image.open(path)
    img.load()
    return img


def _near(pixel, colour) -> bool:
    return all(abs(a - b) < 40 for a, b in zip(pixel[:3], colour))


@pytest.fixture()
def png(tmp_path: Path) -> Path:
    return _make_png(tmp_path / "pic.png")


def _leftover_dirs(tmp_path: Path) -> list[str]:
    return [p.name for p in tmp_path.iterdir() if p.name.startswith(".luxe-image")]


# --- convert ---------------------------------------------------------------

@pytest.mark.parametrize("fmt, ext, pil", [
    ("png", ".png", "PNG"), ("jpeg", ".jpg", "JPEG"),
    ("webp", ".webp", "WEBP"), ("tiff", ".tiff", "TIFF"),
])
def test_convert(png: Path, fmt: str, ext: str, pil: str):
    before = png.read_bytes()
    res = ops.image_convert(str(png), fmt)
    out = Path(res["output"])
    assert out == png.parent / f"pic-converted{ext}"
    assert res["format"] == fmt
    assert (res["width"], res["height"]) == (40, 20)
    assert res["bytes"] == out.stat().st_size
    assert _open(out).format == pil
    assert png.read_bytes() == before
    assert _leftover_dirs(png.parent) == []


def test_convert_rejects_unknown_format_and_quality(png: Path):
    with pytest.raises(ops.ImageToolError, match="format must be"):
        ops.image_convert(str(png), "pdf")
    with pytest.raises(ops.ImageToolError, match="quality must be"):
        ops.image_convert(str(png), "jpeg", quality=0)


def test_convert_output_suffix_must_match_format(png: Path):
    with pytest.raises(ops.ImageToolError, match="does not match"):
        ops.image_convert(str(png), "jpeg", output=str(png.parent / "x.png"))


@pytest.mark.parametrize("mode", ["RGBA", "LA", "P"])
def test_transparency_to_jpeg_flattens_onto_white(tmp_path: Path, mode: str):
    src = tmp_path / "clear.png"
    img = Image.new("RGBA", (10, 10), (0, 0, 0, 0))
    img.convert(mode).save(src, **({"transparency": 0} if mode == "P" else {}))
    res = ops.image_convert(str(src), "jpeg")
    assert "white" in res["note"]
    out = _open(res["output"]).convert("RGB")
    assert _near(out.getpixel((5, 5)), (255, 255, 255))


def test_opaque_to_jpeg_says_nothing_about_transparency(png: Path):
    assert "white" not in ops.image_convert(str(png), "jpeg").get("note", "")


def test_transparency_survives_tiff_and_webp(tmp_path: Path):
    src = tmp_path / "clear.png"
    Image.new("P", (8, 8), 0).save(src, transparency=0)
    for fmt in ("tiff", "webp"):
        res = ops.image_convert(str(src), fmt)
        assert _open(res["output"]).convert("RGBA").getpixel((1, 1))[3] == 0


def test_sixteen_bit_to_jpeg_is_refused(tmp_path: Path):
    src = tmp_path / "deep.png"
    Image.new("I;16", (8, 8), 4000).save(src)
    with pytest.raises(ops.ImageToolError, match="png or tiff"):
        ops.image_convert(str(src), "jpeg")


def test_exif_orientation_is_applied_and_other_exif_kept(tmp_path: Path):
    src = _make_tagged_jpeg(tmp_path / "side.jpg", orientation=6)
    res = ops.image_convert(str(src), "png")
    out = _open(res["output"])
    assert out.size == (20, 40)
    exif = out.getexif()
    assert ORIENTATION not in exif
    assert exif[MAKE] == "ExampleCam"
    assert exif.get_ifd(GPS_IFD)[1] == "N"
    assert out.info["icc_profile"] == _icc()


def test_camera_jpeg_to_tiff_leaves_exif_out_and_says_so(tmp_path: Path):
    """libtiff rejects nested Exif/GPS blocks, so TIFF output carries none."""
    src = tmp_path / "camera.jpg"
    exif = _exif()
    exif.get_ifd(EXIF_IFD)[0x9003] = "2020:01:01 00:00:00"
    _halves().save(src, exif=exif)
    res = ops.image_convert(str(src), "tiff")
    assert "EXIF was not carried" in res["note"]
    assert MAKE not in _open(res["output"]).getexif()


def test_dropped_tiff_tags_are_reported(tmp_path: Path):
    src = tmp_path / "tagged.tiff"
    _halves().save(src, tiffinfo={270: "ExampleDescription"})
    res = ops.image_convert(str(src), "png")
    assert "TIFF metadata" in res["note"]
    assert b"ExampleDescription" not in Path(res["output"]).read_bytes()


# --- never overwrite, naming, paths ----------------------------------------

def _calls(src: Path, output: str):
    return [
        lambda: ops.image_convert(str(src), "png", output=output),
        lambda: ops.image_resize(str(src), max_side=10, output=output),
        lambda: ops.image_crop(str(src), 0, 0, 5, 5, output=output),
        lambda: ops.image_rotate(str(src), 90, output=output),
        lambda: ops.image_strip_metadata(str(src), output=output),
    ]


def test_never_overwrites_an_existing_output(png: Path):
    taken = png.parent / "taken.png"
    taken.write_bytes(b"keep me")
    for call in _calls(png, str(taken)):
        with pytest.raises(ops.ImageToolError, match="already exists"):
            call()
    assert taken.read_bytes() == b"keep me"


def test_never_writes_over_the_input(png: Path):
    before = png.read_bytes()
    for call in _calls(png, str(png)):
        with pytest.raises(ops.ImageToolError, match="overwrite the input"):
            call()
    assert png.read_bytes() == before


def test_a_dangling_symlink_counts_as_existing(png: Path):
    link = png.parent / "link.png"
    link.symlink_to(png.parent / "nowhere.png")
    with pytest.raises(ops.ImageToolError, match="already exists"):
        ops.image_rotate(str(png), 90, output=str(link))
    assert link.is_symlink()


def test_default_name_gets_a_number_on_collision(png: Path):
    names = [Path(ops.image_rotate(str(png), 90)["output"]).name
             for _ in range(3)]
    assert names == ["pic-rotated.png", "pic-rotated-2.png", "pic-rotated-3.png"]


@pytest.mark.parametrize("call, name", [
    (lambda p: ops.image_resize(p, max_side=10), "pic-resized.png"),
    (lambda p: ops.image_crop(p, 0, 0, 5, 5), "pic-cropped.png"),
    (lambda p: ops.image_strip_metadata(p), "pic-stripped.png"),
])
def test_default_output_is_a_sibling(png: Path, call, name: str):
    assert Path(call(str(png))["output"]) == png.parent / name


def test_home_is_expanded(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    _make_png(tmp_path / "pic.png")
    res = ops.image_rotate("~/pic.png", 90, output="~/sub/out.png")
    assert Path(res["output"]) == tmp_path / "sub" / "out.png"
    assert Path(res["output"]).is_file()


def test_missing_input(tmp_path: Path):
    with pytest.raises(ops.ImageToolError, match="input not found"):
        ops.image_rotate(str(tmp_path / "nope.png"), 90)
    with pytest.raises(ops.ImageToolError, match="input not found"):
        ops.image_rotate(str(tmp_path), 90)


def test_non_image_suffix_rejected(tmp_path: Path):
    txt = tmp_path / "notes.txt"
    txt.write_text("hi")
    with pytest.raises(ops.ImageToolError, match="not a supported image"):
        ops.image_rotate(str(txt), 90)


def test_unreadable_image_rejected(tmp_path: Path):
    bad = tmp_path / "bad.png"
    bad.write_text("this is not a png")
    with pytest.raises(ops.ImageToolError, match="cannot read"):
        ops.image_rotate(str(bad), 90)


def test_other_decoders_are_not_reachable_by_renaming(tmp_path: Path):
    """Pillow picks a decoder from the content; EPS runs ghostscript."""
    eps = tmp_path / "sneaky.png"
    _halves().save(eps, "EPS")
    with pytest.raises(ops.ImageToolError, match="cannot read"):
        ops.image_rotate(str(eps), 90)


def test_failed_write_leaves_nothing_behind(png: Path, monkeypatch):
    def _boom(self, fp, *a, **k):
        Path(fp).write_bytes(b"half")
        raise OSError("disk full")

    monkeypatch.setattr(Image.Image, "save", _boom)
    with pytest.raises(ops.ImageToolError, match="disk full"):
        ops.image_rotate(str(png), 90)
    assert sorted(p.name for p in png.parent.iterdir()) == ["pic.png"]


# --- resize ----------------------------------------------------------------

@pytest.mark.parametrize("kwargs, size", [
    ({"max_side": 20}, (20, 10)),
    ({"width": 10}, (10, 5)),
    ({"height": 5}, (10, 5)),
    ({"width": 7, "height": 9}, (7, 9)),
    ({"max_side": 80, "allow_upscale": True}, (80, 40)),
    ({"width": 80, "height": 80, "allow_upscale": True}, (80, 80)),
])
def test_resize(png: Path, kwargs: dict, size: tuple[int, int]):
    res = ops.image_resize(str(png), **kwargs)
    assert (res["width"], res["height"]) == size
    assert _open(res["output"]).size == size


def test_resize_max_side_does_not_upscale_by_default(png: Path):
    res = ops.image_resize(str(png), max_side=400)
    assert (res["width"], res["height"]) == (40, 20)
    assert "not upscaled" in res["note"]


@pytest.mark.parametrize("kwargs", [
    {"width": 80}, {"height": 40}, {"width": 10, "height": 40},
])
def test_resize_refuses_to_upscale_an_explicit_size(png: Path, kwargs: dict):
    with pytest.raises(ops.ImageToolError, match="allow_upscale"):
        ops.image_resize(str(png), **kwargs)


@pytest.mark.parametrize("kwargs", [
    {}, {"max_side": 10, "width": 5}, {"width": -1}, {"max_side": -5},
])
def test_resize_argument_errors(png: Path, kwargs: dict):
    with pytest.raises(ops.ImageToolError, match="max_side"):
        ops.image_resize(str(png), **kwargs)


def test_resize_output_is_bounded_by_the_pixel_cap(png: Path, monkeypatch):
    monkeypatch.setattr(ops, "MAX_PIXELS", 10_000)
    with pytest.raises(ops.ImageToolError, match="pixel"):
        ops.image_resize(str(png), max_side=100_000, allow_upscale=True)


# --- crop ------------------------------------------------------------------

def test_crop(png: Path):
    res = ops.image_crop(str(png), 20, 0, 40, 10)
    out = _open(res["output"])
    assert out.size == (20, 10)
    assert _near(out.getpixel((0, 0)), BLUE)


@pytest.mark.parametrize("box", [
    (-1, 0, 10, 10), (0, -1, 10, 10), (0, 0, 41, 10), (0, 0, 10, 21),
    (10, 0, 10, 10), (0, 10, 10, 10), (20, 0, 10, 10),
])
def test_crop_box_is_validated(png: Path, box: tuple[int, int, int, int]):
    with pytest.raises(ops.ImageToolError, match="crop box"):
        ops.image_crop(str(png), *box)
    assert sorted(p.name for p in png.parent.iterdir()) == ["pic.png"]


# --- rotate ----------------------------------------------------------------

@pytest.mark.parametrize("angle, size, red_at", [
    (90, (20, 40), (10, 5)),     # clockwise: the left half ends up on top
    (180, (40, 20), (30, 10)),
    (270, (20, 40), (10, 35)),
])
def test_rotate_is_clockwise(png: Path, angle: int, size, red_at):
    out = _open(ops.image_rotate(str(png), angle)["output"])
    assert out.size == size
    assert _near(out.getpixel(red_at), RED)


@pytest.mark.parametrize("angle", [0, 45, -90, 360])
def test_rotate_angle_is_validated(png: Path, angle: int):
    with pytest.raises(ops.ImageToolError, match="angle must be"):
        ops.image_rotate(str(png), angle)


def test_rotate_applies_and_clears_orientation(tmp_path: Path):
    # orientation 6 = "rotate 90 clockwise to display"; 90 more makes 180
    src = _make_tagged_jpeg(tmp_path / "side.jpg", orientation=6)
    out = _open(ops.image_rotate(str(src), 90)["output"])
    assert out.size == (40, 20)
    assert _near(out.getpixel((30, 10)), RED)
    assert ORIENTATION not in out.getexif()


# --- strip -----------------------------------------------------------------

def test_strip_removes_exif_gps_and_comment_from_jpeg(tmp_path: Path):
    src = _make_tagged_jpeg(tmp_path / "tagged.jpg")
    before = _open(src)
    assert before.getexif()[MAKE] == "ExampleCam"
    assert before.getexif().get_ifd(GPS_IFD)[1] == "N"
    assert before.info["comment"] == b"taken at the example place"

    res = ops.image_strip_metadata(str(src))
    after = _open(res["output"])
    assert dict(after.getexif()) == {}
    assert "exif" not in after.info and "comment" not in after.info
    assert after.info["icc_profile"] == _icc()
    assert b"ExampleCam" not in Path(res["output"]).read_bytes()


def test_strip_removes_text_chunks_and_xmp_from_png(tmp_path: Path):
    src = _make_tagged_png(tmp_path / "tagged.png")
    before = _open(src)
    assert before.text["Description"] == "taken at the example place"
    assert "XML:com.adobe.xmp" in before.text
    assert before.getexif().get_ifd(GPS_IFD)[1] == "N"

    after = _open(ops.image_strip_metadata(str(src))["output"])
    assert after.text == {}
    assert dict(after.getexif()) == {}
    assert after.info["icc_profile"] == _icc()


@pytest.mark.parametrize("fmt, name", [("WEBP", "t.webp"), ("TIFF", "t.tiff")])
def test_strip_webp_and_tiff(tmp_path: Path, fmt: str, name: str):
    src = tmp_path / name
    _halves().save(src, fmt, exif=_exif(), icc_profile=_icc())
    assert _open(src).getexif()[MAKE] == "ExampleCam"

    res = ops.image_strip_metadata(str(src))
    after = _open(res["output"])
    exif = after.getexif()
    assert MAKE not in exif and GPS_IFD not in exif and EXIF_IFD not in exif
    assert after.info["icc_profile"] == _icc()
    assert b"ExampleCam" not in Path(res["output"]).read_bytes()


def test_strip_keeps_the_picture_upright(tmp_path: Path):
    src = _make_tagged_jpeg(tmp_path / "side.jpg", orientation=6)
    assert _open(ops.image_strip_metadata(str(src))["output"]).size == (20, 40)


def test_lossless_webp_stays_lossless(tmp_path: Path):
    src = tmp_path / "exact.webp"
    img = Image.effect_noise((32, 32), 80).convert("RGB")
    img.save(src, lossless=True)
    out = _open(ops.image_strip_metadata(str(src))["output"])
    assert out.tobytes() == img.tobytes()


def test_strip_verifies_the_output_and_deletes_it_on_leftovers(
        tmp_path: Path, monkeypatch):
    src = _make_tagged_jpeg(tmp_path / "tagged.jpg")
    real_save = Image.Image.save

    def _leaky(self, fp, *a, **k):
        k["exif"] = _exif()
        real_save(self, fp, *a, **k)

    monkeypatch.setattr(Image.Image, "save", _leaky)
    with pytest.raises(ops.ImageToolError, match="still present"):
        ops.image_strip_metadata(str(src))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["tagged.jpg"]


# --- bounds ----------------------------------------------------------------

def test_default_caps():
    assert ops.MAX_INPUT_BYTES == 200 * 1024 * 1024
    assert ops.MAX_PIXELS == 200_000_000


def test_size_cap(png: Path, monkeypatch):
    monkeypatch.setattr(ops, "MAX_INPUT_BYTES", 10)
    with pytest.raises(ops.ImageToolError, match="too large"):
        ops.image_rotate(str(png), 90)


# 40x20 = 800 px: over the cap (Pillow only warns) and over twice the cap
# (Pillow raises) must both be refusals.
@pytest.mark.parametrize("cap", [500, 100])
def test_pixel_cap(png: Path, monkeypatch, cap: int):
    before = Image.MAX_IMAGE_PIXELS
    monkeypatch.setattr(ops, "MAX_PIXELS", cap)
    with pytest.raises(ops.ImageToolError, match="pixel"):
        ops.image_rotate(str(png), 90)
    assert Image.MAX_IMAGE_PIXELS == before
    assert sorted(p.name for p in png.parent.iterdir()) == ["pic.png"]


def test_animated_gif_uses_the_first_frame(tmp_path: Path):
    src = tmp_path / "anim.gif"
    Image.new("RGB", (10, 10), RED).save(
        src, save_all=True, append_images=[Image.new("RGB", (10, 10), BLUE)])
    assert _open(src).is_animated
    res = ops.image_convert(str(src), "png")
    assert "first frame" in res["note"]
    assert _near(_open(res["output"]).convert("RGB").getpixel((5, 5)), RED)


def test_same_format_tool_writes_png_for_a_gif(tmp_path: Path):
    src = tmp_path / "still.gif"
    Image.new("RGB", (10, 10), RED).save(src)
    res = ops.image_rotate(str(src), 90)
    assert res["format"] == "png"
    assert res["output"].endswith("still-rotated.png")
    assert "png" in res["note"]


# --- server wiring ---------------------------------------------------------

def test_server_registers_exactly_the_five_tools():
    from luxe.mcp_image.server import build_server
    tools = asyncio.run(build_server().list_tools())
    assert sorted(t.name for t in tools) == [
        "image_convert", "image_crop", "image_resize", "image_rotate",
        "image_strip_metadata",
    ]
    assert all((t.description or "").strip() for t in tools)


def test_server_renders_errors_as_text_not_exceptions(tmp_path: Path):
    from luxe.mcp_image.server import _wrap
    got = _wrap(ops.image_rotate, path=str(tmp_path / "missing.png"), angle=90)
    assert got.startswith("ERROR: ")
    assert "input not found" in got


def test_server_wrap_returns_json(png: Path):
    from luxe.mcp_image.server import _wrap
    got = _wrap(ops.image_rotate, path=str(png), angle=90)
    assert json.loads(got)["width"] == 20


def test_startup_without_pillow_says_what_to_install(monkeypatch):
    import sys
    from luxe.mcp_image import server
    monkeypatch.setitem(sys.modules, "PIL", None)
    with pytest.raises(SystemExit) as exc:
        server.main()
    assert "uv sync --extra image" in str(exc.value)


# --- the module must stay out of the benchmark path ------------------------

def test_image_tools_are_not_in_the_benchmark_tool_surface():
    from luxe.agents.single import _build_full_tool_surface
    defs, fns = _build_full_tool_surface(None, None)
    surface = {d.name for d in defs} | set(fns)
    leaked = sorted(n for n in surface if n.startswith("image_"))
    assert leaked == [], f"image tools leaked into the benchmark surface: {leaked}"


def test_default_mcp_config_ships_no_image_server():
    import yaml
    from luxe.mcp.client import default_mcp_config_path
    raw = yaml.safe_load(default_mcp_config_path().read_text())
    for server in raw["client"]["servers"] or []:
        blob = " ".join([str(server.get("command", ""))]
                        + [str(a) for a in server.get("args", []) or []])
        assert "luxe-image-mcp" not in blob, server
