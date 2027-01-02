"""The controller's optional `sink.failed(kind, text, hint)` seam and the
`shutdown(notes=)` switch (headless event stream, slice 2).

Turns here are real `run_turn` calls under `contain`; only `run_single` is
replaced."""

from __future__ import annotations

from contextlib import nullcontext

import pytest

from luxe.backend import BackendError
from luxe.chat import controller as controller_mod
from luxe.chat import notes as notes_mod
from luxe.chat import turn as turn_mod
from luxe.chat.controller import TurnHooks
from luxe.chat.session import ChatSession
from luxe.memory import session as session_store
from tests.test_chat_frontend_robustness import (  # noqa: F401 — _env is autouse
    _console,
    _controller,
    _env,
)

CRASH_HINT = "the session is still alive"


class _Sink:
    """A sink with no `failed` method, like the line REPL's and the TUI's."""
    crash_hint = CRASH_HINT
    closing = False

    def __init__(self):
        self.printed: list[str] = []
        self.outcomes: list = []

    def print(self, renderable):
        self.printed.append(str(renderable))

    def choose(self, choices, default):
        return default

    def turn_starting(self):
        pass

    def refused(self, text):
        pass

    def on_tool_start(self, command):
        pass

    def approve(self, request):
        return ""

    def turn_prepared(self, prep):
        pass

    def running(self, prep, started_at):
        return nullcontext(TurnHooks(on_tool=lambda tc: None,
                                     on_token=lambda d: None))

    def render_outcome(self, outcome, prep):
        self.outcomes.append(outcome)


class _Recording(_Sink):
    def __init__(self):
        super().__init__()
        self.failures: list[tuple] = []

    def failed(self, kind, text, hint):
        self.failures.append((kind, text, hint))


class _Raising(_Sink):
    def failed(self, kind, text, hint):
        raise RuntimeError("sink blew up")


def _session():
    s = ChatSession()
    s.session_id = session_store.new_session().session_id
    return s


def _raiser(exc):
    def _fn(*a, **k):
        raise exc
    return _fn


def _turn(monkeypatch, sink, exc):
    """A turn whose setup raises `exc`, contained as both front-ends do it."""
    ctl = _controller(_session())
    monkeypatch.setattr(controller_mod, "prepare_turn", _raiser(exc))
    return ctl.contain("turn", ctl.run_turn, "hello", sink, sink=sink)


# The three cases: (exception, kind, what `failed` gets, what gets printed).
CASES = [
    pytest.param(
        KeyboardInterrupt(), "interrupted", ("interrupted", None),
        ["[yellow]· interrupted[/]"], id="interrupted"),
    pytest.param(
        BackendError("upstream 502"), "backend_error", None,
        ["✗ upstream 502"], id="backend_error"),
    pytest.param(
        OSError("disk gone"), "crash",
        ("turn failed: OSError: disk gone", CRASH_HINT),
        ["✗ turn failed: OSError: disk gone", CRASH_HINT], id="crash"),
]


@pytest.mark.parametrize("exc, kind, payload, printed", CASES)
def test_failed_is_called_once_with_the_kind(monkeypatch, exc, kind, payload,
                                             printed):
    if payload is None:  # the hint is whatever the recovery advises
        monkeypatch.setattr(turn_mod, "recover_backend_failure",
                            lambda slots, text: "try /backend local")
        payload = ("upstream 502", "try /backend local")
        printed = printed + ["· try /backend local"]
    sink = _Recording()
    assert _turn(monkeypatch, sink, exc) is None
    assert sink.failures == [(kind, *payload)]
    assert sink.printed == printed


@pytest.mark.parametrize("exc, kind, payload, printed", CASES)
def test_a_sink_without_failed_prints_what_it_did(monkeypatch, exc, kind,
                                                  payload, printed):
    monkeypatch.setattr(turn_mod, "recover_backend_failure",
                        lambda slots, text: None)
    sink = _Sink()
    assert _turn(monkeypatch, sink, exc) is None
    assert sink.printed == printed


@pytest.mark.parametrize("exc, kind, payload, printed", CASES)
def test_a_raising_failed_does_not_break_the_turn(monkeypatch, exc, kind,
                                                  payload, printed):
    monkeypatch.setattr(turn_mod, "recover_backend_failure",
                        lambda slots, text: None)
    sink = _Raising()
    assert _turn(monkeypatch, sink, exc) is None
    assert sink.printed == printed


def test_a_closing_sink_gets_no_failed_call(monkeypatch):
    sink = _Recording()
    sink.closing = True
    assert _turn(monkeypatch, sink, OSError("app is not running")) is None
    assert sink.failures == [] and sink.printed == []


def test_an_interrupt_mid_run_is_an_outcome_not_a_failure(monkeypatch):
    """`run_turn` catches it itself: the sink sees `outcome.interrupted`."""
    monkeypatch.setattr(turn_mod, "run_single", _raiser(KeyboardInterrupt()))
    sink = _Recording()
    ctl = _controller(_session())
    outcome = ctl.contain("turn", ctl.run_turn, "hello", sink, sink=sink)
    assert outcome.interrupted and sink.outcomes == [outcome]
    assert sink.failures == []


# --- shutdown(notes=) ------------------------------------------------------

def _shutdown(monkeypatch, **kwargs):
    calls: list = []
    monkeypatch.setattr(notes_mod, "run_session_notes",
                        lambda *a, **k: calls.append((a, k)))
    ctl = _controller(_session())
    ctl.keep_loaded = False
    unloaded: list = []
    monkeypatch.setattr(ctl.slots, "unload_all",
                        lambda: unloaded.append(True) or [])
    ctl.shutdown(_console()[0], **kwargs)
    assert unloaded == [True]  # the rest of shutdown is unchanged
    return calls


def test_shutdown_writes_the_notes_by_default(monkeypatch):
    calls = _shutdown(monkeypatch)
    assert len(calls) == 1
    assert calls[0][1] == {"timeout_s": notes_mod.EXIT_TIMEOUT_S}


def test_shutdown_notes_false_skips_the_notes_step(monkeypatch):
    assert _shutdown(monkeypatch, notes=False) == []
