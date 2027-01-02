"""The load gate: every turn asks the server whether its model fits.

The fake server, its injected clocks and the session helpers are those of
`test_unload_safety.py`. Nothing here sleeps, loads a model or uses a network.
"""

from __future__ import annotations

import io
import json
import threading
import time

import httpx
import pytest
from rich.console import Console

import luxe.chat.controller as controller_mod
import luxe.chat.slots as slots_mod
import luxe.chat.turn as turn_mod
from luxe.cancel import CancelToken, ChatCancelled
from luxe.chat import doctor as doctor_mod
from luxe.chat import headless
from luxe.chat.session import ChatSession
from luxe.config import HostManifest
from tests.test_controller_failed_seam import _Sink
from tests.test_unload_safety import (  # noqa: F401 - fixtures
    NOT_CHECKED,
    OTHER,
    URL,
    FakeServer,
    M,
    _cfg,
    _controller,
    _session,
    _turn,
    home,
)

GB = 1024 ** 3
STATE_READ = [("GET", "/health"), ("GET", "/v1/models/status"),
              ("GET", "/api/status")]


class MemoryServer(FakeServer):
    """`FakeServer` with a memory guard: 100 GB ceiling, 40 GB per model."""

    def __init__(self, *models: str):
        super().__init__(*models)
        self.ceiling: int | None = 100 * GB
        self.extra = 0                       # committed beside the models
        self.timing: dict = {}
        for record in self.models.values():
            record["resident_estimated_size"] = 40 * GB

    def size(self, model: str, gb: float) -> None:
        self.models[model]["resident_estimated_size"] = int(gb * GB)

    def handle(self, request: httpx.Request) -> httpx.Response:
        response = super().handle(request)
        if response.status_code != 200:
            return response
        body = json.loads(response.content)
        if request.url.path == "/health":
            body["engine_pool"] = {
                "final_ceiling": self.ceiling,
                "current_model_memory": self.extra + sum(
                    r["resident_estimated_size"] or 0
                    for r in self.models.values() if r["loaded"])}
        elif request.url.path == "/v1/models/status":
            body.update(self.timing)
        return httpx.Response(200, json=body,
                              headers={"Date": response.headers["Date"]})


@pytest.fixture
def server(monkeypatch):
    srv = MemoryServer(M, OTHER)

    class _Backend(slots_mod.Backend):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._client = httpx.Client(
                transport=httpx.MockTransport(srv.handle), base_url=URL)

        def thermal_guard(self, target_model, *args, **kwargs):
            return True

    monkeypatch.setattr(slots_mod, "Backend", _Backend)
    return srv


def _gated(server, said=None, **kwargs):
    """A session whose waits advance the fake clock instead of sleeping."""
    sm = _session(server, said, **kwargs)
    sm._sleep = lambda s: setattr(server, "now", server.now + s)
    return sm


def _watched_turn(sm, cancel=None) -> None:
    """A turn as `prepare_turn` asks for it: with the wait for room."""
    sm.expect_turn(cancel=cancel)
    _turn(sm)


def _with_kv(sm, per_token: int):
    sm.manifest = HostManifest(main=M, kv_bytes_per_token={M: per_token})
    return sm


def _posts(server) -> list[str]:
    return [route for verb, route in server.requests if verb != "GET"]


BOTH = pytest.mark.parametrize("policy", ["owner", "server"])
LOAD_40 = f"loading {M} (~40 GB, load time not measured yet)"
IN_THE_WAY = (
    f"server memory: {M} does not fit beside what is loaded: committed 40.0 "
    "GiB + weights ~70.0 GiB (estimate), window not estimated; ceiling 100.0 "
    f"GiB; fits only by evicting {OTHER} (idle {{idle}} s). Nothing was sent: ")
TOO_BIG = (f"server memory: {M} weights ~120.0 GiB (estimate) exceed the "
           "ceiling 100.0 GiB. Nothing was sent: pick a smaller model with "
           "`/model`.")


def _blocked(server, idle_s: float) -> None:
    """M (70 GB) fits only if OTHER (40 GB, used `idle_s` ago) goes."""
    server.size(M, 70)
    server.load(OTHER, idle_s=idle_s)


# --- the rows that go on ----------------------------------------------------


@BOTH
def test_a_loaded_model_says_nothing(server, policy):
    server.load(M)
    said: list[str] = []
    _turn(_gated(server, said, unload_policy=policy))
    assert said == []


