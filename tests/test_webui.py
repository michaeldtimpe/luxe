"""`luxe webui`: the TUI in a browser, loopback only."""

from __future__ import annotations

import asyncio
import shlex
import subprocess
import sys

import pytest
from click.testing import CliRunner

pytest.importorskip("textual_serve")

import textual_serve.server  # noqa: E402

from luxe.cli import main  # noqa: E402
from luxe.cli.webui import (  # noqa: E402
    DEFAULT_GATED_PORT,
    DEFAULT_PORT,
    WITHOUT_GUEST,
    _guard_origin,
)
from luxe.webui import serve  # noqa: E402


THEME = ("--theme", "monokai")     # what a browser session starts with


@pytest.fixture(autouse=True)
def _no_theme_env(monkeypatch):
    monkeypatch.delenv("LUXE_THEME", raising=False)


@pytest.fixture
def served(monkeypatch):
    """Replace the servers; returns what was constructed."""
    made: list = []

    class FakeWebUI:
        def __init__(self, **kwargs):
            self.kwargs, self.command = kwargs, kwargs["local_command"]
            made.append(self)

        def bind(self):
            pass

        run = bind

    monkeypatch.setattr(serve, "WebUI", FakeWebUI)
    return made


def _run(*args):
    return CliRunner().invoke(main, ["webui", *args], catch_exceptions=False)


def test_registered():
    assert "webui" in main.commands


def test_without_a_public_url_there_is_only_the_local_port(served):
    res = _run()
    assert res.exit_code == 0, res.output
    assert served[0].kwargs.keys() == {"local_command", "port"}
    assert served[0].kwargs["port"] == DEFAULT_PORT
    assert "no login" in res.output
    assert f"http://127.0.0.1:{DEFAULT_PORT}" in res.output
    assert "--host" not in _run("--help").output
    assert _run("--host", "0.0.0.0").exit_code == 2


def test_public_url_adds_the_gated_port(served, monkeypatch):
    monkeypatch.setenv(WITHOUT_GUEST, "1")
    res = _run("--public-url", "https://box.example.ts.net:8443/")
    assert res.exit_code == 0, res.output
    made = served[0].kwargs
    assert (made["port"], made["gated_port"]) == (DEFAULT_PORT, DEFAULT_GATED_PORT)
    assert made["site"].origin == "https://box.example.ts.net:8443"
    assert f"forward it to http://127.0.0.1:{DEFAULT_GATED_PORT}" in res.output
    _run("--public-url", "https://box.example.ts.net:8443", "--no-local")
    assert served[1].command is None


def test_binds_loopback_only():
    from luxe.webui.gate import parse_public_url

    ui = serve.WebUI(local_command="false", port=0, command_for=lambda record, role: "false",
                     gated_port=0, site=parse_public_url("https://chat.example.com"))
    ui.bind()
    try:
        assert [s.getsockname()[0] for s in ui._bound.values()] == ["127.0.0.1"] * 2
    finally:
        ui._unbind()


def test_command_is_this_interpreter_and_quotes(served, tmp_path, monkeypatch):
    repo = tmp_path / "my repo's \"x\""
    repo.mkdir()
    res = _run("--repo", str(repo), "--", "--ephemeral", "--mcp", "a b;$(no)")
    assert res.exit_code == 0, res.output
    expected = [sys.executable, "-P", "-m", "luxe.cli", "chat", "--repo",
                str(repo.resolve()), *THEME, "--ephemeral", "--mcp", "a b;$(no)"]
    assert shlex.split(served[0].command) == expected
    # textual-serve runs the line through a shell: prove /bin/sh agrees.
    echoed = subprocess.run(
        f"printf '%s\\0' {served[0].command}", shell=True, check=True,
        capture_output=True, text=True).stdout.split("\0")[:-1]
    assert echoed == expected


@pytest.mark.parametrize("args, command", [
    (("--", "--ephemeral"), ["chat", "--ephemeral"]),
    (("--port", "9123", "--", "--resume", "abc"), ["chat", "--resume", "abc"]),
    (("--", "--ref", "keys"), ["chat", "--ref", "keys"]),      # the name of a subcommand, after `--`
])
def test_session_arguments_still_parse(served, tmp_path, monkeypatch, args, command):
    monkeypatch.chdir(tmp_path)
    res = _run(*args)
    assert res.exit_code == 0, res.output
    assert shlex.split(served[0].command)[4:] == [command[0], *THEME, *command[1:]]


def test_code_serves_luxe_code_on_the_cwd(served, tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text("")
    monkeypatch.chdir(tmp_path)
    assert _run("--code").exit_code == 0
    assert shlex.split(served[0].command)[4:] == [
        "code", "--repo", str(tmp_path.resolve()), *THEME]


def test_code_outside_a_project_matches_luxe_code(served, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    direct = CliRunner().invoke(main, ["code"])
    res = _run("--code")
    assert res.exit_code == direct.exit_code == 2
    assert res.output == direct.output
    assert not served


def test_bad_session_argument_fails_before_serving(served):
    res = _run("--", "--no-such-flag")
    assert res.exit_code == 2 and not served


@pytest.mark.parametrize("url", ["box.example.net", "ftp://x", "https://x:y"])
def test_bad_public_url(served, url):
    assert _run("--public-url", url).exit_code == 2 and not served


def test_missing_textual_serve_exits_2(monkeypatch):
    monkeypatch.setitem(sys.modules, "textual_serve.server", None)
    res = _run()
    assert res.exit_code == 2
    assert res.output.strip().splitlines() == [
        "textual-serve is not installed. Run: uv sync --extra chat "
        "--extra dev --extra analyzers --extra web"]


@pytest.mark.parametrize("origin,status", [
    ("http://evil.example", 403),
    ("null", 403),
    ("https://box.example.ts.net", 403),  # right host, wrong port
    ("http://127.0.0.1:8766", 200),
    ("http://localhost:8766", 200),
    ("https://box.example.ts.net:8443", 200),
])
def test_websocket_origin_guard_on_the_real_server(origin, status):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    server = textual_serve.server.Server("false", host="127.0.0.1", port=8766)

    async def reached(request):  # stands in for the session-spawning handler
        return web.Response()

    server.handle_websocket = reached
    _guard_origin(server, 8766, "https://Box.example.ts.net:8443")

    async def get() -> int:
        async with TestClient(TestServer(await server._make_app())) as client:
            resp = await client.get("/ws", headers={"Origin": origin})
            return resp.status

    assert asyncio.run(get()) == status


def test_served_child_gets_the_tui_without_a_tty(monkeypatch):
    pytest.importorskip("textual")
    from luxe.chat import launch

    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    monkeypatch.delenv("TEXTUAL_DRIVER", raising=False)
    assert launch._pick_front_end() is None
    monkeypatch.setenv("TEXTUAL_DRIVER", "textual.drivers.web_driver:WebDriver")
    assert launch._pick_front_end() is not None
