"""`luxe webui`: the existing `chat` / `code` TUI in a browser (trial).

textual-serve runs one luxe child process per browser tab and relays its
screen over a websocket. No new UI code.

Both listeners ALWAYS bind loopback and there is no option for another host.
The local port is a live session (including `/write` and `/bash`) without a
login, for a browser on this host. The gated port exists with `--public-url`,
is the one the user's own reverse proxy forwards to, and answers nothing
without a login. luxe never runs the proxy. chat.sdd; the servers are in
luxe/webui/serve.py and the request rules in luxe/webui/gate.py.
"""

from __future__ import annotations

import os
import shlex
import sys
from typing import Any
from urllib.parse import urlsplit

import click
from click.core import ParameterSource

from luxe.cli._common import _chat_cfg as _load_chat_config, console, main
from luxe.cli.chat import chat_cmd, code_cmd

HOST = "127.0.0.1"
DEFAULT_PORT = 8766  # 8000 is oMLX, 8765 is `luxe serve --transport sse`
DEFAULT_GATED_PORT = 8767
GATED_CHILD = "luxe.webui.child"

# Development only: the gated port would serve the full posture (/write, /bash,
# the host's files) to everybody who can log in. It does nothing once `luxe
# chat` has `--guest`.
WITHOUT_GUEST = "LUXE_WEBUI_GATED_WITHOUT_GUEST"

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
        from luxe.webui.gate import parse_public_url
    except ImportError:  # no [chat] extra: the command itself says what to install
        return value
    try:
        parse_public_url(value)
    except ValueError as e:
        raise click.BadParameter(str(e)) from e
    return value.rstrip("/")


def _session_command(sub: str, repo: str | None, extra: tuple[str, ...],
                     module: str = "luxe.cli") -> str:
    """The shell line textual-serve runs for each tab: THIS interpreter's luxe,
    never a `luxe` from PATH. `-P` keeps the cwd off sys.path.

    It starts in the `monokai` theme, the page's colours, unless the operator
    chose one: LUXE_THEME here (the child inherits it), or `--theme` in `extra`,
    which comes later and so wins."""
    argv = [sys.executable, "-P", "-m", module, sub]
    if repo is not None:
        argv += ["--repo", repo]
    if not os.environ.get("LUXE_THEME"):
        argv += ["--theme", "monokai"]
    return shlex.join([*argv, *extra])


def _has_guest_flag() -> bool:
    return any("--guest" in p.opts for p in chat_cmd.params)


def _has_web_owner_flag() -> bool:
    return any("--web-owner" in p.opts for p in chat_cmd.params)


def _gated_session_command(record, role: str, extra: tuple[str, ...] = ()) -> str:
    """The command line behind one page of the GATED port, chosen by role.

    `record` is the session's `SessionRecord`. Its `session_id` is the opaque
    reference the child gets; the cookie token is not in the record and must
    never be on a command line, which every local user can read.

    `luxe.webui.child` is `luxe.cli` plus a word to the server when the
    person quits, which ends a login made with the host's code."""
    if role == "owner":
        if not _has_web_owner_flag():
            raise NotImplementedError("owner-device sessions are not built yet")
        return _session_command("chat", None, ("--web-owner", "--guest-ref", record.session_id, *extra),
                                GATED_CHILD)
    guest = ("--guest", "--guest-ref", record.session_id) if _has_guest_flag() else ()
    return _session_command("chat", None, (*guest, *extra), GATED_CHILD)