@BOTH
def test_a_model_that_fits_says_only_that_it_loads(server, policy):
    said: list[str] = []
    sm = _gated(server, said, unload_policy=policy)
    _turn(sm)
    _turn(sm)
    assert said == [LOAD_40]


@BOTH
def test_a_window_that_does_not_fit_is_said_once_per_model(server, policy):
    said: list[str] = []
    sm = _with_kv(_gated(server, said, unload_policy=policy), 100 * 1024 ** 2)
    _turn(sm)
    server.models[M]["loaded"] = False
    _turn(sm)
    warned = [line for line in said if "full window does not" in line]
    assert len(warned) == 1 and warned[0].startswith(
        f"server memory: {M} weights fit but the full window does not: ")
    assert said.count(LOAD_40) == 2 and len(server.loaded()) == 1


def test_the_window_is_the_one_the_turn_asks_for(server):
    """8192 tokens x 1 MB fit; a `/ctx` of 64K does not."""
    sm = _with_kv(_gated(server), 1024 ** 2)
    state = sm.read_server()
    sm.cfg.roles["monolith"].num_ctx = 65536
    assert sm.fit_for("chat", state, 8192).verdict.name == "FITS"
    assert sm.fit_for("chat", state, 65536).verdict.name == "WINDOW_DOES_NOT_FIT"


def _guard_off(server):
    server.ceiling = 0


def _no_ceiling(server):
    server.ceiling = None


def _unreadable(server):
    server.broken["/health"] = 500


@BOTH
@pytest.mark.parametrize("change", [_guard_off, _no_ceiling, _unreadable])
def test_an_unchecked_fit_is_said_once_and_the_turn_goes_on(server, policy, change):
    change(server)
    said: list[str] = []
    sm = _gated(server, said, unload_policy=policy)
    _turn(sm)
    server.models[M]["loaded"] = False
    _turn(sm)
    assert said == [NOT_CHECKED, LOAD_40, LOAD_40]


@BOTH
def test_another_engine_is_neither_asked_nor_mentioned(server, policy):
    said: list[str] = []
    sm = _gated(server, said, unload_policy=policy)
    sm.backend.engine_label = "llama-server"
    sm.backend_for("chat")
    sm.backend_for("chat")
    assert said == [] and controller_mod.start_memory_notice(sm)() == ""
    assert ("GET", "/health") not in server.requests


# --- refusals ---------------------------------------------------------------


@BOTH
def test_weights_over_the_ceiling_refuse(server, policy):
    server.size(M, 120)
    with pytest.raises(slots_mod.TurnRefused) as e:
        _watched_turn(_gated(server, unload_policy=policy))
    assert str(e.value) == TOO_BIG and _posts(server) == []


def test_a_browser_session_refuses_at_once_and_names_the_model(server):
    _blocked(server, 900)
    began = server.now
    with pytest.raises(slots_mod.TurnRefused) as e:
        _watched_turn(_gated(server, unload_policy="server"))
    assert str(e.value) == IN_THE_WAY.format(idle=900) + (
        "try again later (the server frees idle models itself).")
    assert _posts(server) == [] and server.now == began


def test_nothing_evictable_refuses_without_a_wait(server):
    server.extra = 80 * GB
    began = server.now
    with pytest.raises(slots_mod.TurnRefused, match="no evictable model"):
        _watched_turn(_gated(server))
    assert server.now == began


def test_another_hosts_model_on_a_shared_endpoint_refuses_at_once(
        server, monkeypatch):
    _blocked(server, 900)
    sm = _gated(server)
    monkeypatch.setattr(sm, "_endpoint_is_shared", lambda: True)
    with pytest.raises(slots_mod.TurnRefused):
        _watched_turn(sm)
    assert server.unloads == []


class _RefusalSink(_Sink):
    def __init__(self):
        super().__init__()
        self.refusals: list[tuple[str, str]] = []
        self.failures: list = []

    def refused(self, text, kind="spend_cap"):
        self.refusals.append((kind, text))

    def failed(self, *args):
        self.failures.append(args)


def _no_recovery(monkeypatch, sm) -> None:
    def never(*a, **k):
        raise AssertionError("a refusal is not a dead server")
    monkeypatch.setattr(turn_mod, "recover_backend_failure", never)
    monkeypatch.setattr(sm, "_degrade", never)


