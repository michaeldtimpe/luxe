"""`luxe webui`'s two listeners, on real loopback sockets with a small stand-in for the luxe child.

Every test runs under `no_secrets_in_logs`, which reads back each log line the servers wrote.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib.resources
import json
import logging
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("textual_serve")

import aiohttp  # noqa: E402
import click  # noqa: E402
from aiohttp import web  # noqa: E402
from click.testing import CliRunner  # noqa: E402

from luxe.cli import main  # noqa: E402
from luxe.cli import webui as cli  # noqa: E402
from luxe.webui import gate, serve  # noqa: E402
from luxe.webui.sessions import Sessions  # noqa: E402
from luxe.webui.store import Store  # noqa: E402
from tests.test_webui_store import KEY_A, KEY_B, X, Y  # noqa: E402

SITE = gate.parse_public_url("https://chat.example.com:8443")
SRC = Path(__file__).resolve().parents[1] / "src"

CHILD = r'''
import json, os, signal, subprocess, sys
mode, out, *rest = sys.argv[1:]
pids = [os.getpid()]
if mode == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    pids.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"]).pid)
with open(os.path.join(out, str(os.getpid())), "w") as f:
    json.dump({"pids": pids, "argv": sys.argv}, f)
if mode == "dies":
    sys.exit("no such thing")
o, i = sys.stdout.buffer, sys.stdin.buffer
def send(kind, data):
    o.write(kind + len(data).to_bytes(4, "big") + data); o.flush()
o.write(b"__GANGLION__\n")
send(b"D", b"hello")
while True:
    head = i.read(5)
    if len(head) < 5:
        break
    data = i.read(int.from_bytes(head[1:], "big"))
    if head[:1] == b"D":
        send(b"D", b"echo:" + data)
    elif json.loads(data)["type"] == "quit" and mode != "stubborn":
        break
    else:
        send(b"D", b"meta:" + data)
'''


# --- harness ---


class Clock:
    now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def no_secrets_in_logs():
    """Collects what the servers would print, at DEBUG, and looks for anything that logs somebody in."""
    lines: list[str] = []
    tokens: list[str] = []

    class Keep(logging.Handler):
        def emit(self, record):
            lines.append(self.format(record))

    handler = Keep()
    handler.setFormatter(serve.PlainFormatter())
    root = logging.getLogger()
    before = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    yield SimpleNamespace(lines=lines, tokens=tokens)
    root.removeHandler(handler)
    root.setLevel(before)
    text = "\n".join(lines)
    assert "__Host-luxe=" not in text
    for token in tokens:
        assert token not in text
        assert hashlib.sha256(token.encode()).hexdigest() not in text


@pytest.fixture
def rig(tmp_path, no_secrets_in_logs, monkeypatch):
    """`async with rig(...) as r`: both listeners on free ports, and helpers to talk to them."""
    script = tmp_path / "child.py"
    script.write_text(CHILD)
    out = tmp_path / "children"
    out.mkdir()
    monkeypatch.setattr(serve, "CLOSE_SECONDS", 1.0)

    @contextlib.asynccontextmanager
    async def start(mode="normal", *, stop_seconds=3.0, **kw):
        def command(*more):
            return shlex.join([sys.executable, str(script), mode, str(out), *more])

        clock = Clock()
        sessions = Sessions(wall=clock, monotonic=clock)
        kw.setdefault("command_for", lambda record, role: command(role, record.session_id))
        ui = serve.WebUI(local_command=command("local"), port=0, gated_port=0, site=SITE,
                         sessions=sessions, **{"check_seconds": 0.05, "login": "key", **kw})
        ui.bind()
        for server in (ui.local, ui.gated):
            server.stop_seconds = stop_seconds
        await ui.start()
        r = Rig(ui, sessions, clock, out, no_secrets_in_logs)
        try:
            async with aiohttp.ClientSession() as r.http:
                yield r
        finally:
            await ui.stop()
            for child in r.children():
                for pid in child["pids"]:
                    assert not alive(pid), f"process {pid} outlived its server"

    return start


class Rig:
    http: aiohttp.ClientSession

    def __init__(self, ui, sessions, clock, out, logs):
        self.ui, self.sessions, self.clock, self.out, self.logs = ui, sessions, clock, out, logs
        self.local, self.gated = ui.local.port, ui.gated.port

    def login(self, credential="cred-1") -> str:
        token = self.sessions.issue(credential, "hardware")
        self.logs.tokens.append(token)
        return token

    def children(self) -> list[dict]:
        return [json.loads(p.read_text()) for p in self.out.iterdir() if p.stat().st_size]

    async def raw(self, port, *headers, target="/", method="GET", body=b""):
        """One request with exactly these header lines. Returns status, header dict, body."""
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        head = "\r\n".join([f"{method} {target} HTTP/1.1", *headers, "Connection: close", "", ""])
        writer.write(head.encode("latin-1") + body)
        async with asyncio.timeout(10):
            answer = await reader.read()
        writer.close()
        top, _, rest = answer.partition(b"\r\n\r\n")
        first, *lines = top.decode("latin-1").split("\r\n")
        return int(first.split()[1]), {k.lower(): v for k, v in (x.split(": ", 1) for x in lines)}, rest

    async def get(self, target="/", token=None, *more, method="GET", body=b""):
        cookie = [f"Cookie: __Host-luxe={token}"] if token else []
        return await self.raw(self.gated, f"Host: {SITE.host}", *cookie, *more,
                              target=target, method=method, body=body)

    async def post(self, target="/auth/logout", body=b"{}", token=None, **change):
        """A correct POST, with headers replaced or (None) left out."""
        h = {"Origin": SITE.origin, "Content-Type": "application/json", "X-Luxe-Webui": "1",
             "Content-Length": str(len(body))} | {k.replace("_", "-"): v for k, v in change.items()}
        return await self.get(target, token, *(f"{k}: {v}" for k, v in h.items() if v is not None),
                              method="POST", body=body)

    async def ws(self, token, *, wait=True):
        ws = await self.http.ws_connect(
            f"http://127.0.0.1:{self.gated}/ws?width=90&height=30", headers={
                "Host": SITE.host, "Origin": SITE.origin, "Cookie": f"__Host-luxe={token}"})
        if wait:
            assert (await ws.receive(timeout=10)).data == b"hello"
        return ws


async def closed(ws) -> tuple[int, str]:
    """Read to the end; the close code and reason."""
    while True:
        msg = await ws.receive(timeout=10)
        if msg.type is aiohttp.WSMsgType.CLOSE:
            return msg.data, msg.extra
        assert msg.type is not aiohttp.WSMsgType.CLOSED, "closed without a close frame"


def alive(pid: int) -> bool:
    """By the process table. A zombie is dead: an orphan's may wait for init to collect it."""
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True,
                           text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


