"""The opt-in wait for a pending model unload (`Backend.unload_wait_s`).

oMLX answers 409 to work that arrives while it unloads that model, and aborts
what was running with an error inside the response. Both pass in about a
second, so chat may ask `Backend` to wait. Off by default: the benchmark and
maintain path must fail exactly as it always has.

MockTransport and a fake clock throughout: no network, no real sleeping.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import httpx
import pytest

import luxe.backend as backend_mod
from luxe import repair
from luxe.backend import Backend, BackendError
from luxe.cancel import CancelToken, ChatCancelled, raise_if_cancelled

MSG = [{"role": "user", "content": "hi"}]
PENDING = ("Model 'test' is busy; cannot start work while unload is pending "
           "until active requests finish or are aborted")
ABORTED = "Request aborted because model 'test' is being unloaded"


class _Clock:
    """`sleep` advances `now`, then runs `on_sleep` (a user acting meanwhile)."""

    def __init__(self):
        self.now = 100.0
        self.on_sleep = lambda: None

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.on_sleep()

    @property
    def elapsed(self) -> float:
        return self.now - 100.0


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    c = _Clock()
    # The module's `time` binding only; httpx and pytest keep the real one.
    monkeypatch.setattr(backend_mod, "time",
                        SimpleNamespace(monotonic=c.monotonic, sleep=c.sleep))
    return c


class _Server(httpx.MockTransport):
    """Answers from `script` in order, repeating the last entry for ever.
    An entry is a zero-argument factory; `at` records when each request came."""

    def __init__(self, clock: _Clock, *script):
        self.at: list[float] = []
        self.bodies: list[bytes] = []

        def handler(request: httpx.Request) -> httpx.Response:
            entry = script[min(len(self.at), len(script) - 1)]
            self.at.append(clock.elapsed)
            self.bodies.append(request.content)
            return entry()

        super().__init__(handler)


def _status(code: int, message: str, *, plain: bool = False):
    if plain:
        return lambda: httpx.Response(code, text=message)
    return lambda: httpx.Response(code, json={"error": {
        "message": message, "type": "server_error", "param": None, "code": None}})


def _ok():
    return httpx.Response(200, json={
        "choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]})


def _reset():
    raise httpx.ConnectError("refused")


def _sse(*chunks):
    return lambda: httpx.Response(200, content=b"".join(
        b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks))


def _delta(**delta) -> dict:
    return {"choices": [{"index": 0, "delta": delta}]}


ERROR_CHUNK = {"error": {"message": ABORTED, "type": "server_error"}}
KEEPALIVE = {"model": "keepalive", "choices": [{"delta": {"content": ""}}]}
OK_STREAM = _sse(_delta(content="done"))


def _backend(server: httpx.MockTransport, wait_s: float = 60, **kw) -> Backend:
    b = Backend(model="test", api_key="k", **kw)
    # Assigned rather than passed, so that on code without the feature these
    # tests fail on the behaviour and not on an unknown keyword.
    b.unload_wait_s = wait_s
    b._client = httpx.Client(base_url=b.base_url, transport=server)
    return b


def _decisions(caplog) -> list[str]:
    return [r.getMessage().split("decision=")[1] for r in caplog.records
            if "decision=" in r.getMessage()]


# --- off by default ---------------------------------------------------------


@pytest.mark.parametrize("stream", [False, True])
def test_by_default_the_409_fails_at_once_as_before(clock, caplog, stream):
    server = _Server(clock, _status(409, PENDING, plain=True))
    b = Backend(model="test", api_key="k")
    b._client = httpx.Client(base_url=b.base_url, transport=server)
    said = []
    b.on_wait = said.append

    with caplog.at_level(logging.WARNING, logger="luxe.backend"):
        with pytest.raises(BackendError) as exc:
            b.chat(MSG, stream=stream)

    assert b.unload_wait_s == 0
    assert str(exc.value) == f"oMLX returned 409: {PENDING} (4xx-409)"
    assert [r.getMessage() for r in caplog.records] == [
        f"backend test status=409 body={PENDING!r} decision="
        "RetryDecision(retry=False, reason='4xx-409', delay_s=0.0)"]
    assert (len(server.at), clock.elapsed, said) == (1, 0, [])


def test_by_default_a_stream_abort_fails_at_once_as_before(clock):
    server = _Server(clock, _sse(ERROR_CHUNK))
    with pytest.raises(BackendError) as exc:
        _backend(server, wait_s=0).chat(MSG, stream=True)
    assert str(exc.value) == (
        f"oMLX stream returned an error: {ABORTED} (stream-error-chunk)")
    assert (len(server.at), clock.elapsed) == (1, 0)


def test_the_constructor_takes_the_bound():
    b = Backend(model="test", api_key="k", unload_wait_s=60)
    assert b.unload_wait_s == 60
    assert b.on_wait is None and b.check_cancel is None


# --- the wait ---------------------------------------------------------------


@pytest.mark.parametrize("stream", [False, True])
def test_409_three_times_then_200_succeeds(clock, caplog, stream):
    busy = _status(409, PENDING)
    server = _Server(clock, busy, busy, busy, OK_STREAM if stream else _ok)
    b = _backend(server)
    said = []
    b.on_wait = said.append

    with caplog.at_level(logging.WARNING, logger="luxe.backend"):
        resp = b.chat(MSG, stream=stream)

    assert resp.text == "done"
    assert server.at == [0, 1, 2, 3]
    assert len(set(server.bodies)) == 1
    assert said == ["server is unloading test; waiting (0s of 60)"]
    assert _decisions(caplog) == [
        "RetryDecision(retry=True, reason='unload-pending', delay_s=1.0)"] * 3
    assert all(r.getMessage().startswith("backend test status=409 body=")
               for r in caplog.records)


@pytest.mark.parametrize("plain", [False, True])
@pytest.mark.parametrize("message", [
    PENDING, ABORTED, PENDING.upper(), "the model is Being Unloaded"])
def test_both_phrases_match_in_both_body_shapes(clock, message, plain):
    server = _Server(clock, _status(409, message, plain=plain), _ok)
    assert _backend(server).chat(MSG).text == "done"
    assert server.at == [0, 1]


@pytest.mark.parametrize("body", [
    {"detail": PENDING}, {"error": PENDING}, {"error": {"reason": PENDING}},
    [PENDING]])
def test_an_unfamiliar_json_shape_still_matches(clock, body):
    server = _Server(clock, lambda: httpx.Response(409, json=body), _ok)
    assert _backend(server).chat(MSG).text == "done"


def test_the_wait_does_not_consume_the_attempt_budget(clock):
    """Every attempt is still there after the wait, the last one included, and
    a 409 that arrives on the last attempt is still waited for."""
    busy = _status(409, PENDING)
    server = _Server(clock, busy, busy, busy, busy, _reset, _reset, busy, _ok)
    resp = _backend(server, max_attempts=3).chat(MSG)
    assert resp.text == "done"
    assert resp.retries == 2        # transport retries only, as documented


def test_a_transport_error_after_the_wait_still_runs_out_of_attempts(clock):
    busy = _status(409, PENDING)
    server = _Server(clock, busy, busy, busy, busy, _reset)
    with pytest.raises(BackendError, match="exhausted-attempts"):
        _backend(server, max_attempts=3).chat(MSG)
    assert len(server.at) == 4 + 3


@pytest.mark.parametrize("bound, requests", [(60, 61), (2.5, 4)])
def test_an_unload_that_never_ends_fails_at_the_bound(clock, caplog, bound, requests):
    server = _Server(clock, _status(409, PENDING))
    with caplog.at_level(logging.WARNING, logger="luxe.backend"):
        with pytest.raises(BackendError) as exc:
            _backend(server, wait_s=bound).chat(MSG)
    text = str(exc.value)
    assert PENDING in text
    assert "was being unloaded" in text and "retry" in text
    assert clock.elapsed == bound
    assert len(server.at) == requests
    assert _decisions(caplog)[-1] == (
        "RetryDecision(retry=False, reason='unload-wait-expired', delay_s=0.0)")


def test_the_notice_is_shown_at_most_every_five_seconds(clock):
    b = _backend(_Server(clock, _status(409, PENDING)), wait_s=12)
    said = []
    b.on_wait = lambda text: said.append((clock.elapsed, text))
    with pytest.raises(BackendError):
        b.chat(MSG)
    assert said == [
        (t, f"server is unloading test; waiting ({t}s of 12)") for t in (0, 5, 10)]


def test_the_notice_keeps_its_pace_when_sleeps_overrun(clock):
    """Real sleeps run long: no notice may be skipped, or come early."""
    b = _backend(_Server(clock, _status(409, PENDING)), wait_s=30)
    clock.on_sleep = lambda: setattr(clock, "now", clock.now + 0.007)
    said = []
    b.on_wait = lambda text: said.append(clock.elapsed)
    with pytest.raises(BackendError):
        b.chat(MSG)
    gaps = [later - earlier for earlier, later in zip(said, said[1:])]
    assert len(gaps) == 5 and all(5 <= gap < 6.2 for gap in gaps)


def test_time_the_server_holds_a_refusal_counts_toward_the_bound(clock):
    def slow_refusal():
        clock.now += 9
        return _status(409, PENDING)()

    server = _Server(clock, slow_refusal)
    with pytest.raises(BackendError, match="unload-wait-expired"):
        _backend(server, wait_s=20).chat(MSG)
    # The first refusal starts the clock; then 1 s + 9 s, twice.
    assert clock.elapsed == 9 + 20


# --- everything else keeps its rule -----------------------------------------


@pytest.mark.parametrize("code, message", [
    (409, "Model 'test' is busy; cannot delete until active requests finish"),
    (400, PENDING), (404, ABORTED)])
def test_another_4xx_fails_at_once_even_with_the_wait_set(clock, code, message):
    server = _Server(clock, _status(code, message))
    with pytest.raises(BackendError, match=rf"returned {code}: .*\(4xx-{code}\)"):
        _backend(server).chat(MSG)
    assert (len(server.at), clock.elapsed) == (1, 0)


def test_a_different_error_during_the_wait_follows_its_own_rule(clock):
    server = _Server(clock, _status(409, PENDING), _status(400, "bad request"))
    with pytest.raises(BackendError, match="4xx-400"):
        _backend(server).chat(MSG)
    assert server.at == [0, 1]


def test_a_429_keeps_its_backoff_and_budget(clock):
    limited = _status(429, "rate limited")
    runs = []
    for wait_s in (0, 60):
        start, server = clock.elapsed, _Server(clock, limited)
        with pytest.raises(BackendError) as exc:
            _backend(server, wait_s=wait_s).chat(MSG)
        runs.append(([t - start for t in server.at], str(exc.value)))
    assert runs[0] == runs[1]
    assert len(runs[0][0]) == backend_mod._DEFAULT_MAX_ATTEMPTS


def test_the_wait_is_not_charged_to_the_empty_5xx_warmup_window(clock):
    """An empty 5xx retries while the request is young. The model is being
    loaded again after the unload, so waiting must not make it look old."""
    busy = [_status(409, PENDING)] * 8
    server = _Server(clock, *busy, lambda: httpx.Response(503), _ok)
    assert _backend(server).chat(MSG).text == "done"


# --- aborted while running --------------------------------------------------


def test_a_stream_abort_before_any_output_is_retried(clock):
    server = _Server(clock, _sse(KEEPALIVE, ERROR_CHUNK), OK_STREAM)
    seen = []
    resp = _backend(server).chat(MSG, stream=True, on_token=seen.append)
    assert (resp.text, seen, server.at) == ("done", ["done"], [0, 1])


NOTICE = f"\n\n[Error: {ABORTED}]"


@pytest.mark.parametrize("key", ["content", "reasoning", "reasoning_content"])
def test_the_servers_abort_notice_is_not_output(clock, key):
    """oMLX sends the abort as ordinary text first, then as the error chunk.
    Counted as output, that text would rule out every retry."""
    server = _Server(
        clock, _sse(KEEPALIVE, _delta(**{key: NOTICE}), ERROR_CHUNK), OK_STREAM)
    b = _backend(server)
    seen = []
    b.on_reasoning = seen.append
    resp = b.chat(MSG, stream=True, on_token=seen.append)
    assert (resp.text, seen, server.at) == ("done", ["done"], [0, 1])


def test_an_expired_wait_on_a_notice_quotes_the_server(clock):
    server = _Server(clock, _sse(_delta(content=NOTICE), ERROR_CHUNK))
    with pytest.raises(BackendError) as exc:
        _backend(server, wait_s=2).chat(MSG, stream=True)
    assert f"refused the request: {ABORTED} (unload-wait-expired)" in str(exc.value)


def test_the_notice_is_delivered_as_today_by_default_and_after_output(clock):
    for wait_s, chunks in ((0, []), (60, [_delta(content="par")])):
        server = _Server(clock, _sse(*chunks, _delta(content=NOTICE), ERROR_CHUNK))
        seen = []
        with pytest.raises(BackendError, match="stream-error-chunk"):
            _backend(server, wait_s=wait_s).chat(MSG, stream=True, on_token=seen.append)
        assert seen[-1] == NOTICE and len(server.at) == 1


@pytest.mark.parametrize("first", [
    _delta(content="par"), _delta(reasoning="hmm"),
    _delta(tool_calls=[{"index": 0, "id": "a", "function": {"name": "f"}}])])
def test_a_stream_abort_after_output_fails_as_today(clock, first):
    texts, seen = [], []
    for wait_s in (0, 60):
        server = _Server(clock, _sse(first, ERROR_CHUNK), OK_STREAM)
        seen.clear()
        b = _backend(server, wait_s=wait_s)
        b.on_reasoning = seen.append
        with pytest.raises(BackendError) as exc:
            b.chat(MSG, stream=True, on_token=seen.append)
        texts.append(str(exc.value))
        assert len(server.at) == 1 and len(seen) <= 1
    assert texts[0] == texts[1]
    assert clock.elapsed == 0


def test_another_stream_error_fails_at_once(clock):
    chunk = {"error": {"message": "Request aborted: process memory limit exceeded"}}
    server = _Server(clock, _sse(chunk))
    with pytest.raises(BackendError, match="stream-error-chunk"):
        _backend(server).chat(MSG, stream=True)
    assert (len(server.at), clock.elapsed) == (1, 0)


def test_a_non_stream_abort_inside_a_200_is_retried(clock):
    server = _Server(clock, _status(200, ABORTED), _ok)
    assert _backend(server).chat(MSG).text == "done"
    assert server.at == [0, 1]


def test_an_answer_that_mentions_an_unload_is_not_an_abort(clock):
    server = _Server(clock, lambda: httpx.Response(200, text=ABORTED))
    with pytest.raises(BackendError, match="200-malformed-body"):
        _backend(server).chat(MSG)
    assert len(server.at) == 1


def test_running_time_does_not_count_toward_the_wait(clock):
    """A long prefill aborted twice is two short waits, not an expired one."""
    def long_prefill_then_abort():
        clock.now += 300
        return _sse(ERROR_CHUNK)()

    server = _Server(clock, long_prefill_then_abort, long_prefill_then_abort, OK_STREAM)
    assert _backend(server, wait_s=5).chat(MSG, stream=True).text == "done"


# --- the progress deadlines -------------------------------------------------


class _Trickle(httpx.SyncByteStream):
    """A keepalive every second, for ever: alive, without progress."""

    def __init__(self, clock: _Clock):
        self.clock = clock

    def __iter__(self):
        while True:
            self.clock.now += 1
            yield b"data: " + json.dumps(KEEPALIVE).encode() + b"\n\n"


def test_the_stall_deadline_is_the_same_after_a_wait(clock):
    """The wait (20 s) is longer than the deadline (10 s): it neither uses the
    deadline up nor extends it for the request that then runs and stalls."""
    def stalled():
        return httpx.Response(200, stream=_Trickle(clock))

    outcomes = []
    for script in ([stalled], [_status(409, PENDING)] * 20 + [stalled]):
        server = _Server(clock, *script)
        with pytest.raises(BackendError, match="progress-stall") as exc:
            _backend(server, stall_timeout_s=10).chat(MSG, stream=True)
        outcomes.append((str(exc.value), clock.elapsed - server.at[-1]))
        assert len(server.at) == len(script)
    assert outcomes[0] == outcomes[1]


# --- cancel -----------------------------------------------------------------


@pytest.mark.parametrize("stream", [False, True])
def test_cancel_during_the_wait_stops_it_at_once(clock, stream):
    token = CancelToken()
    server = _Server(clock, _status(409, PENDING))
    b = _backend(server)
    b.check_cancel = lambda: raise_if_cancelled(token)

    def press_escape():
        token.requested = clock.elapsed >= 2.5

    clock.on_sleep = press_escape
    with pytest.raises(ChatCancelled):
        b.chat(MSG, stream=stream)
    assert server.at == [0, 1, 2]       # nothing was sent after the cancel
    assert clock.elapsed == 2.5


def test_a_turn_cancelled_before_the_wait_does_not_wait(clock):
    b = _backend(_Server(clock, _status(409, PENDING)))
    b.check_cancel = lambda: raise_if_cancelled(CancelToken(requested=True))
    with pytest.raises(ChatCancelled):
        b.chat(MSG)
    assert clock.elapsed == 0


# --- self-repair ------------------------------------------------------------


@pytest.mark.parametrize("message", [PENDING, ABORTED])
def test_self_repair_does_not_take_an_unload_for_a_stale_server(clock, message):
    """A restart would kill the very server the turn is waiting for."""
    body = _status(409, message)().text
    assert not repair.looks_stale(body)
    with pytest.raises(BackendError) as exc:
        _backend(_Server(clock, _status(409, message)), wait_s=2).chat(MSG)
    assert not repair.looks_stale(str(exc.value))