def test_a_refused_turn_reaches_the_sink_as_a_refusal(server, home, monkeypatch):  # noqa: F811
    server.size(M, 120)
    sm = _gated(server)
    _no_recovery(monkeypatch, sm)
    ctl, sink = _controller(sm), _RefusalSink()
    ctl.session.pinned_slot = "code"
    outcome = ctl.contain("turn", ctl.run_turn, "hi", sink, sink=sink)
    assert sink.refusals == [("server_memory", TOO_BIG)]
    assert outcome.crashed and sink.failures == [] and sink.printed == []
    assert ctl.session.turns == [] and ctl.session.pinned_slot == "code"
    assert _posts(server) == []


def test_the_line_repl_prints_the_refusal(server):
    from luxe.chat.repl import LineSink
    out = io.StringIO()
    LineSink(None, Console(file=out, width=400)).refused(
        TOO_BIG, kind="server_memory")
    assert out.getvalue().strip() == f"✗ {TOO_BIG}"


def test_the_tui_writes_the_refusal():
    from types import SimpleNamespace

    from luxe.chat import tui
    sinks = [c for c in vars(tui).values()
             if isinstance(c, type) and "refused" in vars(c)]
    assert len(sinks) == 1
    written: list = []
    fake = SimpleNamespace(
        _app=SimpleNamespace(
        write=written.append, _call_ui=lambda fn, *args: fn(*args)))
    sinks[0].refused(fake, TOO_BIG, kind="server_memory")
    assert [str(w) for w in written] == [f"✗ {TOO_BIG}"]


