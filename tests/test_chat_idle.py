"""The idle setting (`/idle`, the site `webui:` section, the doctor row).

The admin API is a fake behind `httpx.MockTransport`; nothing here reaches a
server.
"""

from __future__ import annotations

import io
import json

import httpx
import pytest
from rich.console import Console

import luxe.chat.commands as cmd
import luxe.chat.slots as slots_mod
from luxe import modelstore as ms
from luxe import sitefile
from luxe.chat import cmd_idle
from luxe.chat import doctor as doctor_mod
from luxe.chat.session import ChatSession
from luxe.config import PipelineConfig, RoleConfig, WebuiConfig

URL = "http://127.0.0.1:8000"


class FakeAdmin:
    """oMLX's admin routes, as read from the installed server."""

    def __init__(self, seconds: int | None = 1800, ttl: dict | None = None):
        self.seconds = seconds
        self.ttl = ttl or {}
        self.posts: list[dict] = []
        self.requests: list[tuple[str, str]] = []
        self.refuse_post = 0       # HTTP status to answer a POST with
        self.refuse_login = 0
        self.down = False
        self.deaf = False          # accepts a POST and changes nothing
        self.models_broken = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        method, route = request.method, request.url.path
        self.requests.append((method, route))
        if route == "/admin/api/login":
            return (httpx.Response(self.refuse_login, json={"detail": "no"})
                    if self.refuse_login else
                    httpx.Response(200, json={"success": True}))
        if route == "/admin/api/global-settings" and method == "GET":
            return httpx.Response(200, json={
                "idle_timeout": {"idle_timeout_seconds": self.seconds}})
        if route == "/admin/api/global-settings":
            if self.refuse_post:
                return httpx.Response(self.refuse_post,
                                      json={"detail": "refused by the server"})
            body = json.loads(request.content)
            self.posts.append(body)
            if not self.deaf:
                self.seconds = body["idle_timeout_seconds"]
            return httpx.Response(200, json={"success": True, "message": "ok",
                                             "runtime_applied": []})
        if route == "/admin/api/models" and not self.models_broken:
            return httpx.Response(200, json={"models": [
                {"id": m, "settings": {"ttl_seconds": t}}
                for m, t in self.ttl.items()] + [{"id": "Plain"}]})
        return httpx.Response(404, json={"detail": "Not Found"})


def _admin(fake: FakeAdmin) -> ms.OmlxAdmin:
    a = ms.OmlxAdmin(base_url=URL, api_key="k")
    a._client = httpx.Client(base_url=URL,
                             transport=httpx.MockTransport(fake.handle))
    return a


@pytest.fixture
def fake(monkeypatch):
    server = FakeAdmin()
    monkeypatch.setattr(cmd_idle, "open_admin", lambda slots: _admin(server))
    return server


@pytest.fixture
def ctx(tmp_path):
    cfg = PipelineConfig(models={"monolith": "Champ"},
                         roles={"monolith": RoleConfig(model_key="monolith")})
    out = io.StringIO()
    c = cmd.CommandContext(
        console=Console(file=out, force_terminal=False, width=200),
        session=ChatSession(repo_path=str(tmp_path)),
        slots=slots_mod.SlotManager(cfg))
    c._out = out
    return c


def _run(ctx, line: str) -> str:
    ctx._out.seek(0)
    ctx._out.truncate()
    assert cmd.dispatch(line, ctx).handled
    return ctx._out.getvalue()


# -- the admin client --------------------------------------------------------

@pytest.mark.parametrize("stored, seconds", [(1800, 1800), (None, None), (0, None)])
def test_reading_the_value(stored, seconds):
    got = _admin(FakeAdmin(stored)).idle_timeout()
    assert got.seconds == seconds and got.per_model == {}


def test_reading_per_model_overrides():
    got = _admin(FakeAdmin(1800, {"Champ": 600, "Other": None})).idle_timeout()
    assert got.per_model == {"Champ": 600}


