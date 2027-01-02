"""The two listeners of `luxe webui`, on top of textual-serve.

`WebUI` binds 127.0.0.1 and nothing else. `LocalServer` is the page as it always was, for a browser on
this host; `GatedServer` is the one a reverse proxy may reach, and asks for a session (`gate.py`).

textual-serve (pinned `<1.2`) is overridden where it is unsafe to expose: it logs tracebacks with local
variables, waits forever for a child that does not quit, registers `/download` for everybody, and its
page loads a font from another host.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import signal
import socket
import stat
import sys
import traceback
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import NamedTuple

import aiohttp_jinja2
import jinja2
from aiohttp import WSMsgType, web
from textual_serve.app_service import AppService
from textual_serve.server import Server, to_int

from luxe.webui import gate
from luxe.webui.auth import METHODS, Auth
from luxe.webui.child import USER_QUIT
from luxe.webui.sessions import SessionRecord, Sessions
from luxe.webui.store import GRANT_ID, GRANT_KIND, Store, StoreError

log = logging.getLogger("luxe.webui")

HOST = "127.0.0.1"  # a Must in chat.sdd: no option, no parameter
HERE = Path(__file__).resolve().parent
TEMPLATES = HERE / "templates"
STATIC = HERE / "static"

FONT_TYPES = {".ttf": "font/ttf", ".otf": "font/otf", ".woff2": "font/woff2"}
MAX_FONT_BYTES = 4 * 1024 * 1024
FONT_CACHE = "public, max-age=2592000"

CHECK_SECONDS = 5.0        # how often ended sessions are looked for
GATED_STOP_SECONDS = 5.0   # how long a child may take to quit before its group is killed
LOCAL_STOP_SECONDS = 30.0  # longer: a full session saves its work and unloads models on the way out
CLOSE_SECONDS = 5.0        # how long a browser may take to answer a websocket close

# Websocket close codes. 4000-4999 are free for applications.
NORMAL, GOING_AWAY, FAILED = 1000, 1001, 1011
SESSION_ENDED = 4401
NOT_AVAILABLE = 4403
TOO_MANY = 4429

MAX_CELLS = 1000

ROLES = ("guest", "owner")
CommandFor = Callable[[SessionRecord, str], str]  # (record, role) -> the child's command line
RoleFor = Callable[[SessionRecord], str]


def role_of(record: SessionRecord) -> str:
    """The default `role_for`: what the credential was enrolled as."""
    return record.role


# --- logging ---


class PlainFormatter(logging.Formatter):
    """One line per record. An exception is its type and where it was raised, never its message and
    never local variables: aiohttp quotes the bytes of a bad request, cookies included."""

    def format(self, record: logging.LogRecord) -> str:
        text = (record.getMessage().splitlines() or [""])[0]
        if record.exc_info and record.exc_info[0] is not None:
            frames = traceback.extract_tb(record.exc_info[2])[-4:]
            where = " < ".join(f"{Path(f.filename).name}:{f.lineno} {f.name}"
                               for f in reversed(frames))
            text += f" ({record.exc_info[0].__name__} at {where or '?'})"
        text = re.sub(re.escape(gate.COOKIE) + r"=\S*", "(cookie)", text)
        return f"luxe webui: {record.levelname.lower()}: {text}"


def configure_logging() -> None:
    """Replaces textual-serve's `initialize_logging`, and every handler that is there."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(PlainFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)


# --- the child process ---