def test_headless_reports_it_with_the_refused_exit_code(
        server, tmp_path, monkeypatch):
    import os

    from luxe.chat.controller import StartupFlags
    from luxe.chat.events import EventWriter
    monkeypatch.setenv("LUXE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "repo").mkdir()
    server.size(M, 120)
    out = tmp_path / "stream.jsonl"
    writer = EventWriter(os.open(out, os.O_WRONLY | os.O_CREAT), "stream-json")
    try:
        code = headless.run_headless(
            _cfg(), str(tmp_path / "repo"), frozenset(),
            flags=StartupFlags(keep_loaded=True), prompt="hi", writer=writer)
    finally:
        writer.close()
    last = json.loads(out.read_text().splitlines()[-1])
    assert code == headless.EXIT_REFUSED == 4 and last["status"] == "refused"
    assert last["error"]["kind"] == "server_memory"
    assert last["error"]["message"] == TOO_BIG
    assert _posts(server) == []


@pytest.mark.parametrize("error, drafted", [(None, 0), (OSError("x"), 1)])
def test_init_stops_on_a_refusal_and_only_then(
        server, home, monkeypatch, error, drafted):  # noqa: F811
    from types import SimpleNamespace

    from luxe.chat import cmd_project
    from luxe.gitkit import brief
    server.size(M, 120)
    sm, runs, out = _gated(server), [], io.StringIO()
    if error:
        def fail(slot):
            raise error
        monkeypatch.setattr(sm, "backend_for", fail)
    monkeypatch.setattr(brief, "run_init", lambda *a, **k: runs.append(
        k["backend"]) or brief.BriefResult(ok=False, error="stub"))
    ctx = SimpleNamespace(
        session=SimpleNamespace(repo_path="repo", project_kind="git"),
        slots=sm, console=Console(file=out, width=400))
    assert cmd_project._init([], ctx).handled
    assert runs == [None] * drafted and _posts(server) == []
    assert out.getvalue().strip() == ("✗ stub" if error else f"✗ {TOO_BIG}")


# --- the terminal's wait ----------------------------------------------------


def test_the_wait_ends_when_the_model_goes_quiet(server):
    _blocked(server, 10)                     # quiet (120 s) in 110 s
    began, said = server.now, []
    _watched_turn(_gated(server, said))
    assert 110 <= server.now - began < 116
    assert server.unloads == [OTHER] and server.loaded() == {M}
    assert said == [
        *(f"waiting for {OTHER} to go idle ({n}s of at most 115s)"
          for n in range(0, 110, 10)),
        f"loading {M} (~70 GB, load time not measured yet)"]


def test_a_use_during_the_wait_does_not_move_the_cap(server):
    _blocked(server, 100)
    began, said = server.now, []

    def used_once(request):
        if server.now - began >= 15 and not server.models[OTHER].get("again"):
            server.load(OTHER)
            server.models[OTHER]["again"] = True
    server.on_request = used_once
    with pytest.raises(slots_mod.TurnRefused, match="still in use after 130 s"):
        _watched_turn(_gated(server, said))
    assert server.now - began == pytest.approx(130)
    assert said[0].endswith("(0s of at most 25s)")
    assert said[-1].endswith("of at most 130s)") and _posts(server) == []


def test_running_requests_at_the_cap_refuse(server):
    _blocked(server, 900)
    server.active = 1
    began, said = server.now, []
    with pytest.raises(slots_mod.TurnRefused, match="still in use after 130 s"):
        _watched_turn(_gated(server, said))
    assert server.now - began == pytest.approx(130) and _posts(server) == []
    assert said[0].endswith("(0s of at most 130s)")


def test_an_unreported_idle_time_refuses_without_a_wait(server):
    _blocked(server, 0)
    server.models[OTHER]["last_access"] = None
    began = server.now
    with pytest.raises(slots_mod.TurnRefused, match="idle time not reported"):
        _watched_turn(_gated(server))
    assert server.now == began


def test_a_model_that_stays_busy_refuses_at_the_cap(server):
    _blocked(server, 0)
    server.on_request = lambda r: server.load(OTHER)     # used all the time
    began = server.now
    with pytest.raises(slots_mod.TurnRefused) as e:
        _watched_turn(_gated(server))
    assert server.now - began == pytest.approx(130)
    assert str(e.value) == IN_THE_WAY.format(idle=0) + (
        "still in use after 130 s; try again later, or free an idle model with "
        "`/unload`.")
    assert _posts(server) == []


def test_a_cancel_ends_the_wait_at_once(server):
    _blocked(server, 0)
    cancel, sm, began = CancelToken(), _gated(server), server.now

    def sleep(seconds):
        server.now += seconds
        cancel.requested = True
    sm._sleep = sleep
    with pytest.raises(ChatCancelled):
        _watched_turn(sm, cancel)
    assert server.now - began <= 0.2 and _posts(server) == []


def test_a_caller_nobody_watches_does_not_wait(server):
    _blocked(server, 0)
    began = server.now
    with pytest.raises(slots_mod.TurnRefused):
        _turn(_gated(server))
    assert server.now == began


def test_the_model_this_session_used_last_makes_room_without_a_wait(server):
    """`/model` on a host that holds one model: our own is in nobody's way."""
    sm = _gated(server)
    sm.set_override("chat", OTHER)
    _turn(sm)
    server.now += 5
    server.size(M, 70)
    sm.set_override("chat", M)
    began = server.now
    _watched_turn(sm)
    assert server.unloads == [OTHER] and server.now == began


# --- the loading line -------------------------------------------------------


@pytest.mark.parametrize("seen, line", [
    (2, f"loading {M} (~40 GB, estimated ~60 s)"), (1, LOAD_40), (None, LOAD_40)])
def test_the_loading_line_needs_two_measured_loads(server, seen, line):
    server.timing = {"load_seconds_per_gb_estimate": 1.5,
                     "load_time_observations": seen}
    said: list[str] = []
    _turn(_gated(server, said))
    assert said == [line]


# --- residency and cost -----------------------------------------------------


@BOTH
def test_an_idle_unload_is_noticed_on_the_next_turn(server, policy):
    said: list[str] = []
    sm = _gated(server, said, unload_policy=policy)
    _turn(sm)
    server.now += 900
    server.models[M]["loaded"] = False       # the server's idle timer
    said.clear()
    sm.backend_for("chat")
    assert said == [LOAD_40]
    assert sm.resident == M and sm.stats.count == 0
    assert sm._loaded_by_us == ({M} if policy == "owner" else set())


def test_a_model_another_client_reloaded_is_no_longer_ours(server):
    sm = _gated(server)
    _turn(sm)
    server.models[M]["loaded"] = False
    sm._learn_residency(sm.read_server(), OTHER)
    assert sm.resident == "" and M not in sm._loaded_by_us
    server.load(M)
    _turn(sm)
    assert M not in sm._loaded_by_us


def test_each_turn_reads_the_server_once(server):
    sm = _gated(server)
    _turn(sm)
    for model in (M, M, OTHER):              # twice resident, then a swap
        server.requests.clear()
        sm.set_override("chat", model)
        sm.backend_for("chat")
        assert server.requests == STATE_READ


# --- startup ----------------------------------------------------------------


def test_opening_a_session_and_idling_only_reads(server, home):  # noqa: F811
    server.load(OTHER, idle_s=900)
    sm = _gated(server)
    notice = controller_mod.start_memory_notice(sm)
    controller_mod.model_origin_notice(sm)
    controller_mod.initial_status(sm)
    assert notice() == ""
    doctor_mod.run_doctor(ChatSession(), sm, "")
    server.now += 3600
    assert server.requests and _posts(server) == []
    assert server.loaded() == {OTHER}


@pytest.mark.parametrize("change, words", [
    (lambda s: None, ""),
    (lambda s: s.load(M), ""),
    (lambda s: s.size(M, 120), "exceed the ceiling 100.0 GiB"),
    (lambda s: _blocked(s, 30), f"fits only by evicting {OTHER} (idle 30 s)"),
    (_guard_off, NOT_CHECKED)])
def test_the_startup_line_speaks_only_when_something_is_wrong(
        server, change, words):
    change(server)
    line = controller_mod.start_memory_notice(_gated(server))()
    assert words in line and bool(line) == bool(words) and "\n" not in line


def test_the_startup_line_is_not_repeated_by_the_first_turn(server):
    server.ceiling = 0
    said: list[str] = []
    sm = _gated(server, said)
    assert NOT_CHECKED in controller_mod.start_memory_notice(sm)()
    _turn(sm)
    assert said == [LOAD_40]


def test_a_hung_server_does_not_hold_startup(server, monkeypatch):
    monkeypatch.setattr(doctor_mod, "_LIVENESS_TIMEOUT_S", 0.05)
    release = threading.Event()
    server.on_request = lambda r: release.wait(5)
    sm = _gated(server)
    began = time.monotonic()
    line = controller_mod.start_memory_notice(sm)()
    took = time.monotonic() - began
    release.set()
    assert took < 1 and NOT_CHECKED in line


def test_a_server_that_times_out_does_not_break_startup(server):
    def time_out(request):
        raise httpx.ReadTimeout("slow", request=request)
    server.on_request = time_out
    assert NOT_CHECKED in controller_mod.start_memory_notice(_gated(server))()


# --- the doctor's line ------------------------------------------------------


def _memory_line(sm, reachable=True):
    doc = doctor_mod.Doctor()
    doctor_mod._memory_check(doc, sm, reachable)
    (check,) = doc.checks
    return check


OK, WARN = doctor_mod.OK, doctor_mod.WARN


@pytest.mark.parametrize("change, state, words, fix", [
    (lambda s: None, OK, f"{M} fits: committed 0.0 GiB", ""),
    (lambda s: s.load(M), OK,
     f"{M} already loaded; committed 40.0 GiB, ceiling 100.0 GiB; loaded: {M}", ""),
    (lambda s: s.size(M, 120), WARN, "exceed the ceiling 100.0 GiB; loaded: "
     "nothing; committed 0.0 GiB", "`/model chat <id>`"),
    (lambda s: _blocked(s, 30), WARN, f"loaded: {OTHER}", "`/unload`"),
    (_guard_off, WARN, "not reported (guard off or field missing); "
     "fit NOT checked", "`luxe smoke`"),
    (_unreadable, WARN, "not reported (guard off or field missing); "
     "fit NOT checked", "`luxe smoke`")])
def test_the_doctor_line_for_each_verdict(server, change, state, words, fix):
    change(server)
    check = _memory_line(_gated(server))
    assert (check.name, check.state) == ("server memory", state)
    assert words in check.detail
    assert fix in check.fix and bool(fix) == bool(check.fix)


def test_the_doctor_names_a_window_that_fits(server):
    sm = _with_kv(_gated(server), 1024 ** 2)
    sm.cfg.roles["monolith"].num_ctx = 131072     # 128 GB; 60 GB are free
    check = _memory_line(sm)
    assert check.state == WARN and check.fix == "`/ctx 32K` fits"


def test_the_doctor_on_another_engine_and_a_dead_one(server):
    sm = _gated(server)
    down = _memory_line(sm, reachable=False)
    assert down.state == WARN and "brew services start omlx" in down.fix
    sm.backend.engine_label = "llama-server"
    other = _memory_line(sm)
    assert other.state == OK
    assert other.detail == "not reported by this engine; fit NOT checked"
    assert server.requests == []


def test_doctor_and_ready_print_the_same_line(server, home, tmp_path, monkeypatch):  # noqa: F811
    from luxe import buildinfo
    from luxe.cli import kit
    monkeypatch.setattr(buildinfo, "fetch_origin", lambda **k: False)
    server.size(M, 120)
    (tmp_path / "proj").mkdir()
    ready = kit.build_ready_doctor(_cfg(), str(tmp_path / "proj"))
    chat = doctor_mod.run_doctor(ChatSession(), _gated(server), "")
    lines = [next(c for c in doc.checks if c.name == "server memory")
             for doc in (ready, chat)]
    assert lines[0] == lines[1] and lines[0].state == WARN