async def until(condition, seconds=10.0):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "did not happen in time"
        await asyncio.sleep(0.02)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --- the gated port without a session ---


PUBLIC = {"/login", "/login/static", "/healthz", "/theme/theme.css", "/theme/theme.js", "/theme/font"}


def test_no_route_answers_without_a_session(rig):
    """From the route table, so that a route added later has to be classified here."""
    async def go():
        async with rig() as r:
            app = r.ui._runners[1].app
            seen = set()
            for resource in app.router.resources():
                canonical = resource.canonical
                seen.add(canonical)
                if canonical in PUBLIC or canonical.startswith("/auth/"):
                    continue
                target = canonical + "/js/textual.js" if isinstance(
                    resource, web.StaticResource) else canonical.replace("{", "").replace("}", "")
                status, headers, body = await r.get(target)
                if canonical == "/":
                    assert (status, headers["location"]) == (303, "/login")
                else:
                    assert status == 401, canonical
                    assert body == b"log in first\n"
            assert seen >= {"/", "/ws", "/static", "/page"} | PUBLIC
            for target in ("/nothing", "/download/x", "/static", "/static/", "/static/../login",
                           "/login/static/../../ws", "/%2e%2e/login", "//login", "/auth", "/auth/x"):
                assert (await r.get(target))[0] == 401, target
            for target in ("/login", "/login/static/login.css", "/healthz"):
                assert (await r.get(target))[0] == 200, target
            # A cookie that was never issued is not adopted.
            status, headers, _ = await r.get("/ws", "A" * 43)
            assert status == 401 and "set-cookie" not in headers
            assert not r.children()

    asyncio.run(go())


def test_with_a_session_the_page_is_there_and_download_is_not(rig):
    async def go():
        async with rig() as r:
            token = r.login()
            status, _, body = await r.get("/", token)
            assert status == 200 and f'"wss://{SITE.host}/ws"'.encode() in body
            for target in ("/static/js/textual.js", "/page/page.js",
                           "/static/fonts/RobotoMono-VariableFont_wght.ttf"):
                assert (await r.get(target, token))[0] == 200
            assert (await r.get("/download/x", token))[0] == 404
            assert (await r.get("/static/", token))[0] == 403  # no folder listing

    asyncio.run(go())


# --- header rules ---


