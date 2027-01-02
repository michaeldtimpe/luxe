"""Would loading this model fit the server's memory ceiling?

`fit` is pure: it reads a `ServerState` and the configured KV cost, does no I/O
and decides nothing about what to do. The caller (a web tab refuses where a
terminal waits) acts on the verdict.

The weights figure is `resident_estimated_size`, never `actual_size`, which can
read far below the real weights right after an eviction. A missing KV figure or
window means the window is not estimated; it is never guessed.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from luxe.chat.serverstate import ModelState, ServerState

NO_NUMBER = ("server memory: not reported (guard off or field missing); "
             "fit NOT checked")


class Verdict(str, Enum):
    ALREADY_LOADED = "already_loaded"
    FITS = "fits"
    WINDOW_DOES_NOT_FIT = "window_does_not_fit"
    WEIGHTS_EXCEED_CEILING = "weights_exceed_ceiling"
    NEEDS_EVICTION = "needs_eviction"
    NOT_CHECKED = "not_checked"


@dataclass(frozen=True)
class Eviction:
    model: str
    idle_s: float | None = None   # None: server time or last_access missing


@dataclass(frozen=True)
class Fit:
    """A verdict and the numbers behind it. Memory figures are bytes."""

    verdict: Verdict
    model: str
    message: str                        # one line, ready to print
    reason: str = ""                    # NOT_CHECKED only: which number
    ceiling_bytes: int | None = None
    committed_bytes: int | None = None
    weights_bytes: int | None = None    # the server's estimate
    kv_bytes: int | None = None         # estimate; None = window not estimated
    window_tokens: int | None = None    # after the model's own cap
    total_bytes: int | None = None      # committed + weights + KV (if any)
    # NEEDS_EVICTION: least recently used first, as the server evicts, up to
    # enough to make room for the weights.
    evict: tuple[Eviction, ...] = ()
    eviction_sufficient: bool = False   # False: `evict` frees too little


def _gib(value: int | None) -> str:
    return "not reported" if value is None else f"{value / 1024 ** 3:.1f} GiB"


def _evictions(state: ServerState, model: str, excess: int,
               ) -> tuple[tuple[Eviction, ...], bool]:
    """The models an oMLX load would push out to free `excess` bytes: neither
    pinned nor loading. Whether one is busy is not in the status fields."""
    candidates = sorted(
        (m for m in state.models or ()
         if m.id != model and m.loaded and not m.pinned and not m.is_loading),
        key=lambda m: (m.last_access is None, m.last_access or 0.0))
    out: list[Eviction] = []
    freed = 0
    for m in candidates:
        out.append(Eviction(m.id, _idle(state, m)))
        freed += m.resident_estimated_size or 0
        if freed >= excess:
            return tuple(out), True
    return tuple(out), False


def _idle(state: ServerState, m: ModelState) -> float | None:
    if state.server_time is None or m.last_access is None:
        return None
    return max(0.0, state.server_time - m.last_access)


def _named(evictions: tuple[Eviction, ...]) -> str:
    return ", ".join(
        f"{e.model} (idle time not reported)" if e.idle_s is None
        else f"{e.model} (idle {e.idle_s:.0f} s)" for e in evictions)


def fit(state: ServerState, model: str, window_tokens: int | None,
        kv_bytes_per_token: int | None) -> Fit:
    """Apply the policy table, first matching row wins."""
    record = state.model(model)
    weights = (record.resident_estimated_size or None) if record else None
    window = window_tokens if window_tokens and window_tokens > 0 else None
    if window and record and record.max_context_window:
        window = min(window, record.max_context_window)
    per_token = (kv_bytes_per_token
                 if kv_bytes_per_token and kv_bytes_per_token > 0 else None)
    kv = window * per_token if window and per_token else None
    ceiling = state.final_ceiling
    committed = state.current_model_memory
    total = (committed + weights + (kv or 0)
             if committed is not None and weights is not None else None)
    numbers = dict(ceiling_bytes=ceiling, committed_bytes=committed,
                   weights_bytes=weights, kv_bytes=kv, window_tokens=window,
                   total_bytes=total)

    def result(verdict: Verdict, message: str, **extra) -> Fit:
        return Fit(verdict, model, message, **numbers, **extra)

    def unchecked(reason: str, message: str = NO_NUMBER) -> Fit:
        return result(Verdict.NOT_CHECKED, message, reason=reason)

    if not state.queried:
        why = state.note or "not reported by this engine"
        return unchecked(why, f"server memory: {why}; fit NOT checked")
    # A load already under way counts as loaded: the committed figure may
    # include it, and adding its weights again would refuse it falsely.
    if record and (record.loaded or record.is_loading):
        verb = "already loaded" if record.loaded else "already loading"
        return result(
            Verdict.ALREADY_LOADED,
            f"server memory: {model} {verb}; committed {_gib(committed)}, "
            f"ceiling {_gib(ceiling or None)}")
    if not ceiling:
        return unchecked("guard off" if ceiling == 0 else "ceiling missing")
    if state.models is None:
        return unchecked("model status not read")
    if record is None:
        return unchecked("model not listed by the server")
    if weights is None:
        return unchecked("weights estimate missing")
    if weights > ceiling:
        return result(
            Verdict.WEIGHTS_EXCEED_CEILING,
            f"server memory: {model} weights ~{_gib(weights)} (estimate) "
            f"exceed the ceiling {_gib(ceiling)}")
    if record.loaded is None:
        return unchecked("loaded flag missing")
    if committed is None:
        return unchecked("committed memory missing")

    window_note = (f"KV ~{_gib(kv)} (estimate) for {window} tokens"
                   if kv is not None else "window not estimated")
    need = (f"committed {_gib(committed)} + weights ~{_gib(weights)} "
            f"(estimate), {window_note}")
    excess = committed + weights - ceiling
    if excess > 0:
        evict, enough = _evictions(state, model, excess)
        if not evict:
            action = "no evictable model is reported"
        elif enough:
            action = f"fits only by evicting {_named(evict)}"
        else:
            action = f"evicting {_named(evict)} frees too little"
        return result(
            Verdict.NEEDS_EVICTION,
            f"server memory: {model} does not fit beside what is loaded: "
            f"{need}; ceiling {_gib(ceiling)}; {action}",
            evict=evict, eviction_sufficient=enough)
    if kv is not None and total > ceiling:
        return result(
            Verdict.WINDOW_DOES_NOT_FIT,
            f"server memory: {model} weights fit but the full window does "
            f"not: {need} = ~{_gib(total)} against ceiling {_gib(ceiling)}")
    sum_note = f" = ~{_gib(total)}" if kv is not None else ""
    return result(
        Verdict.FITS,
        f"server memory: {model} fits: {need}{sum_note} within ceiling "
        f"{_gib(ceiling)}")
