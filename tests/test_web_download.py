"""`web_download`: one video (yt-dlp) or one file, into a fixed folder.

Hermetic: yt-dlp is a small script on a temp PATH that records what it was
given, names are answered by a stubbed `socket.getaddrinfo`, and the only
sockets opened go to a local server on 127.0.0.1.
"""

from __future__ import annotations

import hashlib
import http.server
import ipaddress
import json
import os
import socket
import sys
import threading
import time
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace

import pytest

from luxe.chat import repl
from luxe.chat import slots as slots_mod
from luxe.chat import turn as turn_mod
from luxe.chat.session import ChatSession
from luxe.config import PipelineConfig, RoleConfig
from luxe.memory import session as session_store
from luxe.web import download as dl
from luxe.web import fetch as fetch_mod
from luxe.web.tools import (DOWNLOADS_PER_SESSION, make_web_download_stub,
                            make_web_download_tool)

_REAL_GAI = socket.getaddrinfo
GB = 1_000_000_000


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    """Name -> address; any other name is public."""
    answers: dict[str, str] = {}

    def gai(host, port, *a, **k):
        try:
            ipaddress.ip_address(str(host))
            return _REAL_GAI(host, port, *a, **k)
        except ValueError:
            ip = answers.get(str(host), "93.184.216.34")
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                     "", (ip, int(port or 80)))]

    monkeypatch.setattr(socket, "getaddrinfo", gai)
    monkeypatch.delenv("LUXE_WEB_ALLOW_PRIVATE", raising=False)
    monkeypatch.delenv("LUXE_WEB_ALLOWLIST", raising=False)
    return answers


@pytest.fixture()
def folder(tmp_path):
    return tmp_path / "downloads"          # not created: first use does that


def _cfg(folder, **over):
    return PipelineConfig(
        models={"monolith": "Champ"},
        roles={"monolith": RoleConfig(model_key="monolith")},
        download_dir=str(folder), **over)


@pytest.fixture()
def tool(folder):
    def make(session=None, cancel=None, **over):
        return make_web_download_tool(_cfg(folder, **over), session=session,
                                      cancel=cancel)[1]
    return make


def _left(folder) -> list[str]:
    return sorted(os.listdir(folder)) if folder.exists() else []


# --- video -------------------------------------------------------------------