def test_local_port_headers(rig):
    async def go():
        async with rig() as r:
            p = r.local
            for host in (f"127.0.0.1:{p}", f"localhost:{p}", f"LOCALHOST:{p}"):
                assert (await r.raw(p, f"Host: {host}"))[0] == 200, host
            for host in ("127.0.0.1", f"127.0.0.1:{p + 1}", f"evil.example.com:{p}", SITE.host,
                         f"localhost.:{p}", ""):
                assert (await r.raw(p, f"Host: {host}"))[0] == 403, host
            assert (await r.raw(p))[0] in (400, 403)
            good = f"Host: localhost:{p}"
            assert (await r.raw(p, good, good))[0] in (400, 403)
            assert (await r.raw(p, good, "Host: evil.example.com"))[0] in (400, 403)
            for name in ("Forwarded", "X-Forwarded-For", "x-forwarded-proto", "X-Forwarded-Anything",
                         "X-Real-IP", "Via", "CF-Ray", "cf-connecting-ip", "Tailscale-User-Login"):
                for target in ("/", "/ws", "/healthz", "/static/css/xterm.css", "/nothing"):
                    status, _, body = await r.raw(p, good, f"{name}: x", target=target)
                    assert status == 403, (name, target)
                assert f"port {r.gated}".encode() in body  # says where the proxy belongs

    asyncio.run(go())


def test_gated_port_headers(rig):
    async def go():
        async with rig() as r:
            token = r.login()
            cookie = f"Cookie: __Host-luxe={token}"
            good = f"Host: {SITE.host}"
            assert (await r.raw(r.gated, "Host: CHAT.example.com:8443", cookie))[0] == 200
            for host in ("chat.example.com", "chat.example.com:443", "evil.example.com:8443",
                         f"127.0.0.1:{r.gated}", f"localhost:{r.gated}", ""):
                for target in ("/", "/login", "/healthz", "/nothing"):
                    status, _, _ = await r.raw(r.gated, f"Host: {host}", cookie, target=target)
                    assert status == 421, (host, target)
            assert (await r.raw(r.gated, good, good, cookie))[0] in (400, 421)
            for value, status in (("https", 200), ("http", 403), ("https, http", 403), ("", 403)):
                got = await r.raw(r.gated, good, cookie, f"X-Forwarded-Proto: {value}")
                assert got[0] == status, value
            got = await r.raw(r.gated, good, cookie, "X-Forwarded-Proto: https",
                              "X-Forwarded-Proto: http")
            assert got[0] == 403

    asyncio.run(go())


def test_duplicate_host_is_refused_by_our_own_rule_too():
    """The parser may answer 400 first; the rule must not depend on it."""
    from multidict import CIMultiDict

    twice = CIMultiDict([("Host", "localhost:1"), ("Host", "localhost:1")])
    assert gate.local_refusal(twice, 1).status == 403
    twice = CIMultiDict([("Host", SITE.host), ("Host", SITE.host)])
    assert gate.gated_refusal(twice, SITE).status == 421
    twice = CIMultiDict([("Origin", SITE.origin), ("Origin", SITE.origin)])
    assert gate.origin_refusal(twice, SITE).status == 403


def test_websocket_origin_on_both_ports(rig):
    async def go():
        async with rig() as r:
            token = r.login()

            async def status(port, host, origin, *more):
                url = f"http://127.0.0.1:{port}/ws"
                headers = {"Host": host, **({"Origin": origin} if origin else {}), **dict(more)}
                try:
                    async with r.http.ws_connect(url, headers=headers):
                        return 101
                except aiohttp.WSServerHandshakeError as e:
                    return e.status

            local = f"127.0.0.1:{r.local}"
            assert await status(r.local, local, f"http://{local}") == 101
            assert await status(r.local, local, f"http://localhost:{r.local}") == 101
            assert await status(r.local, local, None) == 101  # not a browser: as before
            for origin in ("http://evil.example.com", "null", SITE.origin):
                assert await status(r.local, local, origin) == 403, origin

            cookie = ("Cookie", f"__Host-luxe={token}")
            assert await status(r.gated, SITE.host, SITE.origin, cookie) == 101
            for origin in (None, "null", "https://evil.example.com", "https://chat.example.com",
                           "http://chat.example.com:8443", f"http://127.0.0.1:{r.gated}"):
                assert await status(r.gated, SITE.host, origin, cookie) == 403, origin
            assert await status(r.gated, SITE.host, SITE.origin) == 401

    asyncio.run(go())


