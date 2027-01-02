"""chat/serverstate.py (one reading of the model server) and chat/serverfit.py
(the pure fit check), against an `httpx.MockTransport` fake server."""

from __future__ import annotations

import httpx
import pytest

from luxe.backend import Backend
from luxe.chat import serverfit, serverstate
from luxe.chat.serverfit import Verdict, fit
from luxe.chat.serverstate import ModelState, ServerState, read_state

GIB = 1024 ** 3
DATE = "Fri, 01 Jan 2027 12:00:00 GMT"
NOW = 1798804800.0  # DATE as an epoch
NO_NUMBER = ("server memory: not reported (guard off or field missing); "
             "fit NOT checked")
HEALTH = "/health"
MODELS = "/v1/models/status"
STATUS = "/api/status"


def _health(**pool):
    base = {"final_ceiling": 92 * GIB, "current_model_memory": 29 * GIB,
            "loaded_count": 1, "model_count": 2}
    base.update(pool)
    return {"status": "healthy", "pid": 4242, "engine_pool": base}


def _models(**over):
    first = {"id": "A", "loaded": True, "is_loading": False,
             "resident_estimated_size": 29 * GIB, "actual_size": 27 * GIB,
             "last_access": NOW - 90, "pinned": False,
             "max_context_window": 1048576}
    first.update(over)
    return {"load_seconds_per_gb_estimate": 0.2, "load_time_observations": 3,
            "models": [first, {"id": "B", "loaded": False}]}


def _status():
    return {"status": "ok", "active_requests": 1, "waiting_requests": 0,
            "models_loading": 0, "loaded_models": ["A"]}


class Fake:
    """Answers per path: a dict is JSON 200, a callable gets the request, an
    `httpx.Response` is returned as is, an exception is raised."""

    def __init__(self, **routes):
        self.routes = {HEALTH: _health(), MODELS: _models(), STATUS: _status()}
        for name, value in routes.items():
            self.routes[{"health": HEALTH, "models": MODELS,
                         "status": STATUS}[name]] = value
        self.requests: list[httpx.Request] = []

    def __call__(self, request):
        self.requests.append(request)
        answer = self.routes.get(request.url.path)
        if answer is None:
            return httpx.Response(404, json={"detail": "Not Found"})
        if isinstance(answer, Exception):
            raise answer
        if callable(answer):
            return answer(request)
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json=answer, headers={"date": DATE})


def _backend(fake, engine_label="oMLX"):
    backend = Backend(base_url="http://127.0.0.1:1", model="A",
                      api_key="test-key", engine_label=engine_label)
    backend._client = httpx.Client(
        base_url=backend.base_url, transport=httpx.MockTransport(fake),
        headers={"Authorization": "Bearer test-key"})
    return backend


def _read(**routes):
    return read_state(_backend(Fake(**routes)))


# -- reader -------------------------------------------------------------------

def test_full_answers():
    s = _read()
    assert s.queried and s.failures == ()
    assert (s.final_ceiling, s.current_model_memory) == (92 * GIB, 29 * GIB)
    assert (s.loaded_count, s.model_count, s.status, s.pid) == (1, 2, "healthy", 4242)
    assert s.server_time == NOW
    assert s.load_seconds_per_gb_estimate == 0.2
    assert s.load_time_observations == 3
    assert (s.active_requests, s.waiting_requests, s.models_loading) == (1, 0, 0)
    assert s.loaded_models == ("A",)
    assert s.model("A") == ModelState(
        id="A", loaded=True, is_loading=False,
        resident_estimated_size=29 * GIB, actual_size=27 * GIB,
        last_access=NOW - 90, pinned=False, max_context_window=1048576)
    assert s.model("B") == ModelState(id="B", loaded=False)
    assert s.model("nope") is None


def test_only_get_requests_on_the_three_read_routes():
    fake = Fake()
    read_state(_backend(fake))
    assert [(r.method, r.url.path) for r in fake.requests] == [
        ("GET", HEALTH), ("GET", MODELS), ("GET", STATUS)]
    assert all(r.headers["authorization"] == "Bearer test-key"
               for r in fake.requests)


def test_timeout_is_applied_to_every_request():
    fake = Fake()
    read_state(_backend(fake), timeout_s=1.5)
    assert {r.extensions["timeout"]["read"] for r in fake.requests} == {1.5}


def test_each_field_missing():
    s = _read(health={}, models={"models": [{"id": "A"}]}, status={})
    assert s.failures == ()
    for name in ("final_ceiling", "current_model_memory", "loaded_count",
                 "model_count", "status", "pid",
                 "load_seconds_per_gb_estimate", "active_requests",
                 "waiting_requests", "models_loading", "loaded_models"):
        assert getattr(s, name) is None, name
    assert s.models == (ModelState(id="A"),)