@pytest.fixture()
def ytdlp(tmp_path, monkeypatch, folder):
    """A fake yt-dlp, first on PATH. `behave(body)` replaces what it does
    after recording its argv, environment and working directory."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "ytdlp.json"
    script = bin_dir / "yt-dlp"

    def behave(body: str):
        script.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys, time\n"
            f"json.dump({{'argv': sys.argv[1:], 'env': dict(os.environ)}}, "
            f"open({str(log)!r}, 'w'))\n"
            f"folder = {str(folder)!r}\n{body}\n")
        script.chmod(0o755)

    behave("p = os.path.join(folder, 'A_title-abc.mp4')\n"
           "open(p, 'w').write('video')\nprint(p)")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    return SimpleNamespace(
        behave=behave, ran=log.exists, script=script,
        seen=lambda: json.loads(log.read_text()))


def _expected_argv(folder, url, fmt=()):
    return ["--ignore-config", "--no-plugin-dirs", "--no-remote-components",
            "--no-cookies", "--no-cookies-from-browser", "--no-exec",
            "--no-playlist", "--playlist-items", "1",
            "--match-filters", "!is_live",
            "--restrict-filenames", "--no-overwrites", "--no-progress",
            "--paths", f"home:{folder}",
            "--output", "%(title).100B-%(id).60B.%(ext)s",
            "--print", "after_move:filepath", *fmt, "--", url]


@pytest.mark.parametrize("quality, fmt", [
    (None, ()),
    ("best", ()),
    # A preference, not a filter: a site that lists no height still downloads.
    ("1080p", ("--format-sort", "res:1080")),
    # Best audio-only stream, else the best file that has sound.
    ("audio", ("--format", "ba/b")),
])
def test_video_argv_is_fixed_and_the_url_comes_last(tool, ytdlp, folder,
                                                    quality, fmt):
    args = {"url": "https://example.com/watch?v=1", "kind": "video"}
    if quality:
        args["quality"] = quality
    out, err = tool()(args)
    assert err is None, err
    assert str(folder / "A_title-abc.mp4") in out
    assert ytdlp.seen()["argv"] == _expected_argv(
        folder, "https://example.com/watch?v=1", fmt)


@pytest.mark.parametrize("url", ["--exec=touch x", "-o/tmp/x", "ytsearch:cats",
                                 "https://example.com/a --exec x"])
def test_model_text_cannot_become_an_option(tool, ytdlp, url):
    out, err = tool()({"url": url, "kind": "video"})
    assert out == "" and err
    assert not ytdlp.ran()


@pytest.mark.parametrize("args, says", [
    ({"quality": "--exec=x"}, "quality"),
    ({"kind": "playlist"}, "kind"),
    ({"kind": ""}, "kind"),
    ({"url": ""}, "url"),
])
def test_bad_arguments_are_refused_before_anything_runs(tool, ytdlp, args, says):
    out, err = tool()({"url": "https://example.com/v", "kind": "video", **args})
    assert out == "" and says in err
    assert not ytdlp.ran()


def test_the_child_does_not_see_secrets(tool, ytdlp, monkeypatch):
    monkeypatch.setenv("FAKE_TEST_TOKEN", "made-up-value")
    monkeypatch.setenv("FAKE_PLAIN_SETTING", "kept")
    assert tool()({"url": "https://example.com/v", "kind": "video"})[1] is None
    env = ytdlp.seen()["env"]
    assert "FAKE_TEST_TOKEN" not in env and env["FAKE_PLAIN_SETTING"] == "kept"


def test_a_missing_ytdlp_names_the_install(tool, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    out, err = tool()({"url": "https://example.com/v", "kind": "video"})
    assert out == "" and "brew install yt-dlp" in err


def test_a_failing_ytdlp_reports_its_last_lines(tool, ytdlp):
    ytdlp.behave("print('noise\\n' * 500, file=sys.stderr)\n"
                 "print('ERROR: Unsupported URL', file=sys.stderr)\nsys.exit(1)")
    out, err = tool()({"url": "https://example.com/v", "kind": "video"})
    assert out == "" and "exit code 1" in err and "Unsupported URL" in err
    assert len(err) < 2_500


@pytest.mark.parametrize("body", [
    "pass",                                              # printed nothing
    "print('/etc/hosts')",                               # outside the folder
    "print(os.path.join(folder, 'never-written.mp4'))",
])
def test_success_is_only_claimed_for_a_file_in_the_folder(tool, ytdlp, body):
    ytdlp.behave(body)
    out, err = tool()({"url": "https://example.com/v", "kind": "video"})
    assert out == "" and "no file" in err


def test_a_cancelled_video_stops_the_child(tool, ytdlp):
    ytdlp.behave("time.sleep(60)")
    cancel = SimpleNamespace(requested=False)
    threading.Timer(0.5, lambda: setattr(cancel, "requested", True)).start()
    started = time.monotonic()
    out, err = tool(cancel=cancel)({"url": "https://example.com/v",
                                    "kind": "video"})
    assert out == "" and "cancelled" in err
    assert time.monotonic() - started < 20


def test_a_video_over_the_time_limit_is_stopped(tool, ytdlp):
    ytdlp.behave("time.sleep(60)")
    out, err = tool(download_timeout_s=0.5)(
        {"url": "https://example.com/v", "kind": "video"})
    assert out == "" and "timed out" in err


_Usage = namedtuple("_Usage", "total used free")


def test_video_needs_two_gb_free(tool, ytdlp, monkeypatch):
    monkeypatch.setattr(dl.shutil, "disk_usage",
                        lambda p: _Usage(100 * GB, 99 * GB, GB))
    out, err = tool()({"url": "https://example.com/v", "kind": "video"})
    assert out == "" and "free" in err
    assert not ytdlp.ran()


# --- the egress guard, both kinds --------------------------------------------

@pytest.mark.parametrize("kind", ["video", "file"])
@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8000/v1/models",
    "http://100.64.0.5/mcp",
    "http://bighost/x",                  # a name that resolves to the tailnet
    "http://0177.0.0.1/",
    "http://user@example.com/",
    "http://127.0.0.1\\@example.com/",
    "file:///etc/hosts",
    "ftp://example.com/x",
    "data:text/plain,x",
])
def test_non_public_and_odd_urls_are_refused(tool, ytdlp, dns, folder, kind, url):
    dns["bighost"] = "100.64.0.5"
    out, err = tool()({"url": url, "kind": kind})
    assert out == "" and ("refused" in err or "unparseable" in err)
    assert not ytdlp.ran() and _left(folder) == []


# --- file --------------------------------------------------------------------

BODY = b"0123456789" * 1000


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        route, _, query = self.path.partition("?")
        if route == "/to-private":
            return self._head(302, Location="http://internal.test/secret")
        if route == "/to-file":
            return self._head(302, Location="/real.bin")
        if route == "/missing":
            return self._head(404, **{"Content-Length": "0"})
        headers = {"Content-Type": "application/x-test"}
        if route != "/no-length":
            headers["Content-Length"] = str(len(BODY) * (2 if route == "/cut" else 1))
        if route == "/named":
            headers["Content-Disposition"] = query.replace("+", " ")
        self._head(200, **headers)
        self.wfile.write(BODY)

    def _head(self, status, **headers):
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()

    def log_message(self, *a):
        pass


@pytest.fixture()
def base(serve_http, dns, monkeypatch):
    """http://files.test:<port>, served from 127.0.0.1 and counted as public."""
    real = fetch_mod._is_public_ip
    monkeypatch.setattr(fetch_mod, "_is_public_ip",
                        lambda ip: ip == "127.0.0.1" or real(ip))
    dns["files.test"] = "127.0.0.1"
    dns["internal.test"] = "100.64.0.5"
    srv = serve_http(http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler))
    return f"http://files.test:{srv.server_address[1]}"