def test_post_rules(rig):
    async def go():
        async with rig() as r:
            async def status(**kw):
                return (await r.post(**kw))[0]

            assert await status() == 200
            assert await status(Content_Type="application/json; charset=utf-8") == 200
            for origin in (None, "null", "https://evil.example.com"):
                assert await status(Origin=origin) == 403
            assert await status(X_Luxe_Webui=None) == 403
            assert await status(X_Luxe_Webui="2") == 403
            for kind in (None, "text/plain", "application/x-www-form-urlencoded"):
                assert await status(Content_Type=kind) == 415
            pad = b'{"a":"' + b"x" * (gate.MAX_BODY - 8) + b'"}'
            assert len(pad) == gate.MAX_BODY and await status(body=pad) == 200
            assert await status(body=pad + b" ") == 413
            chunked = b"5000\r\n" + b" " * 0x5000 + b"\r\n0\r\n\r\n"
            assert await status(body=chunked, Content_Length=None,
                                Transfer_Encoding="chunked") == 413
            deep = gate.MAX_DEPTH
            assert await status(body=b'{"a":' + b"[" * (deep - 1) + b"]" * (deep - 1) + b"}") == 200
            assert await status(body=b'{"a":' + b"[" * deep + b"]" * deep + b"}") == 400
            assert await status(body=b'{"a":"' + b"[" * 50 + b'"}') == 200  # brackets in a string
            for bad in (b"[]", b"1", b"{", b"\xff", b'{"a":' + b"9" * 9000 + b"}"):
                assert await status(body=bad) == 400, bad[:10]
            assert await status(target="/login") == 401  # no such POST, and no session

    asyncio.run(go())


# --- sessions and sockets ---


def test_a_session_opens_a_page_and_ending_it_closes_the_page(rig):
    async def go():
        async with rig() as r:
            token, other = r.login(), r.login("cred-2")
            ws, bystander = await r.ws(token), await r.ws(other)
            await ws.send_json(["stdin", "hi"])
            assert (await ws.receive(timeout=10)).data == b"echo:hi"
            await ws.send_json(["resize", {"width": 10**9, "height": "x"}])
            assert json.loads((await ws.receive(timeout=10)).data[5:]) == {
                "type": "resize", "width": serve.MAX_CELLS, "height": 24}
            for junk in ("[", "{}", "[]", "1", '["stdin", 5]', "[" * 100_000):
                await ws.send_str(junk)
            await ws.send_json(["ping", "1"])
            assert (await ws.receive(timeout=10)).json() == ["pong", "1"]
            (child,) = [c for c in r.children() if c["argv"][-1] == r.sessions.lookup(token).session_id]
            assert alive(child["pids"][0])

            r.ui.gated.end_session(token)
            assert await closed(ws) == (4401, "log in again")
            await until(lambda: not alive(child["pids"][0]))
            await until(lambda: "children=1" in repr(r.sessions))
            assert (await r.get("/", token))[0] == 303
            await bystander.send_json(["stdin", "still"])
            assert (await bystander.receive(timeout=10)).data == b"echo:still"

            r.ui.gated.end_credential("cred-2")
            assert (await closed(bystander))[0] == 4401
            await until(lambda: "children=0" in repr(r.sessions))

    asyncio.run(go())


def test_expiry_closes_the_socket_within_the_check_interval(rig):
    async def go():
        async with rig() as r:
            ws = await r.ws(r.login())
            r.clock.now += 12 * 3600 - 1
            await asyncio.sleep(0.2)
            await ws.send_json(["stdin", "a"])
            assert (await ws.receive(timeout=10)).data == b"echo:a"
            r.clock.now += 1
            start = time.monotonic()
            assert (await closed(ws))[0] == 4401
            assert time.monotonic() - start < 2
            await until(lambda: "children=0" in repr(r.sessions))

    asyncio.run(go())


def test_logout_and_login_cookies(rig):
    async def go():
        async with rig() as r:
            token = r.login()
            ws = await r.ws(token)
            status, headers, _ = await r.post(token=token)
            assert status == 200
            assert (await closed(ws))[0] == 4401
            cookie = headers["set-cookie"]
            assert cookie.startswith('__Host-luxe="";') and "Max-Age=0" in cookie
            assert {"Secure", "HttpOnly", "Path=/", "SameSite=Strict"} <= set(cookie.split("; "))
            assert len(r.sessions) == 0

            response = web.Response()
            r.ui.gated.log_in(response, credential_id="cred-1", kind="hardware")
            morsel = response.cookies["__Host-luxe"]
            r.logs.tokens.append(morsel.value)
            assert r.sessions.lookup(morsel.value).credential_id == "cred-1"
            assert set(morsel.OutputString().split("; ")[1:]) == {
                "Secure", "HttpOnly", "Path=/", "SameSite=Strict"}  # no Max-Age, no Domain

    asyncio.run(go())


