"""The look of the two browser pages: the page theme, its files, and the operator's font."""

from __future__ import annotations

import asyncio
import importlib.resources
import re
import subprocess

import pytest

pytest.importorskip("textual_serve")

from click.testing import CliRunner  # noqa: E402

from luxe import sitefile  # noqa: E402
from luxe.cli import main  # noqa: E402
from luxe.cli import webui as cli  # noqa: E402
from luxe.webui import serve  # noqa: E402
from tests.test_webui import served  # noqa: E402, F401
from tests.test_webui_auth import _Page  # noqa: E402
from tests.test_webui_gate import SITE, SRC, no_secrets_in_logs, rig  # noqa: E402, F401

PACKAGE = importlib.resources.files("luxe.webui")
THEME = ("/theme/theme.css", "/theme/theme.js")
LOGIN_METHODS = ["grant", "key", "both"]

DARK = {
    "--bg": "#272822", "--surface": "rgba(62, 61, 50, 0.6)", "--surface-strong": "rgba(73, 72, 62, 0.85)",
    "--border": "rgba(248, 248, 242, 0.1)", "--text": "#f8f8f2", "--muted": "#75715e", "--accent": "#fd971f",
    "--accent-soft": "rgba(253, 151, 31, 0.14)", "--green": "#a6e22e", "--red": "#f92672",
    "--shadow": "0 18px 60px rgba(0, 0, 0, 0.5)",
}
LIGHT = {
    "--bg": "#fafafa", "--surface": "rgba(39, 40, 34, 0.04)", "--surface-strong": "rgba(39, 40, 34, 0.08)",
    "--border": "rgba(39, 40, 34, 0.12)", "--text": "#272822", "--muted": "#75715e", "--accent": "#c24f0d",
    "--accent-soft": "rgba(194, 79, 13, 0.12)", "--green": "#4d8500", "--red": "#c00e5a",
    "--shadow": "0 8px 32px rgba(39, 40, 34, 0.08)",
}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self' data:; "
       f"connect-src 'self' wss://{SITE.host}; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def text(name: str) -> str:
    return PACKAGE.joinpath(name).read_text(encoding="utf-8")


def block(css: str, selector: str) -> dict[str, str]:
    body = re.search(rf"(?m)^{re.escape(selector)} \{{\n(.*?)^\}}", css, re.S | re.M)[1]
    return dict(re.findall(r"(--[\w-]+):\s+([^;]+);", body))


def contrast(fg: str, bg: tuple) -> float:
    def lum(c):
        low = [v / 255 for v in c]
        r, g, b = (v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in low)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    a, b = sorted((lum(rgb(fg)), lum(bg)), reverse=True)
    return (a + 0.05) / (b + 0.05)


def rgb(colour: str) -> tuple:
    return tuple(int(colour[i:i + 2], 16) for i in (1, 3, 5))


def test_the_tokens():
    css = text("static/theme/theme.css")
    dark, light = block(css, ':root,\nhtml[data-theme="dark"]'), block(css, 'html[data-theme="light"]')
    for got, want in ((dark, DARK), (light, LIGHT)):
        assert {k: v for k, v in got.items() if k != "--muted-text"} == want
        # Small text reaches 4.5:1, on the page and on a card.
        *layer, alpha = [float(n) for n in re.findall(r"[\d.]+", got["--surface"])]
        bg = rgb(got["--bg"])
        card = tuple(f * alpha + b * (1 - alpha) for f, b in zip(layer, bg))
        for under in (bg, card):
            assert contrast(got["--muted-text"], under) >= 4.5
            assert contrast(got["--text"], under) >= 4.5
        assert contrast(got["--bg"], rgb(got["--accent"])) >= 4.5  # the primary button
    for name in ("static/login/login.css", "static/page/page.css"):
        assert not re.search(r"(?m)^\s*--[\w-]+\s*:", text(name)), f"{name} has tokens of its own"


def test_no_shipped_file_asks_the_system_for_a_theme():
    shipped = [p for p in (SRC / "luxe" / "webui").rglob("*") if p.suffix in (".css", ".js", ".html")]
    assert len(shipped) >= 8
    for p in shipped:
        assert "prefers-color-scheme" not in p.read_text(encoding="utf-8"), p