def test_file_is_saved_and_described(tool, base, folder):
    out, err = tool()({"url": f"{base}/real.bin", "kind": "file"})
    assert err is None, err
    assert (folder / "real.bin").read_bytes() == BODY
    assert _left(folder) == ["real.bin"]
    for want in (str(folder / "real.bin"), "10,000 bytes", "application/x-test",
                 hashlib.sha256(BODY).hexdigest()):
        assert want in out


def test_a_public_redirect_is_followed_and_names_the_file(tool, base, folder):
    assert tool()({"url": f"{base}/to-file", "kind": "file"})[1] is None
    assert _left(folder) == ["real.bin"]


def test_a_redirect_to_a_private_address_is_refused(tool, base, folder):
    out, err = tool()({"url": f"{base}/to-private", "kind": "file"})
    assert out == "" and "internal.test" in err and "non-public" in err
    assert _left(folder) == []


def test_an_http_error_saves_nothing(tool, base, folder):
    out, err = tool()({"url": f"{base}/missing", "kind": "file"})
    assert out == "" and "404" in err and _left(folder) == []


def test_a_declared_size_over_the_cap_is_refused(tool, base, folder, monkeypatch):
    monkeypatch.setattr(dl, "_MB", 1_000)
    opened = []
    monkeypatch.setattr(dl, "_open_part", lambda *a: opened.append(a))
    out, err = tool(download_max_mb=9)({"url": f"{base}/real.bin", "kind": "file"})
    assert out == "" and "download_max_mb" in err
    assert not opened and _left(folder) == []


def test_an_undeclared_size_is_capped_while_streaming(tool, base, folder,
                                                      monkeypatch):
    monkeypatch.setattr(dl, "_MB", 1_000)
    out, err = tool(download_max_mb=9)({"url": f"{base}/no-length", "kind": "file"})
    assert out == "" and "download_max_mb" in err
    assert _left(folder) == []


def test_an_incomplete_body_leaves_nothing(tool, base, folder):
    out, err = tool()({"url": f"{base}/cut", "kind": "file"})
    assert out == "" and err and _left(folder) == []


def test_a_cancelled_file_leaves_nothing(tool, base, folder):
    out, err = tool(cancel=SimpleNamespace(requested=True))(
        {"url": f"{base}/real.bin", "kind": "file"})
    assert out == "" and "cancelled" in err and _left(folder) == []


def test_file_needs_its_declared_size_free(tool, base, folder, monkeypatch):
    monkeypatch.setattr(dl.shutil, "disk_usage",
                        lambda p: _Usage(GB, GB, len(BODY) - 1))
    out, err = tool()({"url": f"{base}/real.bin", "kind": "file"})
    assert out == "" and "free" in err and _left(folder) == []


