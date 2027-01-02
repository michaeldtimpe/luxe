"""Chat never cuts off another client's request by unloading its model.

One fake oMLX server (`httpx.MockTransport`) that records every request and can
be shared by several `SlotManager`s. Server and local clocks are injected and
deliberately disagree; nothing here sleeps or loads a model.
"""

from __future__ import annotations

import json
from email.utils import formatdate
from types import SimpleNamespace

import httpx
import pytest

import luxe.chat.slots as slots_mod
from luxe.backend import Backend
from luxe.config import PipelineConfig, RoleConfig

MSG = [{"role": "user", "content": "hi"}]
URL = "http://127.0.0.1:8000"
M, OTHER = "main-model", "other-model"
NOT_CHECKED = ("server memory: not reported (guard off or field missing); "
               "fit NOT checked")
LOADING = f"loading {M} (size not reported)"
SKEW = 5000.0            # the local clock is this far ahead of the server's


class FakeServer:
    def __init__(self, *models: str):
        self.now = 1_000_000.0
        self.models = {m: {"id": m, "loaded": False, "is_loading": False,
                           "last_access": None} for m in models}
        self.active = self.waiting = 0
        self.status_body: dict | None = None     # replaces /api/status
        self.broken: dict[str, int] = {}         # route -> status code
        self.date = True
        self.requests: list[tuple[str, str]] = []
        self.on_request = lambda request: None

    def load(self, model: str, idle_s: float = 0) -> None:
        self.models[model].update(loaded=True, last_access=self.now - idle_s)

    def loaded(self) -> set[str]:
        return {m for m, r in self.models.items() if r["loaded"]}

    @property
    def unloads(self) -> list[str]:
        return [p.split("/")[3] for verb, p in self.requests
                if verb == "POST" and p.endswith("/unload")]

    def clocks(self) -> tuple[float, float]:
        return self.now + SKEW, self.now - 7.0

    def handle(self, request: httpx.Request) -> httpx.Response:
        route = request.url.path
        self.requests.append((request.method, route))
        self.on_request(request)
        code, body = self.broken.get(route, 200), {}
        if route == "/health":
            body = {"status": "healthy", "engine_pool": {"final_ceiling": 0}}
        elif route == "/v1/models":
            body = {"data": [{"id": m} for m in self.models]}
        elif route == "/v1/models/status":
            body = {"models": list(self.models.values())}
        elif route == "/api/status":
            body = {"active_requests": self.active,
                    "waiting_requests": self.waiting}
            if self.status_body is not None:
                body = self.status_body
        elif route.endswith("/unload"):
            self.models[route.split("/")[3]]["loaded"] = bool(self.active)
            code = 202 if self.active else 200
        elif route == "/v1/chat/completions":
            self.load(json.loads(request.content)["model"])
            body = {"choices": [{"message": {"content": "ok"},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
        else:
            code = 404
        headers = {"Date": formatdate(self.now, usegmt=True)} if self.date else {}
        return httpx.Response(code, json=body, headers=headers)


@pytest.fixture
def server(monkeypatch):
    srv = FakeServer(M, OTHER)

    class _Backend(Backend):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._client = httpx.Client(
                transport=httpx.MockTransport(srv.handle), base_url=URL)

        def thermal_guard(self, target_model, *args, **kwargs):
            return True

    monkeypatch.setattr(slots_mod, "Backend", _Backend)
    return srv


def _cfg(**kwargs) -> PipelineConfig:
    return PipelineConfig(models={"main": M}, omlx_base_url=URL,
                          roles={"monolith": RoleConfig(model_key="main")},
                          **kwargs)


def _session(server, said=None, **kwargs):
    sm = slots_mod.SlotManager(
        _cfg(), on_status=(said.append if said is not None else None), **kwargs)
    sm._clocks = server.clocks
    return sm


def _turn(sm, slot: str = "chat") -> None:
    sm.backend_for(slot).chat(MSG)


# --- two sessions on one server -------------------------------------------


def test_closing_the_session_that_loaded_it_leaves_it_to_the_other(server):
    a, b = _session(server), _session(server)
    _turn(a)
    server.now += 30
    _turn(b)
    server.now += 30
    a.unload_all()
    assert server.unloads == []
    assert server.loaded() == {M}


def test_a_session_that_only_joined_leaves_the_model_to_the_idle_timer(server):
    a, b = _session(server), _session(server)
    _turn(a)
    server.now += 30
    _turn(b)
    server.now += 30
    a.unload_all()
    assert b.release_model(M, "exit") == (False, "this session did not load it")
    assert b.unload_all() == [] and server.unloads == []


def test_the_last_user_unloads_a_model_it_loaded_itself(server):
    """The server's idle timer took A's copy; B's turn loaded it again."""
    a, b = _session(server), _session(server)
    _turn(a)
    server.models[M]["loaded"] = False
    server.now += 30
    _turn(b)
    server.now += 30
    a.unload_all()
    assert server.unloads == []
    assert b.unload_all() == [(M, True, "unloaded")]
    assert server.unloads == [M] and server.loaded() == set()


def test_a_session_alone_still_gets_its_memory_back(server):
    sm = _session(server)
    _turn(sm)
    assert sm.unload_all() == [(M, True, "unloaded")]
    assert server.unloads == [M]


# --- release_model ---------------------------------------------------------


@pytest.fixture
def mine(server):
    """A session that loaded M and used it last, 10 s ago."""
    sm = _session(server)
    _turn(sm)
    server.now += 10
    return sm


def test_it_checks_immediately_before_the_unload(server, mine):
    server.requests.clear()
    assert mine.release_model(M, "test") == (True, "unloaded")
    assert server.requests == [
        ("GET", "/health"), ("GET", "/v1/models/status"), ("GET", "/api/status"),
        ("POST", f"/v1/models/{M}/unload")]


def _someone_else_used_it(server):
    server.now += 30
    server.load(M, idle_s=5)


@pytest.mark.parametrize("change, why", [
    (lambda s: setattr(s, "active", 2), "2 requests running on the server"),
    (lambda s: setattr(s, "waiting", 1), "1 request waiting on the server"),
    (_someone_else_used_it, "used 5s ago, after this session's last request"),
    (lambda s: s.broken.update({"/health": 500}),
     "could not read /health (HTTP 500)"),
    (lambda s: s.broken.update({"/v1/models/status": 401}),
     "could not read /v1/models/status (HTTP 401)"),
    (lambda s: s.broken.update({"/api/status": 404}),
     "could not read /api/status (HTTP 404)"),
    (lambda s: setattr(s, "status_body", {"waiting_requests": 0}),
     "the server did not report its running requests"),
    (lambda s: setattr(s, "status_body", {"active_requests": 0}),
     "the server did not report its waiting requests"),
    (lambda s: setattr(s, "date", False),
     "the server did not report when it was last used"),
    (lambda s: s.models[M].update(last_access=None),
     "the server did not report when it was last used"),
    (lambda s: s.models[M].update(loaded=None),
     "the server did not report whether it is loaded"),
    (lambda s: s.models.pop(M),
     "the server did not report whether it is loaded"),
])
def test_release_is_refused_with_the_reason(server, mine, change, why):
    change(server)
    assert mine.release_model(M, "test") == (False, why)
    assert server.unloads == []


def test_release_refuses_a_model_this_session_did_not_load(server):
    server.load(M, idle_s=9000)
    sm = _session(server)
    _turn(sm)
    assert sm.release_model(M, "test") == (False, "this session did not load it")
    assert server.unloads == []


def test_a_claim_without_a_request_is_not_enough(server):
    """The turn died before its request, then someone else loaded the model."""
    sm = _session(server)
    sm.backend_for("chat")
    server.load(M)
    done, why = sm.release_model(M, "exit")
    assert not done and "not by this session" in why


def test_a_stopped_monotonic_clock_does_not_hide_another_user(server, mine):
    """Asleep, the monotonic clock may not advance; wall time does."""
    frozen = server.clocks()[1]
    server.now += 3600
    server.load(M, idle_s=600)
    mine._clocks = lambda: (server.now + SKEW, frozen)
    assert mine.release_model(M, "exit")[0] is False


def test_an_unload_the_server_only_accepted_is_not_called_done(server, mine):
    """A request slips in between the check and the POST (the residual risk):
    the server answers 202."""
    def slip_in(request):
        if request.url.path.endswith("/unload"):
            server.active = 1
    server.on_request = slip_in
    done, why = mine.release_model(M, "exit")
    assert not done and "not confirmed" in why


def test_switching_backend_forgets_what_was_loaded_there(server, mine):
    mine.switch_backend(mine.backend_name)
    assert mine.unload_all() == [] and server.unloads == []


# --- first use and swap ----------------------------------------------------


@pytest.mark.parametrize("idle_s, active, evicted", [
    (119, 0, False), (120, 0, True), (900, 0, True), (900, 1, False)])
def test_first_use_evicts_only_a_quiet_model(server, idle_s, active, evicted):
    server.load(OTHER, idle_s=idle_s)
    server.active = active
    said: list[str] = []
    sm = _session(server, said)
    _turn(sm)
    _turn(sm)
    assert server.unloads == ([OTHER] if evicted else [])
    left = [line for line in said if line.startswith(f"{OTHER} left loaded: ")]
    assert len(left) == (0 if evicted else 1)
    assert [line for line in said if line not in left] == [NOT_CHECKED, LOADING]


def test_first_use_leaves_everything_when_the_server_cannot_be_read(server):
    server.load(OTHER, idle_s=900)
    server.broken["/v1/models/status"] = 401
    said: list[str] = []
    _turn(_session(server, said))
    assert server.unloads == []
    assert said == [NOT_CHECKED,
                    "other models left as they are: could not read "
                    "/v1/models/status (HTTP 401)"]


def test_a_swap_follows_the_same_rule_and_says_so_once(server):
    said: list[str] = []
    sm = _session(server, said)
    _turn(sm)
    for model in (OTHER, M, OTHER):
        server.now += 10
        sm.set_override("chat", model)
        _turn(sm)
    assert server.unloads == []
    assert sum(line.startswith(f"{M} left loaded") for line in said) == 1
    server.now += 300
    sm.set_override("chat", M)
    _turn(sm)
    assert server.unloads == [OTHER]


# --- the "server" policy, and /unload --------------------------------------


def _unload(sm, *args) -> str:
    import io

    from rich.console import Console

    from luxe.chat.cmd_models import _unload as command
    out = io.StringIO()
    command(list(args), SimpleNamespace(
        slots=sm, console=Console(file=out, width=200)))
    return out.getvalue()


def test_a_browser_session_never_sends_an_unload(server):
    server.load(OTHER, idle_s=9000)
    sm = _session(server, unload_policy="server")
    _turn(sm)
    server.now += 9000
    sm.set_override("chat", OTHER)
    _turn(sm)
    server.now += 9000
    assert "a browser session never unloads" in _unload(sm)
    assert "a browser session never unloads" in _unload(sm, "--force")
    for rule in ("own", "idle", "asked", "force"):
        assert sm.release_model(M, "test", rule=rule)[0] is False
    server.requests.clear()
    sm.unload_all()
    assert server.requests == []          # exit does not even ask
    assert server.unloads == [] and server.loaded() == {M, OTHER}


def test_no_unload_in_a_whole_browser_session_is_recorded(server):
    server.load(OTHER, idle_s=9000)
    sm = _session(server, unload_policy="server")
    _turn(sm)
    sm.set_override("chat", OTHER)
    _turn(sm)
    _unload(sm, "--force")
    sm.unload_all()
    assert server.unloads == []
    assert [p for verb, p in server.requests if verb == "POST"] == [
        "/v1/chat/completions"] * 2


def test_an_unknown_policy_is_an_error(server):
    with pytest.raises(ValueError, match="unload_policy"):
        _session(server, unload_policy="web")


def test_unload_is_refused_while_requests_run(server, mine):
    server.active = 2
    out = _unload(mine)
    assert "2 requests running on the server" in out and "--force" in out
    assert server.unloads == [] and mine.resident == M


def test_unload_is_refused_after_another_clients_recent_use(server, mine):
    server.now += 60
    server.load(M, idle_s=30)
    assert "used 30s ago, after this session's last request" in _unload(mine)
    assert server.unloads == []


def test_unload_when_quiet_frees_any_model(server, mine):
    server.load(OTHER, idle_s=121)         # not ours, but nobody is using it
    out = _unload(mine)
    assert sorted(server.unloads) == [M, OTHER]
    assert f"unloaded {M}" in out and mine.resident == ""


def test_unload_keeps_only_the_model_in_use(server, mine):
    server.load(OTHER, idle_s=30)
    out = _unload(mine)
    assert server.unloads == [M]
    assert f"{OTHER} not unloaded: used 30s ago, and not by this session" in out


@pytest.mark.parametrize("active, says", [
    (3, "aborts 3 running requests"), (1, "aborts 1 running request on"),
    (0, "aborts 0 running requests")])
def test_force_unloads_and_names_what_it_aborts(server, mine, active, says):
    server.active = active
    assert says in _unload(mine, "--force")
    assert server.unloads == [M] and mine.resident == ""


def test_force_says_so_when_the_number_is_not_reported(server, mine):
    server.broken["/api/status"] = 404
    assert "aborts an unknown number of running requests" in _unload(mine, "--force")
    assert server.unloads == [M]


def test_unload_with_an_unreadable_list_or_a_bad_argument_does_nothing(server, mine):
    assert "Usage: /unload" in _unload(mine, "-f")
    server.broken["/v1/models/status"] = 401
    assert "HTTP 401" in _unload(mine, "--force")
    assert server.unloads == []


# --- exit, and how the policy is chosen ------------------------------------


@pytest.fixture
def home(tmp_path, monkeypatch):
    from pathlib import Path
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))


def _controller(sm):
    from luxe.chat.controller import ChatController
    from luxe.chat.session import ChatSession
    from luxe.memory import session as session_store
    session = ChatSession()
    session.session_id = session_store.new_session().session_id
    return ChatController(_cfg(), session=session, slots=sm,
                          infer=lambda message: "review")


@pytest.mark.parametrize("quiet", [True, False])
def test_exit_says_which_model_stays_and_why(server, mine, home, quiet):
    import io

    from rich.console import Console
    _someone_else_used_it(server)
    out = io.StringIO()
    _controller(mine).shutdown(Console(file=out, width=200), quiet=quiet,
                               notes=False)
    assert f"{M} left loaded: used 5s ago" in out.getvalue()
    assert "models unloaded" not in out.getvalue()
    assert server.unloads == []
    _controller(mine).shutdown(None, quiet=True, notes=False)   # headless


@pytest.mark.parametrize("driver, policy, notes", [
    ("textual.drivers.web_driver:WebDriver", "server", False),
    (None, "owner", True)])
def test_a_browser_tab_gets_the_server_policy_and_no_exit_notes(
        server, home, monkeypatch, tmp_path, driver, policy, notes):
    pytest.importorskip("textual")
    from luxe.chat import launch, tui
    from luxe.chat.controller import ChatController

    monkeypatch.setattr(launch.sys.stdout, "isatty", lambda: True, raising=False)
    if driver:
        monkeypatch.setenv("TEXTUAL_DRIVER", driver)
    else:
        monkeypatch.delenv("TEXTUAL_DRIVER", raising=False)
    monkeypatch.setattr(launch, "_pick_front_end", lambda: tui.run_chat_app)
    monkeypatch.setattr(launch, "_load_cfg", lambda *a, **k: _cfg())
    monkeypatch.setattr(launch, "_start_on_backend", lambda *a, **k: None)
    monkeypatch.setattr(tui.ChatApp, "run", lambda self: None)
    seen = []
    monkeypatch.setattr(
        ChatController, "shutdown", lambda self, console, **kwargs:
        seen.append((self.slots.unload_policy, kwargs)))
    where = tmp_path / "plain"
    where.mkdir()
    launch._run_interactive(
        repo=str(where), config_path=None, require_project=False, start_write=False,
        resume_session_id=None, backend_name=None, chat_model=None,
        plan_model=None, code_model=None, keep_loaded=False, dev_mode=False,
        startup_verbose=None, startup_show_reasoning=False,
        startup_no_terse=False, startup_debug=False, startup_compact=False,
        theme_name=None)
    assert seen == [(policy, {"quiet": True, "notes": notes})]


# --- waiting out an unload during a turn -----------------------------------


def test_chat_waits_out_an_unload_and_maintain_does_not(server, monkeypatch, tmp_path):
    from luxe import maintain
    sm = _session(server)
    assert sm.backend.unload_wait_s == 60
    sm.switch_backend(sm.backend_name)
    assert sm.backend.unload_wait_s == 60

    from luxe.tools import fs
    monkeypatch.setattr(fs, "set_repo_root", lambda root: None)
    monkeypatch.setattr(maintain, "load_config", lambda path: _cfg())
    run = SimpleNamespace(repo_path=str(tmp_path))
    try:
        maintain._load_model(run, "unused")
    except AttributeError:
        pass                     # the rest of the step needs a real pipeline
    assert run.backend.unload_wait_s == 0
    assert "chat" not in vars(run.backend)       # the plain method, unwrapped


@pytest.mark.parametrize("cancelled", [False, True])
def test_a_turn_wires_the_wait_and_clears_it(server, home, monkeypatch, cancelled):
    from luxe.cancel import ChatCancelled
    from luxe.chat import controller as controller_mod
    from luxe.chat.controller import TurnHooks
    from tests.test_controller_failed_seam import _Sink

    sm = _session(server)
    ctl = _controller(sm)
    noticed: list[str] = []
    raised = []

    class _NoticeSink(_Sink):
        def running(self, prep, started_at):
            from contextlib import nullcontext
            return nullcontext(TurnHooks(
                on_tool=lambda tc: None, on_token=lambda delta: None,
                on_notice=noticed.append))

    def call(on_event, on_token, on_progress, on_notice):
        sm.backend.on_wait("server is unloading it")
        sm.backend.check_cancel()                # not cancelled: nothing
        ctl.cancel.requested = cancelled
        try:
            sm.backend.check_cancel()
        except ChatCancelled:
            raised.append(True)
            raise
        raise RuntimeError("the turn ends here")

    real_prepare = controller_mod.prepare_turn

    def prepare(*args, **kwargs):
        prep = real_prepare(*args, **kwargs)
        prep.call = call
        return prep

    monkeypatch.setattr(controller_mod, "prepare_turn", prepare)
    if cancelled:
        assert ctl.run_turn("hello", _NoticeSink()).interrupted
    else:
        with pytest.raises(RuntimeError, match="ends here"):
            ctl.run_turn("hello", _NoticeSink())
    assert noticed == ["server is unloading it"]
    assert raised == [True] * cancelled
    assert sm.backend.on_wait is None and sm.backend.check_cancel is None