def _check_gated_command(extra: tuple[str, ...]) -> None:
    """The gated port must not ship before the guest posture: refuse to start
    unless the command it would run really is a guest session. The same for
    an owner device's command, once `luxe chat` has that flag."""
    if not _has_guest_flag():
        if os.environ.get(WITHOUT_GUEST) == "1":
            return
        raise click.UsageError(
            "--public-url cannot be used yet: `luxe chat` has no --guest flag, so "
            "everybody who logs in would get a full session, /write and /bash "
            "included.")
    ref = "0" * 16
    ctx = chat_cmd.make_context("chat", ["--guest", "--guest-ref", ref, *extra])
    if (ctx.params.get("guest") is not True or ctx.params.get("guest_ref") != ref
            or ctx.params.get("web_owner")):
        raise click.UsageError("the arguments after `--` undo the guest session")
    _check_child_starts(ctx.params)
    if _has_web_owner_flag():
        ctx = chat_cmd.make_context("chat", ["--web-owner", "--guest-ref", ref, *extra])
        if ctx.params.get("web_owner") is not True or ctx.params.get("guest_ref") != ref:
            raise click.UsageError("the arguments after `--` undo the owner device's session")
        _check_child_starts(ctx.params)


def _check_child_starts(params: dict) -> None:
    """What `luxe chat` itself would refuse (`--guest` with `--write`), said
    now: otherwise the server starts and every page of it is dead."""
    from luxe.chat.launch import _check_posture

    try:
        _check_posture(params, params.get("print_prompt"))
    except click.UsageError as e:
        raise click.UsageError(
            f"the arguments after `--` do not work with --public-url: {e.message}") from None


def _font(serve):
    """(the site file's `webui: font_file`, or None; the line that says why it is not used, or None).
    Read as every chat command reads the site file: merged over the chat config."""
    webui = _load_chat_config().webui
    if webui is None or webui.font_file is None:
        return None, None
    try:
        return serve.load_font(webui.font_file), None
    except ValueError as e:
        return None, f"the page font (webui.font_file) is not served: {e}"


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


ADMIN = ("grant", "requests", "keys", "logout-all", "check")


def _run_admin(ctx: click.Context, words: tuple[str, ...]) -> None:
    """`luxe webui keys ...` and its neighbors, in luxe/webui/commands.py."""
    given = [p.opts[0] for p in ctx.command.params if p.name != "extra"
             and ctx.get_parameter_source(p.name) is ParameterSource.COMMANDLINE]
    if given:
        raise click.UsageError(f"{given[0]} is for the server, not for `{words[0]}`")
    from luxe.webui.commands import admin

    with admin.make_context("webui", list(words), parent=ctx.parent) as sub:
        admin.invoke(sub)


# Options end at the first other word, so that `keys add --label x` keeps its own.
@main.command(name="webui", context_settings={"allow_interspersed_args": False})
@click.option("--port", type=click.IntRange(1, 65535), default=DEFAULT_PORT,
              show_default=True,
              help="Loopback port for a browser on this host. No login.")
@click.option("--public-url", default=None, callback=_check_public_url,
              help="The https URL a reverse proxy serves the gated port at.")
@click.option("--gated-port", type=click.IntRange(1, 65535), default=None,
              help="Loopback port for the reverse proxy; only with --public-url."
                   f"  [default: {DEFAULT_GATED_PORT}]")
@click.option("--login", type=click.Choice(["grant", "key", "both"]), default=None,
              help="How the gated port lets a browser in: a code from `luxe webui grant` "
                   "on this host, an enrolled key, or either.  [default: grant]")
@click.option("--no-local", is_flag=True,
              help="Serve the gated port alone.")
@click.option("--code", "use_code", is_flag=True,
              help="Serve `luxe code` instead of `luxe chat` on the local port.")