def test_collisions_get_a_suffix_and_never_overwrite(tool, base, folder):
    folder.mkdir()
    (folder / "real.bin").write_text("mine")
    (folder / "real (2).bin").symlink_to(folder / "nowhere")     # dangling
    out, err = tool()({"url": f"{base}/real.bin", "kind": "file"})
    assert err is None and str(folder / "real (3).bin") in out
    assert (folder / "real.bin").read_text() == "mine"
    assert not (folder / "nowhere").exists()


def test_content_disposition_names_the_file_inside_the_folder(tool, base, folder):
    url = f"{base}/named?attachment;+filename=%22..%2f..%2fx%22"
    assert tool()({"url": url, "kind": "file"})[1] is None
    url = f'{base}/named?attachment;+filename="../../up.sh"'
    assert tool()({"url": url.replace('"', "%22"), "kind": "file"})[1] is None
    assert all("/" not in n and not n.startswith(".") for n in _left(folder))
    assert sorted(p.name for p in folder.parent.iterdir()) == ["downloads"]


@pytest.mark.parametrize("disposition, url, want", [
    ('attachment; filename="report.pdf"', "https://example.com/x", "report.pdf"),
    ('attachment; filename="../../etc/passwd"', "https://example.com/x", "passwd"),
    ('attachment; filename="..\\\\..\\\\evil.exe"', "https://example.com/x",
     "evil.exe"),
    ("attachment; filename*=UTF-8''na%C3%AFve.txt", "https://example.com/x",
     "na\u00efve.txt"),
    ('attachment; filename=".bashrc"', "https://example.com/x", "bashrc"),
    ('attachment; filename=".."', "https://example.com/x", "x"),
    ("", "https://example.com/a/b%20c.zip?q=1", "b c.zip"),
    ("", "https://example.com/a/..%2f..%2f.ssh%2fconfig", "config"),
    ("", "https://example.com/a%00b%1b%0d.txt", "ab.txt"),
    ("", "https://example.com/gpj%E2%80%AE.exe", "gpj.exe"),    # bidi override
    ("", "https://example.com/", "download"),
])
def test_file_names_are_sanitised(disposition, url, want):
    assert dl.file_name(disposition, url) == want


def test_long_names_are_cut_and_keep_their_extension(folder):
    name = dl.file_name("", f"https://example.com/{'a' * 500}.pdf")
    assert len(name) == 120 and name.endswith(".pdf")
    wide = dl.file_name("", "https://example.com/" + "%F0%9F%8E%AC" * 300 + ".mp4")
    assert len(wide) <= 120 and wide.endswith(".mp4")
    assert len(f"{dl._numbered(wide, 1000)}.part".encode()) <= 255
    assert len(dl._numbered(name, 12)) <= 120


# --- limits and the folder ---------------------------------------------------

def test_a_session_gets_a_fixed_number_of_downloads(tool, ytdlp):
    session = ChatSession(repo_path="", project_hash="")
    args = {"url": "https://example.com/v", "kind": "video"}
    assert tool(session)(args)[1] is None
    assert session.downloads == 1
    session.downloads = DOWNLOADS_PER_SESSION
    out, err = tool(session)(args)              # a new turn, the same session
    assert out == "" and str(DOWNLOADS_PER_SESSION) in err


def test_a_refused_url_does_not_use_up_a_download(tool, ytdlp):
    session = ChatSession(repo_path="", project_hash="")
    tool(session)({"url": "http://127.0.0.1/", "kind": "file"})
    assert session.downloads == 0


def test_the_folder_expands_home_and_must_be_absolute(ytdlp, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "me"))
    assert dl.download_folder("~/Saved") == tmp_path / "me" / "Saved"
    assert (tmp_path / "me" / "Saved").is_dir()
    for bad in ("", "relative/dir"):
        with pytest.raises(fetch_mod.WebError, match="download_dir"):
            dl.download_folder(bad)


def test_config_defaults_and_the_shipped_chat_config():
    from luxe.config import load_config
    shipped = load_config(Path(__file__).parents[1] / "configs" / "chat.yaml")
    for cfg in (PipelineConfig(), shipped):
        assert cfg.download_dir == "~/Downloads/luxe-downloads"
        assert cfg.download_timeout_s == 7200
        assert cfg.download_max_mb == 2048


# --- who is offered it -------------------------------------------------------

class _FakeBackend:
    def __init__(self, base_url="", model="", timeout_s=600.0, api_key=""):
        self.base_url, self.model = base_url, model
        self.timeout_s, self.api_key = timeout_s, api_key

    def unload_all_loaded(self, *, except_for=None):
        return {}

    def thermal_guard(self, *a, **k):
        return True


