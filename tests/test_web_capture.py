"""`web_capture`: read a page through the operator's own capture command.

Hermetic: the command is a small script in a temp dir; no network.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from luxe import sitefile
from luxe.chat import repl
from luxe.chat import slots as slots_mod
from luxe.chat import turn as turn_mod
from luxe.chat.session import ChatSession
from luxe.config import CaptureConfig, PipelineConfig, RoleConfig
from luxe.memory import session as session_store
from luxe.web.extract import to_markdown
from luxe.web.fetch import FetchResult
from luxe.web.tools import make_web_capture_tool

pytestmark = pytest.mark.usefixtures("stub_public_dns")
URL = "https://example.com/page"


@pytest.fixture()
def grab(tmp_path, monkeypatch):
    """A fake `pagegrab` on PATH. `grab(body)` sets what it does (`out` is a
    fresh output directory) and returns the tool fn."""
    bin_dir, out, log = tmp_path / "bin", tmp_path / "out", tmp_path / "log.json"
    bin_dir.mkdir()
    out.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    monkeypatch.delenv("LUXE_WEB_ALLOW_PRIVATE", raising=False)

    def make(body: str, cancel=None, **over):
        script = bin_dir / "pagegrab"
        script.write_text(
            f"#!{sys.executable}\nimport json, os, sys, time\n"
            f"json.dump({{'argv': sys.argv[1:], 'env': dict(os.environ)}}, "
            f"open({str(log)!r}, 'w'))\nout = {str(out)!r}\n{body}\n")
        script.chmod(0o755)
        cfg = CaptureConfig(command=["pagegrab", "{url}", "--headless"], **over)
        return make_web_capture_tool(cfg, cancel=cancel)[1]

    make.out, make.ran = out, log.exists
    make.seen = lambda: json.loads(log.read_text())
    return make


_WRITE_DIR = "open(out + '/page.md', 'w').write('# Title\\nbody text')\nprint(out)"


def test_a_directory_result_reads_the_text_file(grab):
    out, err = grab(_WRITE_DIR + "\nprint('second line is ignored')")({"url": URL})
    assert err is None, err
    assert out.startswith("# Title\nbody text")
    assert str(grab.out) in out.splitlines()[-1]
    assert grab.seen()["argv"] == [URL, "--headless"]


def test_a_file_result_is_read_itself(grab):
    out, err = grab("p = out + '/other.txt'\nopen(p, 'w').write('hello')\n"
                    "print(p)")({"url": URL})
    assert err is None and out.startswith("hello")
    assert str(grab.out / "other.txt") in out.splitlines()[-1]


def test_another_text_file_name(grab):
    fn = grab("open(out + '/text.txt', 'w').write('hi')\nprint(out)",
              text_file="text.txt")
    assert fn({"url": URL})[0].startswith("hi")


def test_a_blocked_page_reports_the_exit_code_and_last_lines(grab):
    out, err = grab("print('x' * 5000, file=sys.stderr)\n"
                    "print('blocked by a bot wall', file=sys.stderr)\n"
                    "sys.exit(7)")({"url": URL})
    assert out == "" and "exit code 7" in err and "bot wall" in err
    assert len(err) < 2_500


@pytest.mark.parametrize("body, says", [
    ("print(out)", "page.md"),                             # no text file
    ("pass", "no path"),
    ("print()\nprint(out)", "no path"),                    # FIRST line counts
    ("print(out + '/gone')", "does not exist"),
    ("os.mkdir(out + '/page.md')\nprint(out)", "regular file"),
    ("os.mkfifo(out + '/page.md')\nprint(out)", "regular file"),
    ("os.symlink('/etc/hosts', out + '/page.md')\nprint(out)", "outside"),
    ("os.symlink('/etc/hosts', out + '/f')\nprint(out + '/f')", "symlink"),
    ("open(out + '/page.md', 'w').close()\nprint(out)", "empty"),
])
def test_a_result_that_cannot_be_trusted_is_an_error(grab, body, says):
    out, err = grab(body)({"url": URL})
    assert out == "" and says in err


@pytest.mark.parametrize("url", ["http://127.0.0.1:8000/", "http://100.64.0.5/",
                                 "file:///etc/hosts", "--help x", ""])
def test_a_refused_url_never_reaches_the_program(grab, url):
    out, err = grab(_WRITE_DIR)({"url": url})
    assert out == "" and err
    assert not grab.ran()


def test_the_child_does_not_see_secrets(grab, monkeypatch):
    monkeypatch.setenv("FAKE_TEST_TOKEN", "made-up-value")
    assert grab(_WRITE_DIR)({"url": URL})[1] is None
    assert "FAKE_TEST_TOKEN" not in grab.seen()["env"]


@pytest.mark.parametrize("given, kept", [(None, 20_000), (3_000, 3_000),
                                         (-1, 1_000), (10**9, 50_000)])
def test_the_text_is_clamped(grab, given, kept):
    fn = grab("open(out + '/page.md', 'w').write('z' * 400000)\nprint(out)")
    out, err = fn({"url": URL, "max_chars": given})
    assert err is None and out.splitlines()[0] == "z" * kept
    assert "truncated" in out and str(grab.out) in out.splitlines()[-1]


def test_time_limit_and_cancel(grab):
    out, err = grab("time.sleep(60)", timeout_s=0.5)({"url": URL})
    assert out == "" and "timed out" in err
    cancel = SimpleNamespace(requested=False)
    threading.Timer(0.4, lambda: setattr(cancel, "requested", True)).start()
    started = time.monotonic()
    out, err = grab("time.sleep(60)", cancel=cancel)({"url": URL})
    assert out == "" and "cancelled" in err and time.monotonic() - started < 20


# --- the web_fetch note ------------------------------------------------------

def _shell_page():
    return FetchResult(url=URL, status=200, content_type="text/html",
                       text="<html><script>app()</script></html>")


def test_the_fetch_note_names_web_capture_only_when_it_is_offered(grab, monkeypatch):
    from luxe.web.tools import web_tools
    monkeypatch.setattr("luxe.web.fetch.fetch_url", lambda url: _shell_page())
    plain = web_tools()[1]["web_fetch"]({"url": URL})[0]
    assert plain == to_markdown(_shell_page())
    assert "render=true" in plain and "web_capture" not in plain

    grab(_WRITE_DIR)
    defs, fns = web_tools(capture=CaptureConfig(command=["pagegrab", "{url}"]))
    assert "web_capture" in {d.name for d in defs}
    hinted = fns["web_fetch"]({"url": URL})[0]
    assert "render=true" in hinted and "web_capture" in hinted


# --- the site file -----------------------------------------------------------

@pytest.fixture()
def site(tmp_path):
    def read(text):
        p = tmp_path / "site.yaml"
        p.write_text(text)
        return sitefile.read_site(p)
    return read


def test_site_sections_reach_the_config(site):
    s = site('download_dir: ~/Saved\ncapture:\n  command: ["pagegrab", "{url}"]\n')
    cfg = PipelineConfig()
    sitefile.merge(cfg, s)
    assert cfg.download_dir == "~/Saved"
    assert cfg.capture == CaptureConfig(command=["pagegrab", "{url}"])
    assert cfg.capture.text_file == "page.md" and cfg.capture.timeout_s == 180


def test_without_them_the_config_is_unchanged(site):
    cfg = PipelineConfig()
    sitefile.merge(cfg, site("hosts: {bighost: big}\ncapture:\n"))
    assert cfg.capture is None
    assert cfg.download_dir == PipelineConfig().download_dir


def test_a_public_config_cannot_name_a_capture_command():
    cfg = PipelineConfig.model_validate(
        {"capture": {"command": ["pagegrab", "{url}"]}})
    assert cfg.capture is None


@pytest.mark.parametrize("text, says", [
    ("capture: pagegrab\n", "mapping"),
    ("capture: {}\n", "command"),
    ("capture: {command: pagegrab}\n", "command"),
    ("capture: {command: []}\n", "command"),
    ("capture: {command: [pagegrab, 3, '{url}']}\n", "command"),
    ("capture: {command: [pagegrab]}\n", "{url}"),
    ("capture: {command: [pagegrab, '{url}', '{url}']}\n", "{url}"),
    ("capture: {command: [pagegrab, '--url={url}']}\n", "{url}"),
    ("capture: {command: ['{url}', x]}\n", "program"),
    ("capture: {command: ['', '{url}']}\n", "program"),
    ("capture: {command: [pagegrab, '{url}'], timeout: 5}\n", "timeout"),
    ("capture: {command: [pagegrab, '{url}'], timeout_s: 0}\n", "timeout_s"),
    ("capture: {command: [pagegrab, '{url}'], text_file: ../x}\n", "text_file"),
    ("capture: {command: [pagegrab, '{url}'], text_file: /etc/hosts}\n", "text_file"),
    ("capture: {command: [pagegrab, '{url}'], text_file: ''}\n", "text_file"),
    ("download_dir: [a]\n", "download_dir"),
    ("download_dir: some/dir\n", "download_dir"),
])
def test_a_bad_section_is_named(site, text, says):
    with pytest.raises(sitefile.SiteConfigError) as e:
        site(text)
    assert "site.yaml" in str(e.value) and says in str(e.value)


def test_luxe_site_shows_the_program_name_only():
    from click.testing import CliRunner

    from luxe.cli import main
    p = sitefile.site_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    res = CliRunner().invoke(main, ["site"])
    assert res.exit_code == 0 and "capture   none" in res.output
    p.write_text('download_dir: /srv/saved\ncapture:\n'
                 '  command: ["/opt/private/pagegrab", "{url}", "--flag-x"]\n')
    res = CliRunner().invoke(main, ["site"])
    assert res.exit_code == 0, res.output
    assert "capture   pagegrab" in res.output and "/srv/saved" in res.output
    assert "/opt/private" not in res.output and "--flag-x" not in res.output


# --- who is offered it -------------------------------------------------------

class _FakeBackend:
    def __init__(self, base_url="", model="", timeout_s=600.0, api_key=""):
        self.base_url, self.model = base_url, model
        self.timeout_s, self.api_key = timeout_s, api_key

    def unload_all_loaded(self, *, except_for=None):
        return {}

    def thermal_guard(self, *a, **k):
        return True


@pytest.mark.parametrize("web, program, mcp_only, offered", [
    (True, "pagegrab", False, True),
    (False, "pagegrab", False, False),
    (True, "not-installed", False, False),
    (True, None, False, False),
    (True, "pagegrab", True, False),
])
def test_offered_in_prepare_turn(grab, monkeypatch, tmp_path, web, program,
                                 mcp_only, offered):
    grab(_WRITE_DIR)
    monkeypatch.setattr(slots_mod, "Backend", _FakeBackend)
    seen: dict = {}
    monkeypatch.setattr(turn_mod, "run_single", lambda *a, **k: seen.update(k))
    cfg = PipelineConfig(models={"monolith": "Champ"},
                         roles={"monolith": RoleConfig(model_key="monolith")})
    if program:
        cfg.apply_site({}, {}, capture=CaptureConfig(command=[program, "{url}"]))
    session = ChatSession(repo_path=str(tmp_path), web_enabled=web,
                          mcp_only=mcp_only)
    session.session_id = session_store.new_session(
        repo_path=str(tmp_path), project_hash="h", slot_models={}).session_id
    repl.prepare_turn("hi", session, slots_mod.SlotManager(cfg), cfg, frozenset(),
                      lambda m: "review").call(lambda tc: None, None, None)
    names = {d.name for d in seen["extra_tool_defs"]}
    assert ("web_capture" in names) is offered
    assert ("web_capture" in seen["extra_tool_fns"]) is offered