def test_overrides_that_cannot_be_read_are_unknown_not_empty():
    fake = FakeAdmin()
    fake.models_broken = True
    got = _admin(fake).idle_timeout()
    assert got.seconds == 1800 and got.per_model is None


@pytest.mark.parametrize("value", [1800, None])
def test_setting_the_value_sends_the_flat_key(value):
    fake = FakeAdmin(60)
    _admin(fake).set_idle_timeout(value)
    assert fake.posts == [{"idle_timeout_seconds": value}]


@pytest.mark.parametrize("value", [0, 59, -60, True, "600", 60.5])
def test_a_value_the_server_would_not_take_is_never_sent(value):
    fake = FakeAdmin()
    with pytest.raises(ms.ModelStoreError):
        _admin(fake).set_idle_timeout(value)
    assert fake.requests == []


@pytest.mark.parametrize("body", [{}, {"idle_timeout": None}, [],
                                  {"idle_timeout": {"idle_timeout_seconds": "x"}}])
def test_an_answer_without_the_value_is_an_error_not_off(body):
    a = _admin(FakeAdmin())
    a._client = httpx.Client(base_url=URL, transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json=body)))
    with pytest.raises(ms.ModelStoreError):
        a.idle_timeout()


# -- /idle -------------------------------------------------------------------

def test_idle_is_registered_and_in_help(ctx):
    assert "/idle" in cmd._build_handlers()
    assert "/idle" in [row[0] for row in cmd._HELP_ROWS]
    assert "--force" in next(a for n, a, _ in cmd._HELP_ROWS if n == "/unload")


@pytest.mark.parametrize("stored, shown", [
    (1800, "idle unload: 30 min"), (None, "idle unload: OFF"),
    (90, "idle unload: 90 s")])
def test_show(ctx, fake, stored, shown):
    fake.seconds = stored
    out = _run(ctx, "/idle")
    assert shown in out and cmd_idle.SCOPE in out
    assert fake.posts == []


def test_show_names_the_override_of_a_session_model(ctx, fake):
    fake.ttl = {"Champ": 600, "Unused": 120}
    out = _run(ctx, "/idle")
    assert "Champ: 10 min" in out and "Unused" not in out


@pytest.mark.parametrize("line, seconds, new", [
    ("/idle on", 1800, "30 min"), ("/idle 1", 60, "1 min"),
    ("/idle 1440", 86400, "1440 min"), ("/idle off", None, "OFF"),
    ("/idle OFF", None, "OFF")])
def test_a_change_prints_old_new_and_the_scope(ctx, fake, line, seconds, new):
    fake.seconds = 300
    out = _run(ctx, line)
    assert fake.posts == [{"idle_timeout_seconds": seconds}]
    assert f"idle unload: 5 min -> {new}" in out and cmd_idle.SCOPE in out


@pytest.mark.parametrize("line", ["/idle 0", "/idle 1441", "/idle -5",
                                  "/idle 1.5", "/idle soon", "/idle on off",
                                  "/idle ²"])
def test_out_of_bounds_and_nonsense_are_usage(ctx, fake, line):
    out = _run(ctx, line)
    assert "Usage: /idle" in out and fake.requests == []


def test_a_browser_session_is_show_only(ctx, fake):
    ctx.slots.unload_policy = "server"
    for line in ("/idle off", "/idle on", "/idle 5"):
        out = _run(ctx, line)
        assert "browser session" in out and len(out.strip().splitlines()) == 1
    assert fake.posts == []
    assert "idle unload: 30 min" in _run(ctx, "/idle")


@pytest.mark.parametrize("engine", ["llama-server", "openrouter"])
def test_another_engine_has_no_such_setting(ctx, fake, monkeypatch, engine):
    monkeypatch.setattr(ctx.slots, "is_omlx", lambda: False)
    monkeypatch.setattr(ctx.slots, "engine_label", lambda: engine)
    for line in ("/idle", "/idle off"):
        out = _run(ctx, line)
        assert engine in out and "no such setting" in out
    assert fake.requests == []