def test_a_credential_revoked_in_another_process_ends_its_sessions(rig, tmp_path):
    async def go():
        store = Store(tmp_path / "webui")
        for name in (KEY_A, KEY_B):
            store.add(credential_id=name, x=X, y=Y, counter=0, label="key", kind="hardware",
                      rp_id=SITE.rp_id)
        async with rig(store=store) as r:
            gone, stays = await r.ws(r.login(KEY_A)), await r.ws(r.login(KEY_B))
            await asyncio.sleep(0.2)
            Store(tmp_path / "webui").revoke(KEY_A)
            assert (await closed(gone))[0] == 4401
            await stays.send_json(["stdin", "a"])
            assert (await stays.receive(timeout=10)).data == b"echo:a"

    asyncio.run(go())


def test_child_limits(rig):
    async def go():
        async with rig() as r:
            a, b, c = r.login(), r.login("cred-2"), r.login("cred-3")
            pages = [await r.ws(a) for _ in range(3)]
            refused = 4429, "too many open chats: close one and reload this page"
            assert await closed(await r.ws(a, wait=False)) == refused  # the 4th of one session
            pages += [await r.ws(b) for _ in range(3)]
            assert await closed(await r.ws(c, wait=False)) == refused  # the 7th in total
            assert len(r.children()) == 6
            await pages[0].close()
            await until(lambda: "children=5" in repr(r.sessions))
            pages.append(await r.ws(c))

    asyncio.run(go())


def test_a_child_that_ignores_quit_is_killed_with_its_group(rig):
    async def go():
        async with rig("stubborn", stop_seconds=0.5) as r:
            token = r.login()
            ws = await r.ws(token)
            (child,) = r.children()
            assert len(child["pids"]) == 2 and all(map(alive, child["pids"]))
            start = time.monotonic()
            r.ui.gated.end_session(token)
            assert (await closed(ws))[0] == 4401
            await until(lambda: not any(map(alive, child["pids"])))
            assert 0.4 < time.monotonic() - start < 4
            await until(lambda: "children=0" in repr(r.sessions))
            assert any("did not quit" in line for line in r.logs.lines)

    asyncio.run(go())


def test_stopping_the_server_ends_open_pages_and_stubborn_children(rig):
    async def go():
        async with rig("stubborn", stop_seconds=0.5) as r:
            await r.ws(r.login())
            local = await r.http.ws_connect(f"http://127.0.0.1:{r.local}/ws")
            assert (await local.receive(timeout=10)).data == b"hello"
            assert len(r.children()) == 2
            start = time.monotonic()
        assert time.monotonic() - start < 6  # and `rig` checks that no process is left

    asyncio.run(go())


def test_the_default_bounds():
    assert serve.CHECK_SECONDS == 5 and serve.GatedServer.stop_seconds == 5
    assert serve.ChildService.stop_seconds == 5


def test_a_child_that_dies_closes_its_page_and_frees_its_slot(rig):
    async def go():
        async with rig("dies") as r:
            code, reason = await closed(await r.ws(r.login(), wait=False))
            assert code == 1011 and "did not start" in reason
            await until(lambda: "children=0" in repr(r.sessions))

    asyncio.run(go())


# --- which command a session gets ---


@pytest.fixture
def guest_flag(monkeypatch):
    """`luxe chat` with slice 1's two options, whether or not this checkout has them."""
    have = {o for p in cli.chat_cmd.params for o in p.opts}
    add = [p for p in (click.Option(["--guest"], is_flag=True), click.Option(["--guest-ref"]))
           if not have & set(p.opts)]
    monkeypatch.setattr(cli.chat_cmd, "params", [*cli.chat_cmd.params, *add])


def test_guest_command_carries_the_session_id_and_never_the_token(rig, guest_flag):
    def command_for(record, role):
        real.append(shlex.split(cli._gated_session_command(record, role, ("--keep-loaded",))))
        script = [sys.executable, str(r_script[0]), "normal", str(r_out[0])]
        return shlex.join([*script, *real[-1][4:]])

    real, r_script, r_out = [], [], []

    async def go():
        async with rig(command_for=command_for) as r:
            r_out.append(r.out)
            r_script.append(r.out.parent / "child.py")
            token = r.login()
            await r.ws(token)
            session_id = r.sessions.lookup(token).session_id
            assert real == [[sys.executable, "-P", "-m", "luxe.webui.child", "chat", "--theme", "monokai",
                             "--guest", "--guest-ref", session_id, "--keep-loaded"]]
            (child,) = r.children()
            assert child["argv"][3:] == real[0][4:]
            table = subprocess.run(["ps", "-o", "command=", "-p", str(child["pids"][0])],
                                   capture_output=True, text=True).stdout
            assert session_id in table
            for text in (table, *real[0], *child["argv"]):
                assert token not in text

    asyncio.run(go())