def test_no_private_name_in_the_repo():
    root = SRC.parent
    word = "zol" + "eb"  # not written out: this file is searched too
    tracked = subprocess.run(["git", "grep", "-Iil", "--untracked", word], cwd=root, capture_output=True, text=True)
    if tracked.returncode == 128:
        pytest.skip("not a git checkout")
    assert (tracked.returncode, tracked.stdout) == (1, "")


@pytest.mark.parametrize("name", ["login.html", "app_index.html"])
def test_the_head_script_comes_before_any_stylesheet(name):
    source = text(f"templates/{name}")
    head = source.partition("</head>")[0]
    script = '<script src="/theme/theme.js"></script>'  # no defer, no async
    assert head.count(script) == 1 and head.index(script) < head.index('rel="stylesheet"')
    assert head.index("/theme/theme.css") > head.index(script)
    assert "<title>{{ title }}</title>" in head
    assert not re.search(r"<style|\sstyle=|<script(?![^>]*\bsrc=)", source)


def test_the_toggle_is_on_the_login_page_only():
    button = ('<button id="theme-toggle" class="theme-toggle" type="button" '
              'aria-label="Toggle color theme"></button>')
    login = text("templates/login.html")
    assert button in login and login.index('class="page-header"') < login.index(button) < login.index("<main>")
    assert "theme-toggle" not in text("templates/app_index.html")
    css, js = text("static/theme/theme.css"), text("static/theme/theme.js")
    assert "position: fixed" not in css and ".theme-toggle {\n  display: none;" in css
    assert "'luxe-theme'" in js and "let theme = 'dark';" in js


@pytest.mark.parametrize("login", LOGIN_METHODS)
def test_the_scripts_find_their_ids(rig, login):  # noqa: F811
    async def go():
        async with rig(login=login) as r:
            page = _Page((await r.get("/login"))[2].decode())
        assert not page.bad
        used = set()
        scripts = [p for p in page.links if p.startswith("/login/static/") and p.endswith(".js")]
        for link in scripts:
            source = text("static/login/" + link.rpartition("/")[2])
            used |= set(re.findall(r"""(?:\$\(|getElementById\()['"]([\w-]+)['"]""", source))
            used |= set(re.findall(r"""querySelector\(['"]#([\w-]+)['"]""", source))
        by_method = {"grant": {"ask-step", "grant-step", "tag", "command", "request-state", "access-form",
                               "access-code", "request-access", "start-over", "access"},
                     "key": {"login", "with-key", "with-device", "enroll", "what", "code-step", "code",
                             "touch-step", "create-step"}}
        by_method["both"] = by_method["grant"] | by_method["key"]
        # login.js has the key's ids in it even when the key is off, behind `if ($('login'))`.
        absent = by_method["key"] if login == "grant" else set()
        assert used - absent <= page.ids
        assert {"message"} | by_method[login] <= page.ids

    asyncio.run(go())


def test_what_answers_without_a_session(rig):  # noqa: F811
    async def go():
        async with rig() as r:
            for target, kind in zip(THEME, ("text/css", "javascript")):
                status, headers, body = await r.get(target)
                assert status == 200 and kind in headers["content-type"], target
                assert body == text("static" + target).encode()
                assert headers["content-security-policy"] == CSP and "cache-control" not in headers
                local = await r.raw(r.local, f"Host: localhost:{r.local}", target=target)
                assert local[0] == 200 and local[2] == body
            status, headers, _ = await r.get("/theme/font")
            assert status == 404 and headers["cache-control"] == "no-store"
            assert (await r.raw(r.local, f"Host: localhost:{r.local}", target="/theme/font"))[0] == 404
            for target in ("/theme", "/theme/", "/theme/other.css", "/theme/theme.css/x", "/theme/../theme/x",
                           "/theme/font.ttf", "/theme/%2e%2e/page/page.js", "/theme/..%2ftemplates/login.html",
                           "/login/static/../x", "/login/static/theme.css/..%2f..%2fserve.py"):
                status, _, body = await r.raw(r.gated, f"Host: {SITE.host}", target=target)
                assert status in (401, 404) and b"{" not in body, target
                if not target.startswith("/login/static/"):
                    assert status == 401, target
            assert (await r.get("/"))[0] == 303 and (await r.get("/page/page.css"))[0] == 401
            assert (await r.post("/theme/theme.css"))[0] == 401
            token = r.login()
            assert (await r.get("/", token))[0] == 200

    asyncio.run(go())