@pytest.mark.parametrize("line", ["/idle", "/idle off"])
@pytest.mark.parametrize("fault, words", [
    ("down", "unreachable"), ("refuse_login", "rejected the API key")])
def test_an_admin_api_that_cannot_be_used(ctx, fake, line, fault, words):
    setattr(fake, fault, 401 if fault == "refuse_login" else True)
    out = _run(ctx, line)
    assert words in out and "nothing changed" in out
    assert fake.posts == []


def test_a_refused_change(ctx, fake):
    fake.refuse_post = 400
    out = _run(ctx, "/idle off")
    assert "400" in out and "NOT CONFIRMED" in out and "->" not in out
    assert fake.seconds == 1800


def test_a_change_the_server_does_not_keep_is_not_claimed(ctx, fake):
    fake.deaf = True
    out = _run(ctx, "/idle off")
    assert "NOT CONFIRMED" in out and "30 min" in out and "->" not in out


def test_an_unexpected_failure_never_reaches_the_session(ctx, monkeypatch):
    def boom(slots):
        raise RuntimeError("boom")

    monkeypatch.setattr(cmd_idle, "open_admin", boom)
    assert "RuntimeError" in _run(ctx, "/idle")


# -- the default rule at service start ---------------------------------------

@pytest.mark.parametrize("stored, configured, after, posted, words", [
    (600, None, 600, False, "idle unload: 10 min (the server's value, kept)"),
    (None, None, 1800, True, "idle unload: 30 min (was OFF"),
    (600, 45, 2700, True, "idle unload: 45 min (set as configured; was 10 min)"),
    (None, 45, 2700, True, "idle unload: 45 min (set as configured; was OFF)"),
    (600, "off", None, True, "idle unload: OFF (set as configured; was 10 min)"),
    (2700, 45, 2700, False, "idle unload: 45 min (as configured)"),
    (None, "off", None, False, "idle unload: OFF (as configured)")])
def test_apply_idle_default(stored, configured, after, posted, words):
    fake = FakeAdmin(stored)
    line = cmd_idle.apply_idle_default(_admin(fake), configured)
    assert line.startswith(words)
    assert fake.seconds == after and bool(fake.posts) is posted


@pytest.mark.parametrize("fault, value", [
    ("down", True), ("refuse_post", 403), ("refuse_login", 401), ("deaf", True)])
def test_apply_idle_default_failures_are_a_line(fault, value):
    fake = FakeAdmin(None)
    setattr(fake, fault, value)
    line = cmd_idle.apply_idle_default(_admin(fake), None)
    assert line.startswith("idle unload: NOT CONFIRMED (")


@pytest.mark.parametrize("configured", [0, 1441, "30", True])
def test_apply_idle_default_rejects_a_bad_configured_value(configured):
    fake = FakeAdmin()
    line = cmd_idle.apply_idle_default(_admin(fake), configured)
    assert line.startswith("idle unload: NOT CONFIRMED") and not fake.posts


def test_apply_idle_default_never_raises():
    assert cmd_idle.apply_idle_default(None, None).startswith(
        "idle unload: NOT CONFIRMED")


# -- the site file's `webui:` section ----------------------------------------

def _site(tmp_path, text):
    p = tmp_path / "site.yaml"
    p.write_text(text, encoding="utf-8")
    return sitefile.read_site(p)


@pytest.mark.parametrize("text, value", [
    ("1", 1), ("45", 45), ("1440", 1440), ("off", "off"), ('"off"', "off")])
def test_site_webui_good_values(tmp_path, text, value):
    site = _site(tmp_path, f"webui:\n  idle_unload_minutes: {text}\n")
    assert site.webui.idle_unload_minutes == value
    cfg = PipelineConfig()
    sitefile.merge(cfg, site)
    assert cfg.webui.idle_unload_minutes == value


