"""`luxe webui` — the existing `chat` / `code` TUI in a browser (trial).

textual-serve runs one luxe child process per browser tab and relays its
screen over a websocket. No new UI code.

The server ALWAYS binds loopback and there is no option for another host: the
page is a live session (including `/write` and `/bash`) and textual-serve has
no login. Wider reach is the user's own reverse proxy (`tailscale serve`);
luxe never runs it. chat.sdd.
"""

from __future__ import annotations

import shlex
import sys
from urllib.parse import urlsplit

import click

from luxe.cli._common import console, main
from luxe.cli.chat import chat_cmd, code_cmd

HOST = "127.0.0.1"
DEFAULT_PORT = 8766  # 8000 is oMLX, 8765 is `luxe serve --transport sse`

_SYNC = "uv sync --extra chat --extra dev --extra analyzers --extra web"


def _origin(url: str) -> str:
    """`url` as a browser spells it in an Origin header."""
    parts = urlsplit(url)
    default = {"http": 80, "https": 443}[parts.scheme]
    port = "" if parts.port in (None, default) else f":{parts.port}"
    return f"{parts.scheme}://{parts.hostname}{port}"


def _check_public_url(_ctx, _param, value: str | None) -> str | None:
    if value is None:
        return None
    try:
        parts = urlsplit(value)
        parts.port  # noqa: B018  (raises on a non-numeric port)
    except ValueError as e:
        raise click.BadParameter(str(e)) from e
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise click.BadParameter("expected http(s)://host[:port]")
    return value.rstrip("/")


def _session_command(sub: str, repo: str | None, extra: tuple[str, ...]) -> str:
    """The shell line textual-serve runs for each tab: THIS interpreter's luxe,
    never a `luxe` from PATH. `-P` keeps the cwd off sys.path."""
    argv = [sys.executable, "-P", "-m", "luxe.cli", sub]
    if repo is not None:
        argv += ["--repo", repo]
    return shlex.join([*argv, *extra])


def _guard_origin(server, port: int, public_url: str | None) -> None:
    """Refuse websockets opened by other web pages. Browsers apply no
    same-origin rule to websockets and textual-serve checks nothing, so
    without this any site open in a browser that can reach the port could
    drive the session — loopback binding does not stop that."""
    from aiohttp import web

    allowed = {_origin(f"http://{HOST}:{port}"),
               _origin(f"http://localhost:{port}")}
    if public_url:
        allowed.add(_origin(public_url))
    inner = server.handle_websocket

    async def handle_websocket(request):
        origin = request.headers.get("Origin")
        # No Origin = not a browser; such a client could forge one anyway.
        if origin is not None and origin not in allowed:
            raise web.HTTPForbidden(text="origin not allowed")
        return await inner(request)

    server.handle_websocket = handle_websocket


@main.command(name="webui")
@click.option("--port", type=click.IntRange(1, 65535), default=DEFAULT_PORT,
              show_default=True, help="Loopback port to serve on.")
@click.option("--public-url", default=None, callback=_check_public_url,
              help="The URL a reverse proxy serves this page at.")
@click.option("--code", "use_code", is_flag=True,
              help="Serve `luxe code` instead of `luxe chat`.")
@click.option("--repo", default=None, help="Passed to the session.")
@click.argument("extra", nargs=-1, type=click.UNPROCESSED)
def webui_cmd(port: int, public_url: str | None, use_code: bool,
              repo: str | None, extra: tuple[str, ...]):
    """Use `luxe chat` / `luxe code` from a browser (trial). Loopback only.

    Arguments after `--` go to the session: `luxe webui -- --ephemeral`."""
    try:
        from textual_serve.server import Server
    except ImportError:
        click.echo(f"textual-serve is not installed. Run: {_SYNC}", err=True)
        sys.exit(2)

    # Fail HERE on what would fail in the child: a child that dies before the
    # TUI starts leaves the browser on a spinner with no message.
    sub, command = ("code", code_cmd) if use_code else ("chat", chat_cmd)
    command.make_context(sub, list(extra))
    if repo is not None or use_code:
        from luxe.chat.launch import _resolve_project
        from luxe.gitclone import resolve_repo

        resolved = resolve_repo(repo if repo is not None else ".")
        if use_code:
            _resolve_project(resolved, require_project=True)
        repo = resolved

    server = Server(_session_command(sub, repo, extra), host=HOST, port=port,
                    title="luxe", public_url=public_url)
    _guard_origin(server, port, public_url)

    say = lambda text: console.print(text, markup=False, highlight=False,  # noqa: E731
                                     soft_wrap=True)
    say(f"luxe {sub} in a browser: http://{HOST}:{port}")
    if public_url:
        say(f"public URL: {public_url}")
    say("WARNING: this page has no login. Whoever reaches it gets a live "
        "session, including the /write and /bash toggles.")
    say("To reach it from your own tailnet and nothing wider (never "
        "`tailscale funnel`, which is public):")
    say(f"  tailscale serve --bg --https=8443 http://{HOST}:{port}")
    say(f"  luxe webui --port {port} --public-url "
        "https://<machine>.<tailnet>.ts.net:8443   (restart with this)")
    try:
        server.serve()
    except OSError as e:
        click.echo(f"cannot serve on {HOST}:{port}: {e}", err=True)
        sys.exit(1)
