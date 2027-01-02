"""Access to the gated port by a code from the host's terminal: request, `luxe webui grant`, code, session, quit.

The server is the real one on free ports, the command line runs in a thread or as a process of its own, and the
quit tests run the real chat app under textual's web driver, with a stand-in for the model.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("textual_serve")

from click.testing import CliRunner  # noqa: E402

from luxe.cli import main  # noqa: E402
from luxe.webui import commands, store as store_mod  # noqa: E402
from luxe.webui.store import GRANT_ID, REQUEST_TTL_S, RequestRefused, Store  # noqa: E402
from tests.test_webui_auth import HERE, THERE, Browser, World, _Page, run  # noqa: E402
from tests.test_webui_gate import CHILD, SITE, SRC, Clock, alive, closed, no_secrets_in_logs, rig, until  # noqa: E402, F401
from tests.test_webui_store import KEY_A, X, Y  # noqa: E402

GENERIC = "Access refused. Check the code, or request access again."
CODE = re.compile(r"One-time code: ([0-9A-Z]{4}-[0-9A-Z]{4}-[0-9A-Z]{4})\n")
LAPTOP = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(commands, "POLL_SECONDS", 0.02)
    return tmp_path / "home"


@pytest.fixture
def granted(rig, home, no_secrets_in_logs):  # noqa: F811
    """`async with granted(...) as w`: a gated server on the store in HOME, which the command line uses too.

    `clock=True` gives the server's store a clock the test moves; the command line then does not fit. At the
    end, nothing that lets somebody in may be in any file under HOME, in a refusal, or in the log.
    """
    @contextlib.asynccontextmanager
    async def start(*, clock=False, login="grant", **kw):
        now = Clock()
        store = Store(wall=now, mono=now) if clock else Store()
        async with rig(store=store, login=login, **kw) as r:
            w = World(r, store, now, [])
            try:
                yield w
            finally:
                for asked in store.requests():      # also ends a `grant` that still waits after a failure
                    store.deny_request(asked.id)
                for key in w.keys:
                    key.close()
        said = "\n".join(w.refusals).encode() + b"".join(p.read_bytes() for p in home.rglob("*") if p.is_file())
        assert b"access_request" in said or not w.secrets
        for secret in w.secrets:
            assert secret.encode() not in said and secret.replace("-", "").encode() not in said

    return start


class Page(Browser):
    """What the page does: it knows its handle and tag, and the code somebody types."""
    handle = tag = ""

    async def ask(self, **body) -> int:
        status, answer = await self.post("request", **body)
        if status == 200:
            assert set(answer) == {"request", "tag"}
            self.handle, self.tag = answer["request"], answer["tag"]
            assert re.fullmatch(r"[2-9A-HJKMNP-TV-Z]{5}", self.tag) and len(self.handle) == 43
            self.w.secrets.append(self.handle)
        return status

    async def type(self, code, **more) -> int:
        return (await self.post("grant", request=self.handle, code=code, **more))[0]

    async def look(self, handle=None) -> dict:
        cookie = [f"Cookie: __Host-luxe={self.token}"] if self.token else []
        status, _, raw = await self.w.r.raw(
            self.w.r.gated, f"Host: {SITE.host}", *cookie, f"X-Luxe-Request: {handle or self.handle}",
            target="/auth/state")
        assert status == 200
        return json.loads(raw)


def code_for(w: World, page: Page, **kw) -> str:
    row = next(r for r in w.store.requests() if r.tag == page.tag)
    code = w.store.grant_request(row.id, **kw).code
    w.secrets.append(code)
    return code


def luxe(*args):
    return CliRunner().invoke(main, ["webui", *args], catch_exceptions=False)


@pytest.fixture
def grant(monkeypatch):
    """`await grant(w, *args)`: `luxe webui grant` in a thread, waiting, and the code it made."""
    codes: list[str] = []
    real = Store.grant_request

    def grant_request(self, *args, **kw):
        made = real(self, *args, **kw)
        codes.append(made.code)
        return made

    monkeypatch.setattr(Store, "grant_request", grant_request)

    async def start(w, *args):
        had = len(codes)
        task = asyncio.create_task(asyncio.to_thread(luxe, "grant", *args))
        await until(lambda: len(codes) > had or task.done())
        assert not task.done(), task.result().output
        w.secrets.append(codes[-1])
        return task, codes[-1]

    return start


def process(*args) -> subprocess.Popen:
    """The command as somebody at the terminal runs it."""
    return subprocess.Popen([sys.executable, "-P", "-m", "luxe.cli", "webui", *args], text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            env={**os.environ, "PYTHONPATH": str(SRC), "PYTHONUNBUFFERED": "1"})


def read_code(p: subprocess.Popen) -> tuple[str, str]:
    """Everything up to the line that says it is waiting, and the code in it."""
    text = ""
    for line in p.stdout:
        text += line
        if "Ctrl-C here cancels" in line:
            return text, CODE.search(text)[1]
    raise AssertionError(text)


# --- the whole way in ---


@pytest.mark.parametrize("role", ["guest", "owner"])
def test_request_grant_code_session(granted, role):
    async def go():
        async with granted() as w:
            page = Page(w)
            assert (await w.r.get("/"))[0] == 303
            assert await page.ask() == 200
            assert (await page.look())["request"] == "pending"
            p = process("grant", *(["--owner", "--label", "my laptop"] if role == "owner" else []))
            try:
                text, code = await asyncio.to_thread(read_code, p)
                w.secrets.append(code)
                assert page.tag in text and HERE in text and page.handle not in text
                assert "Grant only a request whose tag you see in your own browser.\n" in text
                assert (await page.look())["request"] == "granted"
                assert await page.type(code.lower()) == 200     # as a phone may type it
                rest = (await asyncio.to_thread(p.communicate, timeout=20))[0]
            finally:
                p.kill()
            assert p.returncode == 0 and f"Logged in: {page.tag} as {role}" in rest

            state = await page.look()
            assert state == {"session": {"kind": "grant", "role": role}, "methods": ["grant"], "request": "gone"}
            assert (await w.r.get("/", page.token))[0] == 200
            ws = await w.r.ws(page.token)
            assert [c["argv"][3] for c in w.r.children()] == [role]     # the command chosen by the role
            await ws.close()

            login, = [r for r in w.store.read_audit().records if r["event"] == "login"]
            assert login["credential_id"] == GRANT_ID + page.tag and login["forwarded_for"] == HERE
            assert (login["role"], login.get("label")) == (role, "my laptop" if role == "owner" else None)

    run(go)


def test_the_cookie_ends_with_the_browser_and_the_check_leaves_it_alone(granted):
    async def go():
        async with granted() as w:
            page = Page(w)
            await page.ask()
            status, headers, _ = await w.r.post("/auth/grant", json.dumps(
                {"request": page.handle, "code": code_for(w, page)}).encode(), X_Forwarded_For=HERE)
            assert status == 200
            cookie = headers["set-cookie"]
            page.token = re.match(r"__Host-luxe=([\w-]{43}); ", cookie)[1]
            w.secrets.append(page.token)
            assert "max-age" not in cookie.lower() and "expires" not in cookie.lower()
            assert "HttpOnly" in cookie and "Secure" in cookie
            # The server ends logins whose key is gone from the store. This one never had a key there.
            await asyncio.sleep(0.3)
            assert (await w.r.get("/", page.token))[0] == 200
            w.store.end_all_sessions()
            await asyncio.sleep(0.3)
            assert (await w.r.get("/auth/state", page.token))[2].startswith(b'{"session": null')

    run(go)


@pytest.mark.parametrize("seconds", [12 * 3600 + 1, 2 * 3600 + 1])
def test_age_and_idleness_end_it(granted, seconds):
    async def go():
        async with granted() as w:
            page = Page(w)
            await page.ask()
            assert await page.type(code_for(w, page)) == 200
            if seconds > 3 * 3600:      # with a page open, only the age counts
                ws = await w.r.ws(page.token)
                w.r.clock.now += 11 * 3600
                await asyncio.sleep(0.2)
                assert (await w.r.get("/", page.token))[0] == 200
                w.r.clock.now += seconds - 11 * 3600
                assert (await closed(ws))[0] == 4401
            else:
                w.r.clock.now += seconds
            assert (await w.r.get("/ws", page.token))[0] == 401

    run(go)


# --- codes that do not count ---


def test_a_code_is_good_for_its_own_request_only(granted):
    """B holds the handle of his own request and learns A's code: nothing. It is a wrong try on B's."""
    async def go():
        async with granted() as w:
            a, b = Page(w), Page(w, THERE)
            await a.ask(), await b.ask()
            code = code_for(w, a, role="owner")
            assert await b.type(code) == 403                     # B has no code: there is nothing to try yet
            assert w.audited() == ["not-granted"]
            code_for(w, b)
            assert await b.type(code) == 403
            assert w.audited()[1:] == ["wrong-code"] and w.audited("access_failed") == ["wrong-code"]
            tries = {r["tag"]: r["wrong_codes"] for r in w.store._read_requests()}
            assert tries == {a.tag: 0, b.tag: 1}
            assert await a.type(code) == 200
            assert {json.loads(r)["error"] for r in w.refusals} == {GENERIC}

    run(go)


def test_a_code_works_once(granted):
    async def go():
        async with granted() as w:
            page = Page(w)
            await page.ask()
            code = code_for(w, page)
            answers = await asyncio.gather(*(page.type(code) for _ in range(4)))
            assert sorted(answers) == [200, 403, 403, 403]
            assert w.audited() == ["no-request"] * 3
            assert w.audited("access_closed") == ["used"] and not w.store.requests()

    run(go)


def test_five_wrong_codes_end_the_request(granted):
    async def go():
        async with granted() as w:
            page, other = Page(w), Page(w, THERE)
            await page.ask(), await other.ask()
            code_for(w, page)
            for n in range(1, 5):
                assert await page.type("2222-2222-2222") == 403
                assert json.loads((w.store.folder / "requests.json").read_text())["requests"][0]["wrong_codes"] == n
            code = code_for(w, page)            # a second code does not give five new tries
            assert await page.type("2222-2222-2222") == 403
            assert await page.type(code) == 403
            assert (await page.look())["request"] == "gone"
            assert w.audited("access_closed") == ["too-many-wrong-codes"] and w.audited()[-1] == "no-request"
            assert await other.type(code_for(w, other)) == 200

    run(go)


def test_a_request_lasts_ten_minutes(granted):
    async def go():
        async with granted(clock=True) as w:
            page = Page(w)
            await page.ask()
            code = code_for(w, page)
            w.store._wall.now += REQUEST_TTL_S - 1
            assert (await page.look())["request"] == "granted"
            w.store._wall.now += 1
            assert (await page.look())["request"] == "gone" and not w.store.requests()
            assert await page.type(code) == 403
            assert w.audited() == ["no-request"] and w.audited("access_closed") == ["expired"]
            assert not w.store._read_requests()

    run(go)


@pytest.mark.parametrize("change", [{"role": "owner"}, {"label": "x"}, {"tag": "AAAAA"}, {"code": None}, {"code": 5},
                                    {"request": ["a"]}])
def test_the_page_can_say_nothing_else(granted, change):
    async def go():
        async with granted() as w:
            page = Page(w)
            await page.ask()
            code = code_for(w, page)
            assert (await page.post("grant", **{"request": page.handle, "code": code, **change}))[0] in (400, 403)
            assert not w.store._read_requests()[0]["wrong_codes"] and page.token is None
            assert await page.ask(role="owner") in (400, 403) and len(w.store.requests()) == 1
            assert await page.type(code) == 200
            assert (await page.look())["session"]["role"] == "guest"

    run(go)


def test_a_grant_is_no_way_to_enroll_a_key(granted):
    async def go():
        async with granted(login="both") as w:
            page = Page(w)
            await page.ask()
            code = code_for(w, page, role="owner")
            assert (await page.post("enroll/start", code=code, kind="hardware", label="k"))[0] == 403
            w.window()
            assert (await page.post("enroll/start", code=code, kind="hardware", label="first"))[0] == 403
            assert await page.type(code) == 200     # with an owner session, still none
            for handle in (page.handle, page.token):
                assert (await page.post("enroll/options", grant=handle))[0] == 403
                assert (await page.post("enroll/authorize", grant=handle, cid="x", id="x", authenticatorData="x",
                                        clientDataJSON="x", signature="x"))[0] in (400, 403)
            assert not w.store.load()

    run(go)


# --- limits ---


def test_a_flood_does_not_keep_the_owner_out(granted):
    async def go():
        async with granted() as w:
            mine = Page(w)
            assert await mine.ask() == 200
            assert await Page(w).ask() == 200
            assert await Page(w).ask() == 429                   # the third from one address
            assert w.audited()[-1] == "rate-limited"
            for n in range(6):
                assert await Page(w, f"127.0.1.{n // 2}").ask() == 200
            tags = [r.tag for r in w.store.requests()]
            assert len(set(tags)) == 8
            assert await Page(w, "127.0.2.1").ask() == 429      # the ninth in all
            assert w.audited()[-1] == "requests-full"
            assert [r.tag for r in w.store.requests()] == tags
            assert await mine.type(code_for(w, mine, role="owner")) == 200
            assert await Page(w, "127.0.2.1").ask() == 200      # its place is free again

    run(go)


def test_an_address_that_keeps_failing_waits(granted):
    async def go():
        async with granted() as w:
            page = Page(w)
            await page.ask()
            for _ in range(20):
                assert await page.type("2222-2222-2222") == 403
            assert await page.type("2222-2222-2222") == 429 and await Page(w).ask() == 429
            other = Page(w, THERE)
            assert await other.ask() == 200 and await other.type(code_for(w, other)) == 200

    run(go)


def test_ipv6_neighbours_count_as_one():
    store = Store()
    for n in (1, 2):
        store.add_request(address=f"2001:db8::{n}", browser="Firefox")
    with pytest.raises(RequestRefused, match="rate-limited"):
        store.add_request(address="2001:db8::3", browser="Firefox")
    store.add_request(address="2001:db8:0:1::3", browser="Firefox")


# --- what the store keeps ---


def test_the_file_holds_hashes_and_is_private():
    store = Store()
    handle, asked = store.add_request(address=HERE, browser="Firefox on Linux")
    made = store.grant_request(asked.id, role="owner", label="me")
    name = store.folder / "requests.json"
    assert name.stat().st_mode & 0o777 == 0o600
    row, = json.loads(name.read_text())["requests"]
    assert set(row) == {"id", "handle_sha256", "tag", "address", "browser", "opened_at", "opened_mono", "expires_at",
                        "expires_mono", "wrong_codes", "grant"}
    assert set(row["grant"]) == {"id", "role", "label", "salt", "code_sha256"}
    assert row["handle_sha256"] == hashlib.sha256(handle.encode()).hexdigest()
    for secret in (handle, made.code, made.code.replace("-", "")):
        assert secret not in name.read_text() and secret not in (store.folder / "audit.jsonl").read_text()
    for row_change in ({"wrong_codes": -1}, {"tag": "aaaaa"}, {"grant": {"role": "admin"}}, {"more": 1}):
        name.write_text(json.dumps({"v": 1, "requests": [{**row, **row_change}]}))
        with pytest.raises(store_mod.StoreUntrusted):
            store.requests()


@pytest.mark.parametrize("agent,name", [
    (LAPTOP, "Chrome on Mac"),
    ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Version/18.0 Mobile/15E148 Safari/604.1", "Safari on iPhone"),
    ("Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0", "Firefox on Linux"),
    ("[2J grant ALL " + "A" * 3000, "unknown browser"), (None, "unknown browser")])
def test_the_browser_is_named_in_our_words(granted, agent, name):
    async def go():
        async with granted() as w:
            status, _, raw = await w.r.post("/auth/request", User_Agent=agent)
            assert status == 200
            w.secrets.append(json.loads(raw)["request"])
            assert [r.browser for r in w.store.requests()] == [name]

    run(go)


# --- the command line ---


def test_grant_without_a_request(granted):
    assert (res := luxe("grant")).exit_code == 1 and "No request is waiting" in res.output
    assert (res := luxe("grant", "ABCDE")).exit_code == 1 and "no request with the tag 'ABCDE'" in res.output
    assert luxe("grant", "--deny", "ABCDE").exit_code == 1
    for args in (("--deny",), ("--deny", "ABCDE", "--owner"), ("--deny", "ABCDE", "--label", "x")):
        assert luxe("grant", *args).exit_code == 2
    assert "No request is waiting" in luxe("requests").output
    assert not (Store().folder / "requests.json").exists()       # nothing was approved ahead of time


def test_several_requests_need_a_tag_and_deny_removes_one(granted, grant):
    async def go():
        async with granted() as w:
            a, b = Page(w), Page(w, THERE)
            await a.ask(), await b.ask()
            before = (w.store.folder / "requests.json").read_bytes()
            listed = luxe("requests")
            assert listed.exit_code == 0 and a.tag in listed.output and THERE in listed.output
            res = luxe("grant")
            assert res.exit_code == 2 and a.tag in res.output and b.tag in res.output and "say which TAG" in res.output
            assert "code:" not in res.output
            assert luxe("grant", a.tag, "--label", " x").exit_code == 2
            assert (w.store.folder / "requests.json").read_bytes() == before
            task, code = await grant(w, b.tag.lower())
            res = luxe("grant", "--deny", b.tag)
            assert res.exit_code == 0 and f"Removed: {b.tag}" in res.output
            res = await task
            assert res.exit_code == 1 and "was denied" in res.output
            assert await b.type(code) == 403 and [r.tag for r in w.store.requests()] == [a.tag]
            for output in (listed.output, res.output):
                assert a.handle not in output and b.handle not in output

    run(go)


def test_ctrl_c_withdraws_the_code(granted):
    async def go():
        async with granted() as w:
            page = Page(w)
            await page.ask()
            p = process("grant", page.tag)
            try:
                _, code = await asyncio.to_thread(read_code, p)
                w.secrets.append(code)
                p.send_signal(signal.SIGINT)
                rest = (await asyncio.to_thread(p.communicate, timeout=20))[0]
            finally:
                p.kill()
            assert p.returncode == 130 and "Cancelled: the code no longer works." in rest
            assert await page.type(code) == 403 and w.audited() == ["not-granted"]
            assert await page.type(code_for(w, page)) == 200        # the request itself was not the problem

    run(go)


def test_grant_says_how_it_ended(granted, grant, monkeypatch):
    async def go():
        async with granted() as w:
            page = Page(w)
            await page.ask()
            first = process("grant")        # not in a thread: two would share one captured stdout
            try:
                _, old = await asyncio.to_thread(read_code, first)
                w.secrets.append(old)
                second, _ = await grant(w, "--owner")
                rest = (await asyncio.to_thread(first.communicate, timeout=20))[0]
            finally:
                first.kill()
            assert first.returncode == 1 and "taken over" in rest
            assert await page.type(old) == 403
            for _ in range(4):
                await page.type("2222-2222-2222")
            res = await second
            assert res.exit_code == 1 and "five wrong codes" in res.output
            assert "had a code already" in res.output and "OWNER session" in res.output

            # The code is right, but there is no room for the login.
            monkeypatch.setattr(commands, "LOGIN_SECONDS", 0.2)
            page = Page(w, THERE)
            await page.ask()
            task, code = await grant(w)
            w.r.sessions._max_sessions = 0
            assert await page.type(code) == 429
            res = await task
            assert res.exit_code == 1 and "the login failed" in res.output

    run(go)


def test_grant_sees_the_request_expire(granted, monkeypatch):
    def on_sleep(_seconds):
        name = Store().folder / "requests.json"
        obj = json.loads(name.read_text())
        for row in obj["requests"]:
            row["expires_at"], row["expires_mono"] = row["opened_at"], row["opened_mono"]
        name.write_text(json.dumps(obj))

    Store().add_request(address=None, browser="Firefox")
    monkeypatch.setattr(commands, "_sleep", on_sleep)
    res = luxe("grant")
    assert res.exit_code == 1 and "has expired" in res.output


# --- which methods are on ---


def routes(w) -> set[str]:
    return {r.resource.canonical for r in w.r.ui._runners[1].app.router.routes()
            if r.resource.canonical.startswith("/auth/")} - {"/auth/logout", "/auth/state"}


GRANT_ROUTES = {"/auth/request", "/auth/grant"}
KEY_ROUTES = {"/auth/login", "/auth/login/options", "/auth/enroll/start", "/auth/enroll/authorize",
              "/auth/enroll/options", "/auth/enroll/finish"}


def test_by_default_a_key_opens_nothing(granted):
    async def go():
        from luxe.webui import serve
        assert serve.WebUI.__init__.__kwdefaults__["login"] == "grant"
        async with granted() as w:
            w.store.add(credential_id=KEY_A, x=X, y=Y, counter=5, label="key", kind="hardware", rp_id=SITE.rp_id)
            w.window()
            assert routes(w) == GRANT_ROUTES
            for route in KEY_ROUTES:
                assert (await w.r.post(route, b'{"with": "key"}'))[0] == 401
            _, _, raw = await w.r.get("/auth/state")
            assert json.loads(raw) == {"session": None, "methods": ["grant"], "request": None}
            await Page(w).ask()

    run(go)


def test_login_key_has_no_grant(granted):
    async def go():
        async with granted(login="key") as w:
            assert routes(w) == KEY_ROUTES
            for route in GRANT_ROUTES:
                assert (await w.r.post(route))[0] == 401
            assert set(json.loads((await w.r.get("/auth/state"))[2])) == {"session", "enrolled", "window"}
            assert b"request-access" not in (await w.r.get("/login"))[2] and not w.store.requests()

    run(go)


def test_login_both(granted):
    async def go():
        async with granted(login="both") as w:
            assert routes(w) == GRANT_ROUTES | KEY_ROUTES
            browser, key = await w.first_key()
            assert await browser.login(key) == 200
            page = Page(w)
            await page.ask()
            assert await page.type(code_for(w, page)) == 200
            state = await page.look()
            assert state["methods"] == ["grant", "key"] and state["enrolled"]["key"]
            kinds = [json.loads((await w.r.get("/auth/state", t))[2])["session"]["kind"]
                     for t in (browser.token, page.token)]
            assert kinds == ["hardware", "grant"]

    run(go)


def test_the_option(monkeypatch):
    from luxe.cli import webui as cli
    from luxe.webui import serve

    seen = []

    class Stop(Exception):
        pass

    def init(self, **kw):
        seen.append(kw.get("login"))
        raise Stop

    monkeypatch.setattr(serve.WebUI, "__init__", init)
    url = ("--public-url", "https://chat.example.com")
    for args in ((), ("--login", "key"), ("--login", "both"), ("--login", "grant")):
        with contextlib.suppress(Stop):
            CliRunner().invoke(main, ["webui", *url, *args], catch_exceptions=False)
    assert seen == ["grant", "key", "both", "grant"]
    assert luxe("--login", "key").exit_code == 2 and luxe(*url, "--login", "password").exit_code == 2
    assert cli.GATED_CHILD == "luxe.webui.child"


# --- what ends the login, and what does not ---


APP = r'''
import os, sys, tempfile, threading
from pathlib import Path
from luxe.chat import slots
from tests.test_chat_tui import _FakeBackend, _make_app
from luxe.webui import child
slots.Backend = _FakeBackend
child.install()
app = _make_app(Path(tempfile.mkdtemp(dir=os.environ["HOME"])))
Path(sys.argv[1], str(os.getpid())).write_text('{"pids": [%d], "argv": []}' % os.getpid())
if sys.argv[2] == "crash":
    def boom(): raise RuntimeError("crashed")
    threading.Timer(2.0, app.call_later, (boom,)).start()
app.run()
'''


@pytest.fixture
def chat(granted, tmp_path, home, monkeypatch):
    """A granted login with the real chat app behind its page."""
    script = tmp_path / "app.py"
    script.write_text(APP)
    monkeypatch.setenv("PYTHONPATH", f"{SRC}{os.pathsep}{SRC.parent}")

    @contextlib.asynccontextmanager
    async def start(mode="normal", **kw):
        home.mkdir(exist_ok=True)
        command = shlex.join([sys.executable, str(script), str(tmp_path / "children"), mode])
        async with granted(command_for=lambda record, role: command, **kw) as w:
            page = Page(w)
            await page.ask()
            assert await page.type(code_for(w, page)) == 200
            ws = await w.r.ws(page.token, wait=False)
            screen = b""
            while len(screen) < 2000:       # it has drawn itself
                msg = await ws.receive(timeout=30)
                assert isinstance(msg.data, (bytes, str)), msg
                screen += msg.data if isinstance(msg.data, bytes) else msg.data.encode()
            yield w, page, ws

    return start


async def still_in(w, page) -> bool:
    await asyncio.sleep(0.2)        # two rounds of the server's own check
    return (await w.r.get("/", page.token))[0] == 200


@pytest.mark.parametrize("keys", ["/quit\r", "\x04", "\x11"], ids=["quit", "ctrl-d", "ctrl-q"])
def test_leaving_the_chat_ends_the_login(chat, keys):
    async def go():
        async with chat() as (w, page, ws):
            other = Page(w, THERE)
            await other.ask()
            assert await other.type(code_for(w, other)) == 200
            await asyncio.sleep(0.5)
            await ws.send_json(["stdin", keys])
            assert (await closed(ws))[0] == 4401
            assert (await w.r.get("/", page.token))[0] == 303
            assert (await w.r.get("/ws", page.token))[0] == 401
            assert (await page.look())["session"] is None
            assert await still_in(w, other)         # nobody else's

    run(go)


@pytest.mark.parametrize("how", ["crash", "SIGTERM", "SIGKILL", "closed", "dropped"])
def test_nothing_else_ends_it(chat, how):
    async def go():
        async with chat("crash" if how == "crash" else "normal") as (w, page, ws):
            pid, = w.r.children()[0]["pids"]
            if how == "closed":
                await ws.close()
            elif how == "dropped":          # no close frame, as from a phone that went to sleep
                ws._response.connection.transport.abort()
            else:
                if how != "crash":
                    os.kill(pid, getattr(signal, how))
                assert await closed(ws) == (1000, "the session ended")
            await until(lambda: not alive(pid))
            assert await still_in(w, page)
            await (await w.r.ws(page.token, wait=False)).close()

    run(go)


def test_the_rule_can_be_turned_off(chat):
    async def go():
        async with chat(end_login_on_quit=False) as (w, page, ws):
            await asyncio.sleep(0.5)
            await ws.send_json(["stdin", "\x11"])
            assert await closed(ws) == (1000, "the session ended")
            assert await still_in(w, page)

    run(go)


SAYS_QUIT = CHILD.replace('send(b"D", b"hello")', 'send(b"D", b"hello")\nsend(b"M", b\'{"type": "luxe_user_quit"}\')\nsys.exit()')


def test_a_login_with_a_key_outlives_a_quit(granted, tmp_path):
    async def go():
        script = tmp_path / "says_quit.py"
        script.write_text(SAYS_QUIT)
        command = shlex.join([sys.executable, str(script), "normal", str(tmp_path / "children")])
        async with granted(login="both", command_for=lambda record, role: command) as w:
            token = w.r.sessions.issue(KEY_A, "hardware")
            w.store.add(credential_id=KEY_A, x=X, y=Y, counter=5, label="key", kind="hardware", rp_id=SITE.rp_id)
            assert await closed(await w.r.ws(token)) == (1000, "the session ended")
            assert (await w.r.get("/", token))[0] == 200
            page = Page(w)
            await page.ask()
            assert await page.type(code_for(w, page)) == 200
            assert (await closed(await w.r.ws(page.token)))[0] == 4401

    run(go)


# --- the page ---


@pytest.mark.parametrize("login", ["grant", "both"])
def test_the_login_page(granted, login):
    async def go():
        async with granted(login=login) as w:
            status, headers, body = await w.r.get("/login")
            policy = headers["content-security-policy"]
            assert status == 200 and "script-src 'self';" in policy and "unsafe-inline" not in policy
            page = _Page(body.decode())
            assert not page.bad and "request-access" in page.ids and ("login" in page.ids) == (login == "both")
            theme = ["/theme/theme.css", "/theme/theme.js"]  # what is in them: test_webui_theme.py
            assert sorted(page.links) == [f"/login/static/{n}" for n in ("grant.js", "login.css", "login.js")] + theme
            script = ""
            for link in sorted(set(page.links) - set(theme)):
                status, headers, raw = await w.r.get(link)
                assert status == 200 and headers["content-security-policy"] == policy
                assert not re.search(r"(?i)https?:|wss?:|[\"'(]//|@import|url\(", raw.decode())
                script += raw.decode() if link.endswith("grant.js") else ""
            assert not re.search(r"innerHTML|outerHTML|insertAdjacent|document\.write|eval\(|Function\(", script)
            assert set(re.findall(r"\$\('([\w-]+)'\)", script)) - {"login"} <= page.ids
            assert set(re.findall(r"'(/auth/[\w/-]+)'", script)) == GRANT_ROUTES | {"/auth/state"}

    run(go)
