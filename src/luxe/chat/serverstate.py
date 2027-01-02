"""One reading of what the active backend's model server says about itself.

Three GETs, nothing else: `/health` (ceiling and committed memory),
`/v1/models/status` (per model) and `/api/status` (server-wide request counts).
No completion, load or unload route is ever touched.

Every field is optional: None means the server did not report it. A guard that
is switched off reports a ceiling of 0, which stays 0 here. Each read fails on
its own and `ServerState.failures` says which one and why. Only an oMLX entry is
asked; the others have no such routes.

Pure data out. The requests go through the backend's own httpx client, so the
base URL, key and proxy handling are the ones every other call uses.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

HEALTH = "/health"
MODELS = "/v1/models/status"
STATUS = "/api/status"

NOT_BY_ENGINE = "not reported by this engine"


@dataclass(frozen=True)
class ModelState:
    """One record of `/v1/models/status`. Sizes are bytes."""

    id: str
    loaded: bool | None = None
    is_loading: bool | None = None
    resident_estimated_size: int | None = None
    actual_size: int | None = None
    last_access: float | None = None   # epoch seconds, the SERVER's clock
    pinned: bool | None = None
    max_context_window: int | None = None


@dataclass(frozen=True)
class ServerState:
    """What one server said, once. Memory figures are bytes."""

    queried: bool = True               # False: an engine with no such routes
    note: str = ""                     # why it was not queried
    final_ceiling: int | None = None   # 0 = the server's memory guard is off
    current_model_memory: int | None = None
    loaded_count: int | None = None
    model_count: int | None = None
    status: str | None = None
    pid: int | None = None
    models: tuple[ModelState, ...] | None = None   # None = list not read
    load_seconds_per_gb_estimate: float | None = None
    load_time_observations: int | None = None
    active_requests: int | None = None
    waiting_requests: int | None = None
    models_loading: int | None = None
    loaded_models: tuple[str, ...] | None = None
    # The `Date` header, epoch seconds: ages are `server_time - last_access`,
    # so the local clock is never involved.
    server_time: float | None = None
    failures: tuple[tuple[str, str], ...] = ()     # (route, why)

    def model(self, model_id: str) -> ModelState | None:
        return next((m for m in self.models or () if m.id == model_id), None)

    def failure(self, route: str) -> str:
        """Why the read of `route` failed or was incomplete; "" if it did not."""
        return next((why for r, why in self.failures if r == route), "")


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(value) and value >= 0 else None
    except OverflowError:
        return None


def _count(value: Any) -> int | None:
    number = _number(value)
    if number is None or number != int(number):
        return None
    return int(number)


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _names(value: Any) -> tuple[str, ...] | None:
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return tuple(value)
    return None


class _Fields:
    """Reads typed fields out of one body and remembers the ill-typed ones.
    An absent field and a JSON null are "not reported", not an error."""

    def __init__(self) -> None:
        self.bad: list[str] = []

    def get(self, body: dict, key: str, convert) -> Any:
        raw = body.get(key)
        if raw is None:
            return None
        value = convert(raw)
        if value is None and key not in self.bad:
            self.bad.append(key)
        return value


def _server_time(header: str | None) -> float | None:
    if not header:
        return None
    try:
        when = parsedate_to_datetime(header)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return when.timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def _get(backend, route: str, timeout_s: float,
         ) -> tuple[dict | None, str, float | None]:
    """`(body, why it failed, server time)` for one GET. The body of a 503 is
    kept: `/health` answers 503 with its full report while preloading."""
    try:
        response = backend._client.get(route, timeout=timeout_s)
    except httpx.TimeoutException:
        return None, "timed out", None
    except (httpx.NetworkError, OSError):
        return None, "connection failed", None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        return None, "request failed", None
    when = _server_time(response.headers.get("date"))
    why = "" if response.status_code == 200 else f"HTTP {response.status_code}"
    if why and response.status_code != 503:
        return None, why, when
    try:
        body = response.json()
    except (ValueError, RecursionError):
        return None, why or "not JSON", when
    if not isinstance(body, dict):
        return None, why or "wrong type: body", when
    return body, why, when


def _model_state(record: dict, fields: _Fields) -> ModelState:
    return ModelState(
        id=record["id"],
        loaded=fields.get(record, "loaded", _flag),
        is_loading=fields.get(record, "is_loading", _flag),
        resident_estimated_size=fields.get(
            record, "resident_estimated_size", _count),
        actual_size=fields.get(record, "actual_size", _count),
        last_access=fields.get(record, "last_access", _number),
        pinned=fields.get(record, "pinned", _flag),
        max_context_window=fields.get(record, "max_context_window", _count),
    )


def read_state(backend, timeout_s: float = 4) -> ServerState:
    """One reading of the backend's server. Never raises for a server problem.

    `timeout_s` is httpx's timeout for each of the three requests.
    """
    if getattr(backend, "engine_label", "oMLX") != "oMLX":
        return ServerState(queried=False, note=NOT_BY_ENGINE)

    out: dict[str, Any] = {}
    failures: list[tuple[str, str]] = []
    times: dict[str, float | None] = {}

    def read(route: str, parse) -> None:
        body, why, times[route] = _get(backend, route, timeout_s)
        fields = _Fields()
        if body is not None:
            parse(body, fields)
        if fields.bad:
            wrong = "wrong type: " + ", ".join(fields.bad)
            why = f"{why}; {wrong}" if why else wrong
        if why:
            failures.append((route, why))

    def health(body: dict, fields: _Fields) -> None:
        out["status"] = fields.get(body, "status", _text)
        out["pid"] = fields.get(body, "pid", _count)
        pool = fields.get(
            body, "engine_pool", lambda v: v if isinstance(v, dict) else None)
        for key in ("final_ceiling", "current_model_memory",
                    "loaded_count", "model_count"):
            out[key] = fields.get(pool or {}, key, _count)

    def models(body: dict, fields: _Fields) -> None:
        out["load_seconds_per_gb_estimate"] = fields.get(
            body, "load_seconds_per_gb_estimate", _number)
        out["load_time_observations"] = fields.get(
            body, "load_time_observations", _count)
        records = body.get("models")
        if not isinstance(records, list):
            fields.bad.append("models")
            return
        good = [r for r in records
                if isinstance(r, dict) and isinstance(r.get("id"), str)]
        if len(good) != len(records):
            fields.bad.append("models entry")
        out["models"] = tuple(_model_state(r, fields) for r in good)

    def status(body: dict, fields: _Fields) -> None:
        for key in ("active_requests", "waiting_requests", "models_loading"):
            out[key] = fields.get(body, key, _count)
        out["loaded_models"] = fields.get(body, "loaded_models", _names)

    read(HEALTH, health)
    read(MODELS, models)
    read(STATUS, status)
    # `last_access` comes from the model list, so its Date is preferred.
    when = next((t for t in (times[MODELS], times[HEALTH], times[STATUS])
                 if t is not None), None)
    return ServerState(server_time=when, failures=tuple(failures), **out)