def test_wrong_types_are_none_and_recorded():
    s = _read(
        health={"status": 7, "pid": "x", "engine_pool": {
            "final_ceiling": "92GB", "current_model_memory": True,
            "loaded_count": -1, "model_count": []}},
        models={"models": [{"id": "A", "loaded": "yes", "pinned": 1,
                            "resident_estimated_size": "big"}, 5]},
        status={"active_requests": {}, "loaded_models": "A"})
    assert s.final_ceiling is None and s.current_model_memory is None
    assert s.loaded_count is None and s.model_count is None
    assert s.status is None and s.pid is None
    assert s.model("A") == ModelState(id="A")
    assert s.active_requests is None and s.loaded_models is None
    assert "wrong type" in s.failure(HEALTH)
    assert "final_ceiling" in s.failure(HEALTH)
    assert "wrong type" in s.failure(MODELS)
    assert "wrong type" in s.failure(STATUS)


@pytest.mark.parametrize("body", [
    {"engine_pool": [1]}, [1, 2], "healthy", None])
def test_health_body_of_the_wrong_shape(body):
    s = _read(health=httpx.Response(200, json=body))
    assert s.final_ceiling is None
    assert s.failure(HEALTH)
    assert s.models is not None


def test_status_route_refused_health_fine():
    s = _read(status=httpx.Response(401), models=httpx.Response(401))
    assert s.final_ceiling == 92 * GIB
    assert s.models is None and s.active_requests is None
    assert s.failure(MODELS) == "HTTP 401"
    assert s.failure(STATUS) == "HTTP 401"
    assert s.failure(HEALTH) == ""


def test_503_while_preloading_still_reads_the_body():
    body = _health()
    body["status"] = "loading"
    s = _read(health=httpx.Response(503, json=body))
    assert s.status == "loading" and s.final_ceiling == 92 * GIB
    assert s.failure(HEALTH) == "HTTP 503"


def test_missing_route():
    fake = Fake()
    del fake.routes[STATUS]
    s = read_state(_backend(fake))
    assert s.failure(STATUS) == "HTTP 404" and s.models is not None


@pytest.mark.parametrize("error,why", [
    (httpx.ReadTimeout("slow"), "timed out"),
    (httpx.ConnectTimeout("slow"), "timed out"),
    (httpx.ConnectError("refused"), "connection failed"),
    (OSError(60, "x"), "connection failed"),
    (httpx.RemoteProtocolError("cut"), "request failed"),
])
@pytest.mark.parametrize("route", ["health", "models", "status"])
def test_each_read_fails_alone(error, why, route):
    s = _read(**{route: error})
    path = {"health": HEALTH, "models": MODELS, "status": STATUS}[route]
    assert s.failures == ((path, why),)
    assert (s.final_ceiling is None) == (route == "health")
    assert (s.models is None) == (route == "models")
    assert (s.active_requests is None) == (route == "status")


def test_not_json():
    s = _read(health=httpx.Response(200, text="<html>"))
    assert s.failure(HEALTH) == "not JSON"


def test_models_not_a_list():
    s = _read(models={"models": {}})
    assert s.models is None and "wrong type" in s.failure(MODELS)


def test_ceiling_zero_is_not_missing():
    assert _read(health=_health(final_ceiling=0)).final_ceiling == 0


def test_bad_date_header():
    s = _read(models=httpx.Response(200, json=_models(), headers={"date": "x"}),
              health=httpx.Response(200, json=_health()),
              status=httpx.Response(200, json=_status()))
    assert s.server_time is None


def test_date_falls_back_to_another_read():
    s = _read(models=httpx.Response(200, json=_models()))
    assert s.server_time == NOW


@pytest.mark.parametrize("label", ["llama-server", "OpenRouter"])
def test_other_engines_are_not_queried(label):
    fake = Fake()
    s = read_state(_backend(fake, engine_label=label))
    assert fake.requests == []
    assert not s.queried and s.note == "not reported by this engine"
    assert s.final_ceiling is None and s.models is None


# -- fit ----------------------------------------------------------------------

def _state(ceiling=92 * GIB, committed=0, models=None, **kw):
    if models is None:
        models = (_model("A"),)
    return ServerState(final_ceiling=ceiling, current_model_memory=committed,
                       models=models, server_time=NOW, **kw)


def _model(mid, loaded=False, size=29 * GIB, **kw):
    return ModelState(id=mid, loaded=loaded, resident_estimated_size=size, **kw)


KV = 13312  # bytes per token


def test_already_loaded():
    got = fit(_state(committed=29 * GIB, models=(_model("A", loaded=True),)),
              "A", 262144, KV)
    assert got.verdict is Verdict.ALREADY_LOADED
    assert "29.0 GiB" in got.message and "92.0 GiB" in got.message


def test_already_loaded_needs_no_ceiling():
    got = fit(_state(ceiling=0, models=(_model("A", loaded=True),)), "A", 1, KV)
    assert got.verdict is Verdict.ALREADY_LOADED


def test_loading_now_is_not_counted_twice():
    got = fit(_state(ceiling=40 * GIB, committed=29 * GIB,
                     models=(_model("A", is_loading=True),)), "A", 1, KV)
    assert got.verdict is Verdict.ALREADY_LOADED


