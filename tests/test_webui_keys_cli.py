"""`luxe webui keys add|list|revoke`, `logout-all` and `check`, against the real gated server where one matters."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("textual_serve")

from click.testing import CliRunner  # noqa: E402

from luxe.cli import main  # noqa: E402
from luxe.webui import commands  # noqa: E402
from luxe.webui.store import CounterRefused, Store, WindowRefused  # noqa: E402
from tests.softkey import b64u  # noqa: E402
from tests.test_webui_auth import World, Browser, run, world  # noqa: E402, F401
from tests.test_webui_gate import no_secrets_in_logs, rig, until  # noqa: E402, F401
from tests.test_webui_store import KEY_A, KEY_B, X, Y  # noqa: E402

SRC = Path(commands.__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(commands, "POLL_SECONDS", 0.02)
    return tmp_path / "home"


@pytest.fixture
def codes(monkeypatch) -> list[str]:
    """The codes `keys add` prints, as soon as the window is open."""
    seen: list[str] = []
    real = Store.open_window

    def open_window(self, *args, **kw):
        opened = real(self, *args, **kw)
        seen.append(opened.code)
        return opened

    monkeypatch.setattr(Store, "open_window", open_window)
    return seen


def luxe(*args):
    return CliRunner().invoke(main, ["webui", *args], catch_exceptions=False)


def put(cred_id=KEY_A, label="key", kind="hardware", **kw):
    return Store().add(credential_id=cred_id, x=X, y=Y, counter=5, label=label, kind=kind, rp_id="example.com", **kw)


async def add(w: World, codes: list[str], *args) -> tuple[asyncio.Task, str]:
    """`keys add` in a thread, waiting; and its code."""
    had = len(codes)
    task = asyncio.create_task(asyncio.to_thread(luxe, "keys", "add", *args))
    await until(lambda: len(codes) > had or task.done())
    assert not task.done(), task.result().output
    w.secrets.append(codes[-1])
    return task, codes[-1]


def test_add_waits_for_the_whole_ceremony(world, codes):  # noqa: F811
    async def go():
        async with world() as w:
            w.r.ui.gated.store = w.auth.store = w.store = Store()       # the folder the command line uses
            b, key = Browser(w), w.key()
            task, code = await add(w, codes, "--label", "first")
            assert (await b.enroll(code, key))[0] == 200
            res = await task
            assert res.exit_code == 0, res.output
            assert code in res.output and f"Enrolled: {b64u(key.id)[:12]}...  first  (hardware, guest)" in res.output

            task, code = await add(w, codes, "--device", "--owner", "--label", "phone")
            assert (await b.enroll(code, w.key(), "device", "phone", touch=key))[0] == 200
            res = await task
            assert res.exit_code == 0, res.output
            assert "phone  (device, owner)" in res.output and "OWNER role" in res.output

            task, code = await add(w, codes, "--recover", "--label", "new")
            assert (await b.enroll(code, w.key(), label="new"))[0] == 200
            res = await task
            assert res.exit_code == 0 and "RECOVERY" in res.output and "revoke the lost key" in res.output

    run(go)


def test_add_says_why_nothing_was_enrolled(monkeypatch, codes):
    def on_sleep(action):
        monkeypatch.setattr(commands, "_sleep", lambda seconds: action())
        return luxe("keys", "add", "--label", "k")

    def wrong():
        with pytest.raises(WindowRefused):
            Store().consume_window("no", "hardware", "k")

    assert "five wrong codes" in (res := on_sleep(wrong)).output and res.exit_code == 1
    res = on_sleep(lambda: Store().open_window("hardware", "k"))
    assert "another `keys add`" in res.output and res.exit_code == 1
    assert "still open" in on_sleep(Store().close_window).output
    monkeypatch.setattr(commands, "CEREMONY_SECONDS", 0.0)
    res = on_sleep(lambda: Store().consume_window(codes[-1], "hardware", "k"))
    assert "was accepted" in res.output and "not finished" in res.output and res.exit_code == 1
    assert Store().peek_window() is None


def test_add_waits_for_the_record_of_a_code_that_was_just_used(monkeypatch, codes):
    """The server removes the window, then writes why. `keys add` may look between the two."""
    import threading

    monkeypatch.setattr(commands, "CEREMONY_SECONDS", 0.0)
    server, removed = Store(), threading.Event()
    real = server._append

    def slow(event, **kw):
        removed.set()
        time.sleep(0.3)
        real(event, **kw)

    monkeypatch.setattr(server, "_append", slow)
    users = []

    def use(_seconds):
        users.append(threading.Thread(target=server.consume_window, args=(codes[-1], "hardware", "k")))
        users[-1].start()
        assert removed.wait(5)

    monkeypatch.setattr(commands, "_sleep", use)
    res = luxe("keys", "add", "--label", "k")
    users[0].join()
    assert "was accepted" in res.output, res.output


def test_ctrl_c_closes_the_window(home):
    p = subprocess.Popen([sys.executable, "-P", "-m", "luxe.cli", "webui", "keys", "add", "--label", "k"],
                         env={**os.environ, "PYTHONPATH": str(SRC), "PYTHONUNBUFFERED": "1"},
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        for line in p.stdout:
            if "Ctrl-C" in line:
                break
        assert Store().peek_window() is not None
        time.sleep(0.3)
        p.send_signal(signal.SIGINT)
        rest = p.communicate(timeout=20)[0]
    finally:
        p.kill()
    assert p.returncode == 130 and "no longer works" in rest and "Traceback" not in rest
    assert Store().peek_window() is None


def test_usage_errors_open_no_window():
    for args in (["--owner", "--label", "x"], ["--recover", "--device", "--label", "x"], [], ["--label", ""],
                 ["--device", "--label", "x"]):     # the last: no security key to touch yet
        assert luxe("keys", "add", *args).exit_code == 2, args
    assert Store().peek_window() is None


def test_list_and_revoke():
    assert "No key is enrolled" in luxe("keys", "list").output
    put("QUFBQUFBQUFBQUFBQUFBQQ", "blue")
    put(KEY_B, "phone", "device", role="owner")
    with pytest.raises(CounterRefused):
        Store().bump_counter(KEY_B, 1)
    res = luxe("keys", "list")
    assert res.stderr.startswith("Note: login with a key is off unless the server was started with --login key")
    lines = res.stdout.splitlines()
    assert lines[0].split() == ["ID", "LABEL", "KIND", "ROLE", "SITE", "ENROLLED"]
    assert lines[1].split()[:5] == ["QUFBQUFBQUFB...", "blue", "hardware", "guest", "example.com"]
    assert lines[2].split()[:4] == [KEY_B, "phone", "device", "owner"] and "WARNING" in lines[2]

    put("QUFBQUFBQUFBQkJC", "green")
    assert "2 keys begin" in (res := luxe("keys", "revoke", "QUFBQUFBQUFB...")).output and res.exit_code == 2
    for nobody in ("zzz", "", "..."):
        assert luxe("keys", "revoke", nobody).exit_code == 2
    assert len(Store().load()) == 3
    assert "Revoked: QUFBQUFBQUFB...  green" in luxe("keys", "revoke", "QUFBQUFBQUFBQk").output
    assert "--recover" in luxe("keys", "revoke", "QUFB").output
    assert set(Store().load()) == {KEY_B}
    put("-_-_", "dashes")       # an id can look like an option
    assert luxe("keys", "revoke", "-_").exit_code == 0


def test_a_damaged_store_is_one_line(home):
    put()
    (home / ".luxe" / "webui" / "credentials.json").write_text("{}")
    res = luxe("keys", "list")
    assert res.exit_code == 1 and len(res.output.splitlines()) == 2     # the note about `--login`, and this


def test_logout_all_ends_the_sessions_of_a_running_server(world):  # noqa: F811
    async def go():
        async with world() as w:
            w.r.ui.gated.store = w.auth.store = w.store = Store()
            b, key = await w.first_key()
            assert await b.login(key) == 200
            ws = await w.r.ws(b.token)
            assert (await asyncio.to_thread(luxe, "logout-all")).exit_code == 0
            assert (await ws.receive(timeout=5)).data == 4401
            assert (await w.r.get("/", b.token))[0] == 303
            assert w.store.read_audit().records[-1]["event"] == "logout_all"

    run(go)


def test_check_tells_the_ports_apart(rig, monkeypatch):  # noqa: F811
    async def go():
        async with rig() as r:
            def check(port):
                monkeypatch.setattr(commands, "_health_url", lambda url: f"http://127.0.0.1:{port}/healthz")
                return asyncio.to_thread(luxe, "check", "https://chat.example.com")

            res = await check(r.local)
            assert res.exit_code == 1 and "LOCAL PORT" in res.output
            res = await check(r.gated)      # not through a proxy, so it has the wrong Host
            assert res.exit_code == 1 and "421" in res.output
            # The refusal of a proxied request names the local port too.
            status, _, body = await r.raw(r.local, f"Host: 127.0.0.1:{r.local}", "Via: x", target="/healthz")
            assert status == 403 and b"local port of luxe webui" in body

    run(go)


def test_check_answers(monkeypatch):
    """Other things that can answer at the public URL."""
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            status, body = {"/ok": (200, b'{"listener": "gated"}'), "/other": (200, b"<html>"),
                            "/list": (200, b"[]"), "/moved": (302, b""),
                            "/proxied": (403, b"this is the local port of luxe webui: ...")}[self.path]
            self.send_response(status)
            self.send_header("Location", "/ok")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        assert commands.probe(base + "/ok") is None
        assert "LOCAL PORT" in commands.probe(base + "/proxied")
        assert "something else" in commands.probe(base + "/other") and commands.probe(base + "/list")
        assert "302" in commands.probe(base + "/moved")
        monkeypatch.setattr(commands, "_health_url", lambda url: base + "/ok")
        assert luxe("check", "https://chat.example.com").exit_code == 0
    finally:
        server.shutdown()
        server.server_close()
    assert "not reachable" in commands.probe(base + "/ok")
    monkeypatch.undo()
    assert luxe("check", "http://chat.example.com").exit_code == 2


def test_server_options_do_not_mix_with_the_key_commands():
    assert luxe("--port", "9000", "keys", "list").exit_code == 2
    assert luxe("keys").exit_code in (0, 2) and "revoke" in luxe("keys").output
    assert luxe("keys", "nonsense").exit_code == 2
    assert "keys add" in luxe("--help").output