class ChildService(AppService):
    """One luxe process behind one websocket, in a process group of its own."""

    stop_seconds = GATED_STOP_SECONDS
    downloads = True
    ready = False
    user_quit = False       # the person left the chat, as opposed to every other way a child ends
    _stopping: asyncio.Task[None] | None = None

    async def _open_app_process(self, width: int = 80, height: int = 24):
        # Our own session and group, so that a kill reaches the whole family, and so that Ctrl-C in
        # the server's terminal is the server's to handle. stderr is inherited: it goes straight to
        # the server's own stderr instead of piling up in memory until the tab closes.
        self._process = process = await asyncio.create_subprocess_exec(
            *shlex.split(self.command),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=None,
            env=self._build_environment(width=width, height=height), start_new_session=True)
        self._stdin = process.stdin
        return process

    async def run(self) -> None:
        """Relay the child's packets until it ends, then close the page's websocket."""
        assert self._process is not None and self._process.stdout is not None
        stdout = self._process.stdout
        try:
            for _ in range(10):  # lines before the marker that says "this is a Textual app"
                line = await stdout.readline()
                if line == b"__GANGLION__\n":
                    self.ready = True
                    break
                if not line:
                    break
            if not self.ready:
                log.error("a session's process did not start; its own message is above, if it had one")
                return
            while True:
                kind = await stdout.readexactly(1)
                payload = await stdout.readexactly(int.from_bytes(await stdout.readexactly(4), "big"))
                await self._packet(kind, payload)
        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass
        except ValueError:
            log.error("a session's process did not speak the expected protocol")
        finally:
            await self.remote_close()

    async def _packet(self, kind: bytes, payload: bytes) -> None:
        # Before the next rule: whoever quits and closes the tab at once has quit too.
        if kind == b"M" and payload == USER_QUIT:
            self.user_quit = True
            return
        # Once stopping, read and drop: a child blocked on a full pipe could not quit.
        if self._stopping is not None:
            return
        try:
            if kind == b"D":
                await self.on_data(payload)
            elif kind == b"M":
                await self.on_meta(payload)
            elif kind == b"P":
                await self.on_packed(payload)
        except ConnectionError:
            pass  # the browser is gone; the websocket handler notices by itself
        except Exception:
            log.exception("could not relay a packet")

    async def on_meta(self, data: bytes) -> None:
        if not self.downloads and json.loads(data).get("type") == "deliver_file_start":
            return  # the gated port has no /download to fetch it from
        await super().on_meta(data)

    async def stop(self) -> None:
        """Ask the child to quit, wait, then kill its process group. Returns when it is gone; safe
        to call from several tasks."""
        if self._process is None:
            return
        if self._stopping is None:
            self._stopping = asyncio.create_task(self._stop(self._process))
        await asyncio.shield(self._stopping)

    async def _stop(self, process: asyncio.subprocess.Process) -> None:
        try:
            async with asyncio.timeout(self.stop_seconds):
                await self._download_manager.cancel_app_downloads(app_service_id=self.app_service_id)
                await self.send_meta({"type": "quit"})  # can block: the child may not be reading
                await process.wait()
        except TimeoutError:
            log.warning("a session's process did not quit within %g s; killing it", self.stop_seconds)
        finally:
            # Also after a clean exit, for whatever the child left in its group, and also when this
            # task is cancelled because the server is going down.
            self.kill()
        try:
            async with asyncio.timeout(5):
                await process.wait()
        except TimeoutError:
            log.error("process %d survived SIGKILL", process.pid)
        if self._task is not None:
            await asyncio.wait({self._task}, timeout=1)
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def kill(self) -> None:
        if self._process is not None:
            try:
                os.killpg(self._process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass  # nobody left in the group (macOS says EPERM for zombies)


# --- one websocket ---


class _Socket:
    """An open page: its websocket, its child, and one way to end both."""

    def __init__(self, request: web.Request, command: str = "", token: str | None = None,
                 record: SessionRecord | None = None):
        self.request, self.command, self.token, self.record = request, command, token, record
        self.ws = web.WebSocketResponse(heartbeat=15, timeout=CLOSE_SECONDS)
        self.prepared = asyncio.Event()
        self.service: ChildService | None = None
        self.ending: asyncio.Task[None] | None = None

    def end(self, code: int, reason: str) -> asyncio.Task[None]:
        """Close the websocket and stop the child, both at once. The first caller's code counts."""
        if self.ending is None:
            self.ending = asyncio.create_task(self._end(code, reason))
        return self.ending

    async def _end(self, code: int, reason: str) -> None:
        await self.prepared.wait()
        await asyncio.gather(self._close(code, reason), self.stop_child())

    async def _close(self, code: int, reason: str) -> None:
        try:
            async with asyncio.timeout(CLOSE_SECONDS + 1):
                await self.ws.close(code=code, message=reason.encode())
        except TimeoutError:  # a browser that reads nothing cannot hold the socket open
            if self.request.transport is not None:
                self.request.transport.abort()

    async def stop_child(self) -> None:
        if self.service is not None:
            await self.service.stop()


def _cells(value: object, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return min(max(value, 1), MAX_CELLS)


# --- the page theme ---


class Font(NamedTuple):
    data: bytes
    content_type: str


def load_font(path: str) -> Font:
    """The operator's font file (`webui: font_file`), read once at start. ValueError says why not."""
    file = Path(os.path.expanduser(path))
    content_type = FONT_TYPES.get(file.suffix.lower())
    if content_type is None:
        raise ValueError(f"not a {', '.join(FONT_TYPES)} file")
    try:
        if not stat.S_ISREG(file.stat().st_mode):  # before open: a pipe would block
            raise ValueError("not a regular file")
        with file.open("rb") as f:
            data = f.read(MAX_FONT_BYTES + 1)
    except FileNotFoundError:
        raise ValueError("no such file") from None
    except OSError as e:
        raise ValueError(f"cannot be read ({type(e).__name__})") from None
    if len(data) > MAX_FONT_BYTES:
        raise ValueError("larger than 4 MB")
    return Font(data, content_type)


def theme_routes(font: Font | None) -> list[web.RouteDef]:
    """One route for each file, so that nothing of a request ever reaches the filesystem."""
    def file(name: str):
        async def handle(_request: web.Request) -> web.FileResponse:
            return web.FileResponse(STATIC / "theme" / name)
        return handle

    async def handle_font(_request: web.Request) -> web.Response:
        if font is None:
            return web.Response(status=404, text="no font\n")
        return web.Response(body=font.data, content_type=font.content_type,
                            headers={"Cache-Control": FONT_CACHE})

    return [web.get(gate.THEME_CSS, file("theme.css")), web.get(gate.THEME_JS, file("theme.js")),
            web.get(gate.THEME_FONT, handle_font)]


# --- the listeners ---


class _Listener(Server):
    """What both ports share: the local page, `/healthz`, and the life of a websocket."""

    name = ""
    stop_seconds = GATED_STOP_SECONDS
    downloads = True

    def __init__(self, command: str, port: int):
        super().__init__(command, host=HOST, port=port, title="luxe", templates_path=TEMPLATES)
        self.sockets: set[_Socket] = set()
        self.font: Font | None = None

    # textual-serve's versions print a logo and the whole child command.
    async def on_startup(self, app: web.Application) -> None:
        return None

    async def on_shutdown(self, app: web.Application) -> None:
        await asyncio.gather(*(s.end(GOING_AWAY, "the server is stopping") for s in self.sockets))

    def initialize_logging(self) -> None:
        configure_logging()

    def serve(self, debug: bool = False) -> None:
        raise NotImplementedError("WebUI runs the listeners: textual-serve's own loop knows one port")

    def kill_children(self) -> None:
        for sock in self.sockets:
            if sock.service is not None:
                sock.service.kill()

    def _websocket_url(self, request: web.Request) -> str:
        raise NotImplementedError

    async def handle_index(self, request: web.Request) -> web.Response:
        return aiohttp_jinja2.render_template("app_index.html", request, {
            "title": self.title,
            "websocket_url": self._websocket_url(request),
            "font_size": to_int(request.query.get("fontsize", "16"), 16),
        })

    async def handle_healthz(self, request: web.Request) -> web.Response:
        # The name lets a check through the proxy notice that it reached the wrong port.
        return web.json_response({"service": "luxe webui", "listener": self.name})

    async def handle_websocket(self, request: web.Request) -> web.WebSocketResponse:
        return await self._run_socket(_Socket(request, self.command))

    def _take_slot(self, sock: _Socket) -> tuple[int, str] | None:
        """Called just before a child starts. A close code and a reason refuse it."""
        return None

    def _give_slot(self, sock: _Socket) -> None:
        """Called once its child is gone, for every `_take_slot` that returned None."""

    def _user_quit(self, sock: _Socket) -> None:
        """Called when a child ends because the person at the page quit the chat. Can come twice."""

    async def _run_socket(self, sock: _Socket) -> web.WebSocketResponse:
        self.sockets.add(sock)
        try:
            await sock.ws.prepare(sock.request)
            sock.prepared.set()
            if refused := self._take_slot(sock):
                log.warning("%s port: no process for a page: %s", self.name, refused[1])
                await sock.end(*refused)
                return sock.ws
            try:
                await self._relay(sock)
            except ConnectionError:
                pass  # the browser went away in the middle of an answer
            except Exception:
                log.exception("%s port: a page's connection failed", self.name)
                sock.end(FAILED, "the session failed")
            finally:
                try:
                    await sock.stop_child()
                finally:
                    self._give_slot(sock)
            await asyncio.shield(sock.end(NORMAL, "the session ended"))
            return sock.ws
        finally:
            self.sockets.discard(sock)
            if sock.ending is not None and not sock.prepared.is_set():
                sock.ending.cancel()  # there never was a websocket to close

    async def _relay(self, sock: _Socket) -> None:
        async def child_ended() -> None:
            # Not awaited: ending stops the child, and this runs inside the child's own relay task.
            if service.user_quit:
                self._user_quit(sock)
            if service.ready:
                sock.end(NORMAL, "the session ended")
            else:
                sock.end(FAILED, "the session did not start; see the server's terminal")

        service = ChildService(
            sock.command, write_bytes=sock.ws.send_bytes, write_str=sock.ws.send_str,
            close=child_ended, download_manager=self.download_manager)
        service.stop_seconds, service.downloads = self.stop_seconds, self.downloads
        query = sock.request.query
        await service.start(_cells(to_int(query.get("width", ""), 80), 80),
                            _cells(to_int(query.get("height", ""), 24), 24))
        sock.service = service
        if sock.ending is None:  # else it was ended while the child was starting
            await self._process_messages(sock.ws, service)

    async def _process_messages(self, websocket: web.WebSocketResponse,
                                app_service: AppService) -> None:
        """textual-serve's loop, but a message it does not understand is skipped, not fatal."""
        async for message in websocket:
            if message.type != WSMsgType.TEXT:
                continue
            try:
                kind, *rest = json.loads(message.data)
            except (ValueError, TypeError, RecursionError):
                continue
            data = rest[0] if rest else None
            if kind == "stdin" and isinstance(data, str):
                await app_service.send_bytes(data.encode("utf-8", "replace"))
            elif kind == "resize" and isinstance(data, dict):
                await app_service.set_terminal_size(_cells(data.get("width"), 80),
                                                    _cells(data.get("height"), 24))
            elif kind == "ping" and isinstance(data, str):
                await websocket.send_json(["pong", data])
            elif kind == "blur":
                await app_service.blur()
            elif kind == "focus":
                await app_service.focus()


class LocalServer(_Listener):
    """`--port`: no login, for a browser on this host."""

    name = "local"
    stop_seconds = LOCAL_STOP_SECONDS

    def __init__(self, command: str, port: int, *, gated_port: int | None = None):
        super().__init__(command, port)
        self.gated_port = gated_port
        # Imported here: that module imports the rest of the CLI. The public origin is NOT passed:
        # since the gated port exists, a page of the public site has no business on this one.
        from luxe.cli.webui import _guard_origin

        _guard_origin(self, port, None)

    def _websocket_url(self, request: web.Request) -> str:
        return f"ws://{request.headers['Host']}/ws"  # the gate has checked it

    async def _make_app(self) -> web.Application:
        app = await super()._make_app()
        app.middlewares.append(gate.local_middleware(self.port, self.gated_port))
        app.add_routes([
            web.get("/healthz", self.handle_healthz),
            web.static("/page", STATIC / "page"),
            *theme_routes(self.font),
        ])
        return app


class GatedServer(_Listener):
    """`--gated-port`: what the reverse proxy reaches. Nothing but the login answers without a session.

    The ceremonies are in `auth.py`; `log_in` / `end_*` here do the cookie and the sockets. Call all of
    it from the event loop. Without a `store` (tests) there is no login, only what `log_in` is given.
    """

    name = "gated"
    stop_seconds = GATED_STOP_SECONDS
    downloads = False

    def __init__(self, command_for: CommandFor, port: int, *, site: gate.PublicSite,
                 sessions: Sessions, store: Store | None, role_for: RoleFor = role_of,
                 check_seconds: float = CHECK_SECONDS, login: str = "grant",
                 end_login_on_quit: bool = True):
        super().__init__("", port)  # no fixed command: each session gets its own
        self.command_for, self.role_for = command_for, role_for
        self._bad_role_logged = False
        self.site, self.sessions, self.store = site, sessions, store
        self.check_seconds = check_seconds
        self._seen: set[str] = set()  # credentials that may have a live session
        self._store_failed = False
        self._logout_mark: str | None = None
        self._checking = asyncio.Lock()
        self.methods, self.end_login_on_quit = METHODS[login], end_login_on_quit
        self.auth = None if store is None else Auth(self, store, login)
        self._watcher: asyncio.Task[None] | None = None

    def _websocket_url(self, request: web.Request) -> str:
        return f"wss://{self.site.host}/ws"

    # --- routes ---

    def auth_routes(self) -> list[web.RouteDef]:
        """Everything under `/auth/`. These answer WITHOUT a session, so each handler decides for
        itself; `request[gate.SESSION]` is the live record or None, and a POST that gets here has
        passed the Origin, header and size rules, with its JSON object in `request[gate.BODY]`."""
        return [web.post("/auth/logout", self.handle_logout),
                *(self.auth.routes() if self.auth is not None else ())]

    async def _make_app(self) -> web.Application:
        # Not super(): its routes include /download and a browsable /static.
        app = web.Application(
            client_max_size=gate.MAX_BODY,
            middlewares=[gate.gated_middleware(self.site, self.sessions,
                                               lambda record: self._seen.add(record.credential_id))])
        aiohttp_jinja2.setup(app, loader=jinja2.FileSystemLoader(self.templates_path))
        app.add_routes([
            web.get("/", self.handle_index, name="index"),
            web.get("/ws", self.handle_websocket, name="websocket"),
            web.get("/login", self.handle_login),
            web.get("/healthz", self.handle_healthz),
            web.static(gate.LOGIN_STATIC, STATIC / "login"),
            web.static("/page", STATIC / "page"),
            web.static("/static", self.statics_path),
            *theme_routes(self.font),
            *self.auth_routes(),
        ])
        app.on_response_prepare.append(gate.header_hook(self.site))
        app.on_startup.append(self.on_startup)
        app.on_shutdown.append(self.on_shutdown)
        return app

    async def handle_login(self, request: web.Request) -> web.Response:
        return aiohttp_jinja2.render_template("login.html", request, {
            "title": self.title, "methods": self.methods})

    async def handle_logout(self, request: web.Request) -> web.Response:
        self.end_session(request[gate.TOKEN])
        response = web.json_response({"ok": True})
        gate.clear_session_cookie(response)
        return response

    # --- sessions ---

    def log_in(self, response: web.StreamResponse, *, credential_id: str, kind: str,
               role: str = "guest") -> str:
        """Start a session and put its cookie on `response`. Always a new token; the one the browser
        came with is never adopted. Raises `SessionLimitError`. Verify and save the counter FIRST.
        The token is returned only for `end_session`."""
        token = self.sessions.issue(credential_id, kind, role)
        self._seen.add(credential_id)
        gate.set_session_cookie(response, token)
        return token

    def end_session(self, token: str | None) -> None:
        self._close_sockets(self.sessions.revoke(token))

    def end_credential(self, credential_id: str) -> None:
        self._close_sockets(self.sessions.revoke_credential(credential_id))

    def end_all(self) -> None:
        self._close_sockets(self.sessions.revoke_all())

    def _close_sockets(self, ended: Iterable[SessionRecord]) -> None:
        for record in ended:
            log.info("session %s ended", record.session_id)
            for sock in self.sockets:
                if sock.record is not None and sock.record.session_id == record.session_id:
                    sock.end(SESSION_ENDED, "log in again")

    async def check(self) -> None:
        """Close what has expired, every session whose credential is no longer in the store (the command
        line may have revoked it in another process), and all of them after a `logout-all`. A login by
        the host's code has no credential in the store to lose."""
        self._close_sockets(self.sessions.expire_due())
        if self.store is None:
            return
        async with self._checking:  # two at once could compare with each other's older mark
            await self._check_store(self.store)

    async def _check_store(self, store: Store) -> None:
        # Taken before the read: a credential enrolled during it must not look revoked.
        seen = {c for c in self._seen if not c.startswith(GRANT_ID)}
        try:
            mark = await asyncio.to_thread(store.logout_mark)
            known = await asyncio.to_thread(store.load) if seen else {}
        except StoreError:
            if not self._store_failed:
                log.error("the login store cannot be trusted or read: revocations and logout-all "
                          "from the command line are not seen until it is repaired")
            self._store_failed = True
            return
        self._store_failed = False
        if mark != self._logout_mark:
            self._logout_mark = mark
            self.end_all()
        for credential_id in seen - set(known):
            self._seen.discard(credential_id)
            self.end_credential(credential_id)

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(self.check_seconds)
            try:
                await self.check()
            except Exception:
                log.exception("the session check failed")

    async def on_startup(self, app: web.Application) -> None:
        await self.check()  # learns the current logout mark while there is no session to end
        self._watcher = asyncio.create_task(self._watch())

    async def on_shutdown(self, app: web.Application) -> None:
        if self._watcher is not None:
            self._watcher.cancel()
        await super().on_shutdown(app)

    # --- websockets ---

    async def handle_websocket(self, request: web.Request) -> web.WebSocketResponse:
        sock = _Socket(request, token=request[gate.TOKEN], record=request[gate.SESSION])
        # No await between the count and the registration in _run_socket, so an ending session either
        # refuses this socket or finds it.
        if not self.sessions.socket_opened(sock.token):
            raise web.HTTPUnauthorized(text="log in first\n")
        try:
            return await self._run_socket(sock)
        finally:
            self.sessions.socket_closed(sock.token)

    def _role(self, record: SessionRecord) -> str:
        """Anything but a role we know is the one with the fewest rights."""
        try:
            role = self.role_for(record)
        except Exception:
            log.exception("could not tell a session's role; it is a guest")
            return "guest"
        if role in ROLES:
            return role
        if not self._bad_role_logged:
            log.error("unknown session role %.40r; treated as guest", role)
            self._bad_role_logged = True
        return "guest"

    def _take_slot(self, sock: _Socket) -> tuple[int, str] | None:
        assert sock.record is not None
        try:
            sock.command = self.command_for(sock.record, self._role(sock.record))
        except NotImplementedError as e:  # its message is ours, and is the reason the page gets
            return NOT_AVAILABLE, str(e)
        if self.sessions.child_started(sock.token):
            return None
        if self.sessions.lookup(sock.token) is None:
            return SESSION_ENDED, "log in again"
        return TOO_MANY, "too many open chats: close one and reload this page"

    def _give_slot(self, sock: _Socket) -> None:
        self.sessions.child_ended(sock.token)

    def _user_quit(self, sock: _Socket) -> None:
        assert sock.record is not None
        if self.end_login_on_quit and sock.record.kind == GRANT_KIND:
            self.end_session(sock.token)


# --- both together ---


class CannotServe(Exception):
    """A port that should exist could not be bound. Nothing is listening."""


class WebUI:
    """One process, one or two listeners: bind both, or serve none."""

    def __init__(self, *, local_command: str | None, port: int,
                 command_for: CommandFor | None = None, gated_port: int = 0,
                 site: gate.PublicSite | None = None, sessions: Sessions | None = None,
                 store: Store | None = None, role_for: RoleFor = role_of,
                 check_seconds: float = CHECK_SECONDS, login: str = "grant",
                 end_login_on_quit: bool = True, font: Font | None = None):
        if login not in METHODS:
            raise ValueError(f"login must be one of {tuple(METHODS)}")
        if command_for is not None and site is None:
            raise ValueError("the gated port needs the public site")
        self._local_command, self._command_for, self._role_for = local_command, command_for, role_for
        self._ports = {"local": port, "gated": gated_port}
        self._site, self._store, self._check_seconds = site, store, check_seconds
        self._login, self._end_login_on_quit = login, end_login_on_quit
        self.sessions = sessions if sessions is not None else Sessions()
        self._font = font
        self._bound: dict[str, socket.socket] = {}
        self.local: LocalServer | None = None
        self.gated: GatedServer | None = None
        self._runners: list[web.AppRunner] = []

    def bind(self) -> None:
        """Take every port, before anything answers on any of them. Raises `CannotServe`."""
        wanted = [name for name, command in
                  (("local", self._local_command), ("gated", self._command_for)) if command]
        for name in wanted:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._bound[name] = sock
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind((HOST, self._ports[name]))
                sock.listen(128)  # on Linux only listen() notices a second listener
            except OSError as e:
                self._unbind()
                raise CannotServe(
                    f"cannot serve on {HOST}:{self._ports[name]}: {e.strerror or e}") from None
        ports = {name: sock.getsockname()[1] for name, sock in self._bound.items()}
        if self._local_command:
            self.local = LocalServer(self._local_command, ports["local"],
                                     gated_port=ports.get("gated"))
        if self._command_for:
            assert self._site is not None
            self.gated = GatedServer(self._command_for, ports["gated"], site=self._site,
                                     sessions=self.sessions, store=self._store,
                                     role_for=self._role_for,
                                     check_seconds=self._check_seconds, login=self._login,
                                     end_login_on_quit=self._end_login_on_quit)

        for server in self._listeners():
            server.font = self._font

    def _unbind(self) -> None:
        for sock in self._bound.values():
            sock.close()
        self._bound.clear()

    def _listeners(self) -> list[_Listener]:
        return [s for s in (self.local, self.gated) if s is not None]

    async def start(self) -> None:
        for server in self._listeners():
            # No access log: its lines hold the full request target and the Referer.
            runner = web.AppRunner(await server._make_app(), access_log=None, handle_signals=False,
                                   shutdown_timeout=CLOSE_SECONDS)
            self._runners.append(runner)
            await runner.setup()
        for server, runner in zip(self._listeners(), self._runners):
            await web.SockSite(runner, self._bound[server.name]).start()

    async def stop(self) -> None:
        """Close every websocket, end every child, give the ports back."""
        await asyncio.gather(*(runner.cleanup() for runner in self._runners))
        self._runners.clear()
        self._unbind()

    async def _main(self) -> None:
        loop, stopping = asyncio.get_running_loop(), asyncio.Event()

        def on_signal() -> None:
            if stopping.is_set():  # asked twice: do not wait for children any more
                for server in self._listeners():
                    server.kill_children()
            stopping.set()

        # The children are not in the terminal's process group, so a hangup must be passed on.
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            if signal.getsignal(number) != signal.SIG_IGN:  # nohup
                loop.add_signal_handler(number, on_signal)
        try:
            await self.start()
            await stopping.wait()
        finally:
            await self.stop()

    def run(self) -> None:
        """Serve until SIGINT, SIGTERM or SIGHUP. Call `bind` first."""
        configure_logging()
        asyncio.run(self._main())