def test_owner_role_is_refused_while_chat_has_no_such_session(rig, monkeypatch):
    monkeypatch.setattr(cli, "_has_web_owner_flag", lambda: False)

    async def go():
        async with rig(role_for=lambda record: "owner",
                       command_for=cli._gated_session_command) as r:
            ws = await r.ws(r.login(), wait=False)
            assert await closed(ws) == (4403, "owner-device sessions are not built yet")
            assert not r.children() and "children=0" in repr(r.sessions)

    asyncio.run(go())


def test_owner_command_is_one_that_chat_accepts():
    sessions = Sessions()
    record = sessions.lookup(sessions.issue("cred", "device", "owner"))
    argv = shlex.split(cli._gated_session_command(record, serve.role_of(record), ("--keep-loaded",)))
    assert argv[4:] == ["chat", "--theme", "monokai", "--web-owner", "--guest-ref", record.session_id,
                        "--keep-loaded"]
    params = cli.chat_cmd.make_context("chat", argv[5:]).params
    assert params["web_owner"] is True and not params["guest"]
    cli._check_child_starts(params)


@pytest.mark.parametrize("role", ["admin", "OWNER", "", None, ["owner"], KeyError("x")])
def test_any_other_role_is_a_guest_and_logged_once(rig, role):
    def role_for(record):
        if isinstance(role, Exception):
            raise role
        return role

    async def go():
        async with rig(role_for=role_for) as r:
            token = r.login()
            for _ in range(2):
                await r.ws(token)
            assert [c["argv"][3] for c in r.children()] == ["guest", "guest"]
            if not isinstance(role, Exception):
                assert sum("unknown session role" in line for line in r.logs.lines) == 1

    asyncio.run(go())


def test_the_gated_port_refuses_to_start_without_the_guest_flag(monkeypatch):
    made = []
    monkeypatch.setattr(serve, "WebUI", lambda **kw: made.append(kw))
    monkeypatch.setattr(cli, "_has_guest_flag", lambda: False)
    for value in (None, "", "0", "true"):
        if value is None:
            monkeypatch.delenv(cli.WITHOUT_GUEST, raising=False)
        else:
            monkeypatch.setenv(cli.WITHOUT_GUEST, value)
        res = CliRunner().invoke(main, ["webui", "--public-url", "https://chat.example.com"])
        assert res.exit_code == 2 and "no --guest flag" in res.output
    assert not made


def test_arguments_cannot_undo_the_guest_session(guest_flag, monkeypatch):
    cli._check_gated_command(("--keep-loaded",))
    for extra in (("--web-owner",), ("--ephemeral",), ("--write",), ("--mcp", "x"), ("-p", "hi")):
        with pytest.raises(click.UsageError, match="after `--`"):
            cli._check_gated_command(extra)
    with pytest.raises(click.UsageError, match="undo"):
        cli._check_gated_command(("--guest-ref", "other"))
    monkeypatch.setenv(cli.WITHOUT_GUEST, "1")  # does nothing once the flag exists
    with pytest.raises(click.UsageError, match="undo"):
        cli._check_gated_command(("--guest-ref", "other"))


# --- the public URL, the options ---


@pytest.mark.parametrize("url", [
    "http://chat.example.com", "https://127.0.0.1", "https://[::1]", "https://0x7f.1", "https://1.0x1",
    "https://localhost", "https://chat.localhost", "https://chat", "https://chat.example.com/luxe",
    "https://chat.example.com?x=1", "https://chat.example.com/?", "https://chat.example.com#x",
    "https://me" "@chat.example.com", "https://me:pw" "@chat.example.com", "https://chat.example.com:x",
    "https://chat.example.com:0", "https://chat.example.com:99999", "https://chat..example.com",
    "https://chat.example.com.", "https://cha\nt.example.com", "https://ch\u00e4t.example.com",
    "https://-chat.example.com", "chat.example.com", "",
])
def test_bad_public_url_is_exit_2(url, monkeypatch):
    monkeypatch.setattr(serve, "WebUI", None)
    monkeypatch.setenv(cli.WITHOUT_GUEST, "1")
    assert CliRunner().invoke(main, ["webui", "--public-url", url]).exit_code == 2