@click.option("--repo", default=None, help="Passed to the local port's session.")
@click.argument("extra", nargs=-1, type=click.UNPROCESSED)
@click.pass_context
def webui_cmd(ctx: click.Context, port: int, public_url: str | None, gated_port: int | None,
              login: str | None, no_local: bool, use_code: bool, repo: str | None,
              extra: tuple[str, ...]):
    """Use `luxe chat` / `luxe code` from a browser (trial). Loopback only.

    Arguments after `--` go to the session: `luxe webui -- --ephemeral`.

    \b
    The gated port's login:
      luxe webui grant [TAG]             let in the browser that shows TAG
      luxe webui requests                who is waiting to be let in
      luxe webui keys add --label NAME   enroll a key (also: list, revoke)
      luxe webui logout-all              end every login
      luxe webui check PUBLIC_URL        does the proxy reach the right port?"""
    if extra and extra[0] in ADMIN:
        return _run_admin(ctx, extra)
    try:
        import textual_serve.server  # noqa: F401
    except ImportError:
        click.echo(f"textual-serve is not installed. Run: {_SYNC}", err=True)
        sys.exit(2)

    if public_url is None and (no_local or gated_port is not None or login is not None):
        raise click.UsageError("--gated-port, --login and --no-local need --public-url")
    login = login or "grant"
    if no_local and (use_code or repo is not None):
        raise click.UsageError("--code and --repo are for the local port, which "
                               "--no-local leaves out")
    gated_port = gated_port or DEFAULT_GATED_PORT
    if public_url and not no_local and port == gated_port:
        raise click.UsageError("--port and --gated-port must differ")

    # Fail HERE on what would fail in the child: a child that dies before the
    # TUI starts leaves the browser with no message.
    sub, command = ("code", code_cmd) if use_code else ("chat", chat_cmd)
    command.make_context(sub, list(extra))
    if public_url:
        _check_gated_command(extra)
    if repo is not None or use_code:
        from luxe.chat.launch import _resolve_project
        from luxe.gitclone import resolve_repo

        resolved = resolve_repo(repo if repo is not None else ".")
        if use_code:
            _resolve_project(resolved, require_project=True)
        repo = resolved

    from luxe.webui import serve
    from luxe.webui.gate import parse_public_url
    from luxe.webui.store import Store, StoreError

    gated: dict[str, Any] = {}
    if public_url:
        store = Store()
        try:
            enrolled = store.load().values() if login != "grant" else ()
            store.requests()
        except StoreError as e:
            click.echo(f"cannot serve: {e}", err=True)
            sys.exit(1)
        gated = {"command_for": lambda record, role: _gated_session_command(record, role, extra),
                 "gated_port": gated_port, "site": parse_public_url(public_url),
                 "store": store, "login": login}
        site = gated["site"]
        usable = sum(c.rp_id == site.rp_id for c in enrolled)
    font, no_font = _font(serve)
    ui = serve.WebUI(local_command=None if no_local else _session_command(sub, repo, extra),
                     port=port, **gated, **({} if font is None else {"font": font}))
    try:
        ui.bind()
    except serve.CannotServe as e:
        click.echo(str(e), err=True)
        sys.exit(1)

    say = lambda text: console.print(text, markup=False, highlight=False,  # noqa: E731
                                     soft_wrap=True)
    if no_font:
        say(no_font)
    if not no_local:
        say(f"luxe {sub} in a browser on this host: http://{HOST}:{port}")
        say("WARNING: that port has no login. Whoever reaches it gets a live "
            "session, including the /write and /bash toggles. Do not proxy it.")
    if public_url:
        say(f"public URL: {public_url}, with a login. The reverse proxy must "
            f"forward it to http://{HOST}:{gated_port}")
        if login != "key":
            say(f"To let a browser in: open {public_url}/login there, press \"Request access\", and run "
                "here in another terminal: luxe webui grant TAG")
        if usable < len(enrolled):
            say(f"{len(enrolled) - usable} enrolled keys are for another host name and do not "
                f"work for {site.rp_id}.")
        if login != "grant" and not usable:
            say(("Nobody can log in yet: no" if login == "key" else "No") + " key is enrolled for this "
                "name. Run in another terminal: luxe webui keys add --label NAME")
        if not _has_guest_flag():
            say(f"DEVELOPMENT ONLY ({WITHOUT_GUEST}=1): the gated port serves the "
                "FULL posture, /write and /bash included.")
    ui.run()