@pytest.mark.parametrize("suffix,kind", [(".ttf", "font/ttf"), (".OTF", "font/otf"), (".woff2", "font/woff2")])
def test_a_configured_font_is_served(rig, tmp_path, suffix, kind):  # noqa: F811
    file = tmp_path / f"face{suffix}"
    file.write_bytes(b"\0\1\0\0font")

    async def go():
        async with rig(font=serve.load_font(str(file))) as r:
            for answer in (await r.get("/theme/font"),
                           await r.raw(r.local, f"Host: localhost:{r.local}", target="/theme/font")):
                status, headers, body = answer
                assert (status, headers["content-type"], body) == (200, kind, b"\0\1\0\0font")
                assert headers["cache-control"] == serve.FONT_CACHE

    asyncio.run(go())


def test_what_is_no_font(tmp_path, monkeypatch):
    (tmp_path / "dir.ttf").mkdir()
    (tmp_path / "big.ttf").write_bytes(b"x" * (serve.MAX_FONT_BYTES + 1))
    (tmp_path / "full.ttf").write_bytes(b"x" * serve.MAX_FONT_BYTES)
    (tmp_path / "secret.txt").write_text("x")
    assert len(serve.load_font(str(tmp_path / "full.ttf")).data) == serve.MAX_FONT_BYTES
    path_file = tmp_path / "site.yaml"
    monkeypatch.setattr(sitefile, "site_path", lambda: path_file)
    assert cli._font(serve) == (None, None)  # unset: nothing to say
    for name, why in (("big.ttf", "larger than 4 MB"), ("dir.ttf", "not a regular file"),
                      ("secret.txt", "not a .ttf, .otf, .woff2 file"), ("gone.ttf", "no such file")):
        path_file.write_text(f"webui:\n  font_file: {tmp_path / name}\n")
        font, line = cli._font(serve)
        assert font is None and line == f"the page font (webui.font_file) is not served: {why}"
    monkeypatch.setenv("HOME", str(tmp_path))
    path_file.write_text("webui:\n  font_file: ~/full.ttf\n")
    font, line = cli._font(serve)
    assert font.content_type == "font/ttf" and line is None


def test_the_start_says_once_why_the_font_is_not_served(served, tmp_path, monkeypatch):  # noqa: F811
    path_file = tmp_path / "site.yaml"
    monkeypatch.setattr(sitefile, "site_path", lambda: path_file)
    path_file.write_text(f"webui:\n  font_file: {tmp_path}/gone.ttf\n")
    result = CliRunner().invoke(main, ["webui"], catch_exceptions=False)
    assert result.output.count("the page font (webui.font_file) is not served: no such file") == 1
    assert "font" not in served[0].kwargs
    (tmp_path / "gone.ttf").write_bytes(b"x")
    result = CliRunner().invoke(main, ["webui"], catch_exceptions=False)
    assert "page font" not in result.output and served[1].kwargs["font"] == serve.Font(b"x", "font/ttf")


def test_the_site_file_key(tmp_path, monkeypatch):
    path_file = tmp_path / "site.yaml"
    monkeypatch.setattr(sitefile, "site_path", lambda: path_file)
    path_file.write_text("webui:\n  font_file: ~/fonts/Face.ttf\n")
    assert sitefile.read_site().webui.font_file == "~/fonts/Face.ttf"
    shown = CliRunner().invoke(main, ["site"]).output
    assert "idle unload not set, font Face.ttf" in shown and "fonts/" not in shown.split("web UI")[1]
    for bad in ("7", "[a]", "true", "fonts/Face.ttf", "''"):
        path_file.write_text(f"webui:\n  font_file: {bad}\n")
        with pytest.raises(sitefile.SiteConfigError, match="webui.font_file"):
            sitefile.read_site()


def test_the_theme_files_are_in_the_package():
    for name in ("static/theme/theme.css", "static/theme/theme.js"):
        assert PACKAGE.joinpath(name).is_file(), name
    assert not list((SRC / "luxe" / "webui").rglob("*.ttf"))