def test_what_the_public_url_gives():
    assert SITE == gate.PublicSite(origin="https://chat.example.com:8443",
                                   host="chat.example.com:8443", rp_id="chat.example.com")
    assert gate.parse_public_url("https://Chat.Example.com:443/") == gate.PublicSite(
        origin="https://chat.example.com", host="chat.example.com", rp_id="chat.example.com")


@pytest.mark.parametrize("args", [
    ["--no-local"], ["--gated-port", "9000"],
    ["--public-url", "https://chat.example.com", "--port", "9000", "--gated-port", "9000"],
    ["--public-url", "https://chat.example.com", "--no-local", "--code"],
])
def test_options_that_make_no_sense_are_exit_2(args, monkeypatch):
    monkeypatch.setattr(serve, "WebUI", None)
    monkeypatch.setenv(cli.WITHOUT_GUEST, "1")
    assert CliRunner().invoke(main, ["webui", *args]).exit_code == 2


# --- headers, pages, files ---


def test_every_gated_response_has_the_security_headers(rig):
    async def go():
        async with rig() as r:
            token = r.login()
            answers = {
                "index": await r.get("/", token), "login": await r.get("/login"),
                "redirect": await r.get("/"), "401": await r.get("/ws"),
                "404": await r.get("/nothing", token), "logout": await r.post(),
                "403": await r.get("/ws", token), "healthz": await r.get("/healthz"),
                "421": await r.raw(r.gated, "Host: evil.example.com"),
                "417": await r.get("/login", None, "Expect: nonsense"),
                "static": await r.get("/static/js/textual.js", token),
                "login static": await r.get("/login/static/login.css"),
                "no such file": await r.get("/login/static/x", None),
            }
            async with r.http.ws_connect(f"http://127.0.0.1:{r.gated}/ws", headers={
                    "Host": SITE.host, "Origin": SITE.origin,
                    "Cookie": f"__Host-luxe={token}"}) as ws:
                answers["101"] = 101, {k.lower(): v for k, v in ws._response.headers.items()}, b""
            expected = {"index": 200, "login": 200, "redirect": 303, "healthz": 200, "logout": 200,
                        "static": 200, "login static": 200, "no such file": 404}
            for name, (status, headers, _) in answers.items():
                assert status == expected.get(name, int(name) if name.isdigit() else None), name
                inline = " 'unsafe-inline'" if name == "index" else ""
                assert headers["content-security-policy"] == (
                    f"default-src 'none'; script-src 'self'; style-src 'self'{inline}; "
                    "font-src 'self'; img-src 'self' data:; connect-src 'self' "
                    "wss://chat.example.com:8443; base-uri 'none'; form-action 'none'; "
                    "frame-ancestors 'none'"), name
                assert headers["x-content-type-options"] == "nosniff"
                assert headers["x-frame-options"] == "DENY"
                assert headers["referrer-policy"] == "same-origin"
                assert headers["cross-origin-opener-policy"] == "same-origin"
                assert headers["permissions-policy"] == (
                    "publickey-credentials-get=(self), publickey-credentials-create=(self)")
                if name not in ("static", "login static"):
                    assert headers["cache-control"] == "no-store", name

    asyncio.run(go())


def test_pages_use_nothing_from_another_host_and_nothing_inline(rig):
    async def go():
        async with rig() as r:
            token = r.login()
            todo, done = ["/", "/login"], {}
            while todo:
                target = todo.pop()
                if target in done:
                    continue
                status, _, body = await r.get(target, token)
                assert status == 200, target
                done[target] = body.decode("utf-8", "replace")
                found = re.findall(r'(?:src|href|action)\s*=\s*"([^"]*)"', done[target]) if (
                    not target.endswith((".js", ".ttf", ".png"))) else []
                if target.endswith(".css"):
                    found = re.findall(r'url\(\s*["\']?([^"\')]*)', done[target])
                    assert "@import" not in done[target]
                    found = [u for u in found if u != "/theme/font"]  # a 404 without `font_file`
                for link in found:
                    assert re.match(r"/[^/]", link), f"{target} refers to {link}"
                todo += found
            assert {"/static/js/textual.js", "/page/page.js", "/static/css/xterm.css",
                    "/theme/theme.css", "/theme/theme.js",
                    "/login/static/login.css",
                    "/static/fonts/RobotoMono-VariableFont_wght.ttf"} <= set(done)
            for page in ("/", "/login"):
                assert not re.search(r"<script(?![^>]*\bsrc=)|<style|\son\w+\s*=|style=|javascript:",
                                     done[page], re.I)
            local = (await r.raw(r.local, f"Host: localhost:{r.local}"))[2].decode()
            assert f'"ws://localhost:{r.local}/ws"' in local and "https://" not in local
            page = "/page/page.css"
            assert (await r.raw(r.local, f"Host: localhost:{r.local}", target=page))[0] == 200

    asyncio.run(go())