def test_fits():
    got = fit(_state(), "A", 262144, KV)
    assert got.verdict is Verdict.FITS
    assert got.weights_bytes == 29 * GIB and got.kv_bytes == 262144 * KV
    assert got.total_bytes == 29 * GIB + 262144 * KV
    assert got.ceiling_bytes == 92 * GIB and got.committed_bytes == 0
    assert "estimate" in got.message
    assert "32.2 GiB" in got.message and "92.0 GiB" in got.message


def test_window_is_capped_by_the_model():
    got = fit(_state(models=(_model("A", max_context_window=1000),)),
              "A", 262144, KV)
    assert got.window_tokens == 1000 and got.kv_bytes == 1000 * KV


def test_resident_size_not_actual_size():
    got = fit(_state(models=(_model("A", actual_size=5 * GIB),)), "A", 1, KV)
    assert got.weights_bytes == 29 * GIB


def test_window_does_not_fit():
    got = fit(_state(ceiling=31 * GIB), "A", 262144, KV)
    assert got.verdict is Verdict.WINDOW_DOES_NOT_FIT
    assert "32.2 GiB" in got.message and "31.0 GiB" in got.message
    assert "estimate" in got.message


def test_weights_exceed_ceiling():
    got = fit(_state(ceiling=20 * GIB), "A", 262144, KV)
    assert got.verdict is Verdict.WEIGHTS_EXCEED_CEILING
    assert "29.0 GiB" in got.message and "20.0 GiB" in got.message
    assert "estimate" in got.message


def test_eviction_names_the_other_model():
    models = (_model("A"),
              _model("New", loaded=True, size=20 * GIB, last_access=NOW - 5),
              _model("Old", loaded=True, size=40 * GIB, last_access=NOW - 600),
              _model("Pin", loaded=True, size=1 * GIB, pinned=True,
                     last_access=NOW - 9000))
    got = fit(_state(ceiling=80 * GIB, committed=61 * GIB, models=models),
              "A", 262144, KV)
    assert got.verdict is Verdict.NEEDS_EVICTION
    assert got.evict == (serverfit.Eviction("Old", 600.0),)
    assert got.eviction_sufficient
    assert "Old" in got.message and "idle 600 s" in got.message
    assert "61.0 GiB" in got.message and "80.0 GiB" in got.message


def test_eviction_of_several_in_lru_order_and_unknown_idle():
    models = (_model("A"),
              _model("X", loaded=True, size=10 * GIB, last_access=NOW - 5),
              _model("Y", loaded=True, size=10 * GIB))
    got = fit(_state(ceiling=30 * GIB, committed=20 * GIB, models=models),
              "A", None, None)
    assert [e.model for e in got.evict] == ["X", "Y"]
    assert got.evict[1].idle_s is None
    assert "idle time not reported" in got.message
    assert "window not estimated" in got.message


def test_eviction_with_nothing_evictable():
    models = (_model("A"), _model("P", loaded=True, pinned=True))
    got = fit(_state(ceiling=40 * GIB, committed=29 * GIB, models=models),
              "A", 1, KV)
    assert got.verdict is Verdict.NEEDS_EVICTION
    assert got.evict == () and not got.eviction_sufficient
    assert "no evictable model" in got.message


@pytest.mark.parametrize("window,kv", [(262144, None), (262144, 0),
                                       (None, KV), (0, KV)])
def test_window_not_estimated(window, kv):
    got = fit(_state(), "A", window, kv)
    assert got.verdict is Verdict.FITS
    assert got.kv_bytes is None
    assert "window not estimated" in got.message


@pytest.mark.parametrize("state", [
    _state(ceiling=0),
    _state(ceiling=None),
    _state(committed=None),
    _state(models=()),
    ServerState(final_ceiling=92 * GIB, current_model_memory=0),
    _state(models=(_model("A", size=None),)),
    _state(models=(_model("A", size=0),)),
    _state(models=(ModelState(id="A", resident_estimated_size=GIB),)),
    ServerState(),
], ids=["guard-off", "no-ceiling", "no-committed", "model-unlisted",
        "no-status", "no-weights", "zero-weights", "loaded-unknown",
        "nothing"])
def test_not_checked_wording(state):
    got = fit(state, "A", 262144, KV)
    assert got.verdict is Verdict.NOT_CHECKED
    assert got.message == NO_NUMBER
    assert got.reason


def test_not_checked_other_engine():
    got = fit(ServerState(queried=False, note=serverstate.NOT_BY_ENGINE),
              "A", 262144, KV)
    assert got.verdict is Verdict.NOT_CHECKED
    assert got.message == ("server memory: not reported by this engine; "
                           "fit NOT checked")


def test_messages_are_one_line():
    for ceiling in (0, 20 * GIB, 31 * GIB, 92 * GIB):
        assert "\n" not in fit(_state(ceiling=ceiling), "A", 262144, KV).message


def test_reader_to_fit():
    got = fit(_read(), "A", 262144, KV)
    assert got.verdict is Verdict.ALREADY_LOADED