@pytest.mark.parametrize("text", ["", "webui:\n", "webui: {}\n"])
def test_site_webui_absent_means_no_configured_value(tmp_path, text):
    cfg = PipelineConfig()
    sitefile.merge(cfg, _site(tmp_path, text))
    assert cfg.webui is None or cfg.webui.idle_unload_minutes is None


@pytest.mark.parametrize("text, says", [
    ("webui: 30\n", "mapping"),
    ("webui:\n  idle_unload_minutes: 0\n", "1 to 1440"),
    ("webui:\n  idle_unload_minutes: 1441\n", "1 to 1440"),
    ("webui:\n  idle_unload_minutes: on\n", "1 to 1440"),
    ("webui:\n  idle_unload_minutes: '30'\n", "1 to 1440"),
    ("webui:\n  idle_unload_minutes: 1.5\n", "1 to 1440"),
    ("webui:\n  port: 8080\n", "unknown key(s): port")])
def test_site_webui_bad_values(tmp_path, text, says):
    with pytest.raises(sitefile.SiteConfigError) as e:
        _site(tmp_path, text)
    assert says in str(e.value) and "site.yaml" in str(e.value)


def test_a_public_config_cannot_set_the_webui_section():
    cfg = PipelineConfig.model_validate(
        {"webui": {"idle_unload_minutes": 5},
         "_webui": {"idle_unload_minutes": 5}})
    assert cfg.webui is None


def test_luxe_site_shows_it(monkeypatch):
    from click.testing import CliRunner

    from luxe.cli import site as site_cli

    p = sitefile.site_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("webui:\n  idle_unload_minutes: off\n", encoding="utf-8")
    res = CliRunner().invoke(site_cli.site_group, [])
    assert res.exit_code == 0, res.output
    assert "web UI    idle unload off" in res.output


# -- the doctor row ----------------------------------------------------------

def _slots(fake, **over):
    """As much of a SlotManager as the doctor row asks for."""
    class _Backend:
        _client = httpx.Client(base_url=URL,
                               transport=httpx.MockTransport(fake.handle))

    class _Slots:
        backend = _Backend()
        unload_policy = "owner"

        def is_omlx(self):
            return True

    slots = _Slots()
    for name, value in over.items():
        setattr(slots, name, value)
    return slots


def _row(slots, reachable=True):
    doc = doctor_mod.Doctor()
    doctor_mod._idle_check(doc, slots, reachable)
    return doc.checks


def test_the_doctor_row_when_on_sends_only_a_get():
    fake = FakeAdmin(1800)
    (check,) = _row(_slots(fake))
    assert (check.name, check.state, check.fix) == ("idle unload", "ok", "")
    assert "30 min" in check.detail
    assert fake.requests == [("GET", "/admin/api/global-settings")]


def test_the_doctor_row_when_off_warns_with_a_command():
    (check,) = _row(_slots(FakeAdmin(None)))
    assert check.state == "warn" and "OFF" in check.detail
    assert "`/idle on`" in check.fix
    (web,) = _row(_slots(FakeAdmin(None), unload_policy="server"))
    assert web.state == "warn" and web.fix == ""


def test_the_doctor_row_when_unreadable_is_a_warning():
    fake = FakeAdmin()
    fake.down = True
    (check,) = _row(_slots(fake))
    assert check.state == "warn" and "not read" in check.detail and not check.fix


def test_no_doctor_row_without_a_server_to_ask():
    fake = FakeAdmin()
    assert _row(_slots(fake), reachable=False) == []
    assert _row(_slots(fake, is_omlx=lambda: False)) == []
    assert _row(_slots(fake, backend=object())) == []
    assert fake.requests == []


def test_run_doctor_carries_the_row(ctx, monkeypatch):
    seen = []
    monkeypatch.setattr(doctor_mod, "_idle_check",
                        lambda doc, slots, reachable: seen.append(reachable))
    doctor_mod.run_doctor(ctx.session, ctx.slots, ctx.session.repo_path)
    assert len(seen) == 1