def test_the_page_files_are_in_the_package():
    package = importlib.resources.files("luxe.webui")
    for name in ("templates/app_index.html", "templates/login.html", "static/page/page.js",
                 "static/page/page.css", "static/login/login.css"):
        assert package.joinpath(name).is_file(), name
    # The wheel takes everything under src/luxe that git does not ignore.
    ignored = subprocess.run(["git", "check-ignore", "src/luxe/webui/templates/login.html",
                              "src/luxe/webui/static/page/page.js"], cwd=SRC.parent,
                             capture_output=True, text=True)
    assert ignored.returncode in (1, 128), ignored.stdout


def test_healthz_names_the_listener(rig):
    async def go():
        async with rig() as r:
            _, _, local = await r.raw(r.local, f"Host: localhost:{r.local}", target="/healthz")
            _, _, gated = await r.get("/healthz")
            assert json.loads(local) == {"service": "luxe webui", "listener": "local"}
            assert json.loads(gated) == {"service": "luxe webui", "listener": "gated"}

    asyncio.run(go())


# --- logs ---


def test_a_request_the_parser_rejects_does_not_put_its_cookie_in_the_log(rig):
    """aiohttp quotes the offending bytes in the exception it logs."""
    async def go():
        async with rig() as r:
            token = r.login()
            for port in (r.local, r.gated):
                await r.raw(port, f"Host: {SITE.host}", f"Cookie: __Host-luxe={token}\x00")
            assert any("Error handling request" in line for line in r.logs.lines)

    asyncio.run(go())


def test_the_formatter_drops_messages_locals_and_cookies():
    secret = "s3cret-value"
    try:
        raise ValueError(f"bad: {secret}")
    except ValueError:
        record = logging.LogRecord("x", logging.ERROR, "f", 1, "a __Host-luxe=%s; b\nsecond %s",
                                   (secret, secret), sys.exc_info())
    line = serve.PlainFormatter().format(record)
    assert secret not in line and "\n" not in line and "__Host-luxe=" not in line
    assert "ValueError at test_webui_gate.py" in line


# --- the real command, in its own process ---


def _command(*args, **env):
    return subprocess.Popen(
        [sys.executable, "-m", "luxe.cli", "webui", *args], stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True,
        env={**os.environ, "PYTHONPATH": str(SRC), "PYTHONUNBUFFERED": "1", **env})


def _listening(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


@pytest.mark.parametrize("taken", ["--port", "--gated-port"])
def test_one_port_in_use_is_exit_1_and_nothing_listens(taken):
    ports = {"--port": free_port(), "--gated-port": free_port()}
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", ports[taken]))
        busy.listen()
        other = ports["--port" if taken == "--gated-port" else "--gated-port"]
        p = _command("--public-url", "https://chat.example.com",
                     *(str(x) for kv in ports.items() for x in kv), **{cli.WITHOUT_GUEST: "1"})
        out, _ = p.communicate(timeout=60)
        assert p.returncode == 1, out
        assert f"cannot serve on 127.0.0.1:{ports[taken]}" in out
        assert not _listening(other)


@pytest.mark.parametrize("no_local", [False, True])
def test_the_real_command_serves_and_stops(no_local, tmp_path):
    local, gated = free_port(), free_port()
    p = _command("--public-url", "https://chat.example.com", "--port", str(local), "--gated-port",
                 str(gated), *(["--no-local"] if no_local else []), "--", "--keep-loaded",
                 HOME=str(tmp_path), **{cli.WITHOUT_GUEST: "1"})
    try:
        end = time.monotonic() + 60
        while not _listening(gated):
            assert p.poll() is None and time.monotonic() < end, p.communicate()[0]
            time.sleep(0.05)
        assert _listening(local) is not no_local
        with socket.create_connection(("127.0.0.1", gated), timeout=10) as s:
            s.sendall(b"GET /healthz HTTP/1.1\r\nHost: chat.example.com\r\nConnection: close\r\n"
                      b"Cookie: __Host-luxe=abc\x00def\r\n\r\n")
            assert b" 400 " in s.recv(4096)
        p.send_signal(signal.SIGTERM)
        out, _ = p.communicate(timeout=30)
        assert p.returncode == 0, out
        assert "Error handling request" in out and "abc" not in out and "__Host-luxe" not in out
        assert not _listening(gated) and not _listening(local)
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