@pytest.fixture()
def surface(monkeypatch, tmp_path, folder):
    """`surface(web=…, write=…)` -> (offered names, fns) of one chat turn."""
    monkeypatch.setattr(slots_mod, "Backend", _FakeBackend)
    seen: dict = {}
    monkeypatch.setattr(turn_mod, "run_single",
                        lambda *a, **k: seen.update(k))

    def build(*, plan_mode=False, **flags):
        cfg = _cfg(folder)
        session = ChatSession(repo_path=str(tmp_path), **flags)
        session.session_id = session_store.new_session(
            repo_path=str(tmp_path), project_hash="h", slot_models={}).session_id
        prep = repl.prepare_turn("hi", session, slots_mod.SlotManager(cfg), cfg,
                                 frozenset(), lambda m: "review",
                                 plan_mode=plan_mode)
        prep.call(lambda tc: None, None, None)
        return {d.name for d in seen["extra_tool_defs"]}, seen["extra_tool_fns"]
    return build


def test_offered_only_with_web_and_write(surface):
    names, fns = surface(web_enabled=True, write_enabled=True)
    assert "web_download" in names and "web_download" in fns


def test_web_without_write_explains_itself(surface):
    names, fns = surface(web_enabled=True)
    assert "web_fetch" in names and "web_download" not in names
    out, err = fns["web_download"]({"url": "https://example.com/v", "kind": "video"})
    assert out == "" and "/write" in err and "DISABLED" in err


def test_a_plan_draft_is_not_offered_downloads(surface):
    names, fns = surface(web_enabled=True, write_enabled=True, plan_mode=True)
    assert "web_download" not in names
    assert fns["web_download"] is not None
    assert fns["web_download"]({})[1] == make_web_download_stub()({})[1]


@pytest.mark.parametrize("flags", [
    {"write_enabled": True},                                          # no /web
    {"web_enabled": True, "write_enabled": True, "mcp_only": True},
])
def test_absent_without_web_and_in_mcp_only(surface, flags):
    names, fns = surface(**flags)
    assert "web_download" not in names and "web_download" not in fns


def test_not_part_of_the_benchmark_surface():
    from luxe.agents.single import _build_full_tool_surface
    from luxe.tools import fs, shell
    assert "web_download" not in {**fs.READ_ONLY_FNS, **fs.MUTATION_FNS, **shell.TOOL_FNS}
    defs, fns = _build_full_tool_surface(frozenset({"python"}), None, "implement")
    assert not {"web_download", "web_capture"} & ({d.name for d in defs} | set(fns))


def test_the_description_carries_the_usage_rules(folder):
    text = make_web_download_tool(_cfg(folder))[0].description
    for want in ("asked", "own initiative", "tool result", "One item per call",
                 "where it was saved"):
        assert want in text


def test_help_and_tools_listing_name_it(surface, folder):
    import io

    from rich.console import Console

    from luxe.chat import cmd_diag, commands
    row = next(r for r in commands._HELP_ROWS if r[0] == "/web")
    assert "web_download" in row[2] and "/write" in row[2]

    surface()                           # installs the fake backend
    for flags, want in (({"web_enabled": True}, "also needs /write"),
                        ({"web_enabled": True, "write_enabled": True}, "web + write on")):
        buf = io.StringIO()
        ctx = commands.CommandContext(
            console=Console(file=buf, width=200),
            session=ChatSession(repo_path="", **flags),
            slots=slots_mod.SlotManager(_cfg(folder)))
        cmd_diag._native_tools(ctx)
        line = next(x for x in buf.getvalue().splitlines() if "web_download" in x)
        assert want in line


@pytest.mark.parametrize("write, want", [(False, "also needs /write"),
                                         (True, "web_download available")])
def test_the_web_toggle_reports_it(surface, folder, write, want):
    import io

    from rich.console import Console

    from luxe.chat import cmd_toggles, commands
    surface()                           # installs the fake backend
    buf = io.StringIO()
    cmd_toggles._web_mode("", commands.CommandContext(
        console=Console(file=buf, width=200),
        session=ChatSession(repo_path="", write_enabled=write),
        slots=slots_mod.SlotManager(_cfg(folder))))
    assert want in buf.getvalue()
