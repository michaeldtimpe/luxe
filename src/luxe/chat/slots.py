"""Model-slot manager for the chat REPL.

Resolves chat/plan/code slots to concrete models and orchestrates the
sequential weight swaps oMLX requires (two ~25 GB weight-sets can't coexist).
Swap count + seconds are instrumented from day one (chat.sdd) so the slot
system's real-world cost is visible, not a mystery stall.

When every slot is the champion (the default), `backend_for` never swaps — the
swap path is dead code and the experience is identical to single-champion.
"""

from __future__ import annotations

import functools
import logging

import time
from dataclasses import dataclass, replace

from luxe.backend import Backend, BackendError
from luxe.cancel import CancelToken, raise_if_cancelled
from luxe.chat import origin as origin_mod
from luxe.chat import serverfit, serverstate
from luxe.chat.serverfit import Fit, Verdict
from luxe.config import BackendEntry, PipelineConfig

logger = logging.getLogger(__name__)

_SLOTS = ("chat", "plan", "code")

#: Deadline for the liveness probe behind `unreachable_hint` (seconds). Matches
#: `/doctor`'s ≤4s networked-line convention: this runs on a turn that has
#: ALREADY failed, in front of a user waiting for an explanation, so a hint
#: that cannot be produced in a few seconds is not worth producing.
_HINT_PROBE_TIMEOUT_S = 4.0

#: After a failed `/v1/models` catalog GET, how long `catalog()` answers []
#: from memory before asking the endpoint again (seconds).
_CATALOG_RETRY_S = 60.0

#: A model counts as quiet after this long without a request (seconds).
IDLE_BEFORE_EVICT_S = 120.0

#: How much newer than our own last request `last_access` must be before it is
#: someone else's (seconds). The `Date` header has whole seconds, and the
#: server closes its books on our request just after we got the last byte.
_OWN_REQUEST_SLACK_S = 2.0

#: How long a chat request waits out a pending unload of its model (seconds).
UNLOAD_WAIT_S = 60

UNLOAD_POLICIES = ("owner", "server")

#: The longest a terminal turn waits for the model in its way to go quiet (a
#: shorter wait could not succeed for one used just now), how often it asks the
#: server again, and how often it says so (seconds).
ROOM_WAIT_S = IDLE_BEFORE_EVICT_S + 10
_ROOM_POLL_S = 5.0
_ROOM_NOTICE_EVERY_S = 10.0


class TurnRefused(Exception):
    """The load gate refused a turn before its request.

    Not a `BackendError`: the server is fine, so neither self-repair nor
    auto-degrade may act on it. The text is the whole message for the user."""


@dataclass
class SwapStats:
    count: int = 0
    seconds: float = 0.0
    repairs: int = 0      # stale-oMLX restarts this session (luxe.repair)


class SlotManager:
    """Owns a single Backend and swaps the resident model on demand.

    `overrides` maps slot -> model_id and lets `/model <slot> <id>` repoint a
    slot at runtime without editing the config.
    """

    def __init__(
        self,
        cfg: PipelineConfig,
        *,
        on_status=None,
        manifest_host: str | None = None,
        unload_policy: str = "owner",
    ) -> None:
        if unload_policy not in UNLOAD_POLICIES:
            raise ValueError(f"unload_policy must be one of {UNLOAD_POLICIES}, "
                             f"not {unload_policy!r}")
        # "owner" (terminal): every unload goes through `release_model`.
        # "server" (browser tabs): this session never sends one.
        self.unload_policy = unload_policy
        self.cfg = cfg
        self.overrides: dict[str, str] = {}
        self.stats = SwapStats()
        self._on_status = on_status  # callable(str) for swap notices
        # Per-host manifest (chat-only): main/fallback pair for auto-degrade.
        # None when this host has no profile. `manifest_host` selects WHOSE
        # manifest governs: None = this machine (the chat-session rule,
        # chat.sdd) — chat never passes it, so sessions are untouched.
        # `luxe ready --backend <name>` passes the endpoint's host (the drill
        # rule, same as smoke) so a remote preflight judges the remote pair.
        self._manifest_host = manifest_host
        self.manifest = cfg.host_manifest(manifest_host)
        # Degrade state: when the manifest main can't be served/loaded, every
        # resolution of `main` is rerouted to `degraded_to` and the switch is
        # announced ONCE via on_status. Manual /model overrides still win.
        self.degraded_from: str | None = None
        self.degraded_to: str | None = None
        # A manifest whose fallback IS its main (the 8 GB host: one 4B model, "same
        # model, told loudly") has nothing to reroute to, but the failure is
        # still announced — once. See `_degrade`.
        self._same_model_announced = False
        self._catalog_checked = False
        # Single-residency policy (2026-07-30, user decision): ONE model in
        # RAM per host — the headroom is reserved for context. The swap path
        # always enforced this; this flag makes the first-use path enforce it
        # too (a session inheriting someone else's resident model would
        # otherwise leave two loaded on a big-RAM host).
        self._residency_enforced = False
        # B5: models THIS session caused to load, on any endpoint. Exit frees
        # only these: evicting a model we didn't load means pulling weights
        # out from under whoever did.
        self._loaded_by_us: set[str] = set()
        # When this session's last request to each model ended, as
        # `_clocks()`. Two clocks because neither is enough: wall time can be
        # stepped, monotonic time can stop while the machine sleeps.
        self._last_request: dict[str, tuple[float, float]] = {}
        self._clocks = lambda: (time.time(), time.monotonic())
        self._sleep = time.sleep
        # Window override, cancel token, wait for room: see `expect_turn`.
        self._expected: tuple[int, CancelToken | None, float] = (0, None, 0)
        self._left_loaded_said: set[str] = set()
        # Fit warnings already shown: (backend, model), or (backend, "") for
        # "not checked", which is about the server and not about one model.
        self._fit_said: set[tuple[str, str]] = set()
        # Full `/v1/models` payloads per backend name (`/model find`). One GET
        # per endpoint per session; a cloud catalog is ~300 records.
        self._catalog_cache: dict[str, list[dict] | None] = {}
        # When the last catalog GET per backend FAILED (monotonic). A failure
        # used to cache nothing, so on a flaky network every caller re-paid
        # the 30s connect timeout — including `ctx_ceiling`, which the status
        # bar reached from its 10 Hz render. Retried after _CATALOG_RETRY_S.
        self._catalog_failed_at: dict[str, float] = {}
        # Multi-backend (chat-only): build from the config's default backend
        # entry so per-endpoint timeout/api-key settings apply from turn one.
        # Configs without `backends:` synthesize a single "local" entry from
        # omlx_base_url — byte-identical behaviour to the single-backend days.
        self.backend_name = cfg.default_backend_name()
        # Slots pinned by this endpoint's `default_model:`, reported by the UI
        # after a `/backend` switch. Resolved BEFORE `_resident` below, which
        # reads `model_for("chat")` — starting a session on an endpoint that
        # declares one must not first believe the manifest model is warm there.
        self.default_model_applied: str = ""
        self._apply_entry_default_model()
        # Start resident on the chat slot's model — that's the conversational
        # default and the model we keep warm.
        self._resident = self.model_for("chat")
        self.backend = self._build_backend(cfg.backend_entry(self.backend_name))

    def _endpoint_is_shared(self) -> bool:
        """True when other clients may be using the ACTIVE endpoint (B5).

        Single-residency ("one model in RAM per host") is a policy about a box
        luxe owns. Applied to a fleet endpoint it evicts other hosts' models
        mid-turn — observed 2026-07-30, when a 30-second /doctor spot-check
        pulled the weights out from under a running gitaudit.
        """
        try:
            return self.cfg.backend_entry(self.backend_name).is_shared()
        except Exception:
            return False

    def _build_backend(self, entry: BackendEntry) -> Backend:
        """Backend from a config entry, through the one shared constructor
        (`BackendEntry.build_backend`): key resolved from the entry's env-var
        name via luxe.secrets (env → secrets.env → keychain; never YAML),
        `backend_kwargs()`, and the display-only `engine_label` — so a failed
        request names the stack it was really talking to (before 2026-08-24
        every failure said "oMLX", even on OpenRouter; session 168f1825a1fd,
        `acceptance/chat_bigread_2026_08_24/EVIDENCE.md` finding 1). Passes
        this module's `Backend` so the tests that patch it keep working.

        Chat requests also wait out a pending unload, and each one is noted
        for `release_model`. Both are set on the instance, so the benchmark
        and maintain backends are unaffected."""
        backend = entry.build_backend(self._resident, backend_cls=Backend)
        backend.unload_wait_s = UNLOAD_WAIT_S
        send = getattr(backend, "chat", None)
        if send is not None:
            @functools.wraps(send)
            def chat(*args, **kwargs):
                model = backend.model
                try:
                    return send(*args, **kwargs)
                finally:
                    self._last_request[model] = self._clocks()
            backend.chat = chat
        return backend

    # -- resolution ---------------------------------------------------------

    def model_for(self, slot: str) -> str:
        if slot not in _SLOTS:
            raise KeyError(f"Unknown slot {slot!r}; expected one of {_SLOTS}.")
        if slot in self.overrides:
            return self.overrides[slot]
        resolved = self.cfg.model_for_slot(slot, manifest_host=self._manifest_host)
        # Auto-degrade reroute (manifest main -> fallback). Explicit /model
        # overrides bypass this on purpose: picking a model by hand is an
        # instruction, not a default to second-guess.
        if self.degraded_from is not None and resolved == self.degraded_from:
            return self.degraded_to or resolved
        return resolved

    def slot_models(self) -> dict[str, str]:
        return {s: self.model_for(s) for s in _SLOTS}

    def role_for(self, slot: str):
        """RoleConfig that drives `run_single` for turns routed to `slot`.

        Carries the manifest's per-MODEL settings (`max_steps`, `num_ctx`,
        `reasoning_roundtrip`, `failed_output`) for the model the slot
        CURRENTLY resolves to (overrides and auto-degrade included), so a
        session that degrades drops back to the fallback's settings."""
        role = self.cfg.role(self.cfg.slot_config(slot).role)
        if self.manifest is not None:
            man, model = self.manifest, self.model_for(slot)
            update: dict = {}
            if man.max_steps.get(model):
                update["max_steps"] = man.max_steps[model]
            if man.num_ctx.get(model):
                update["num_ctx"] = man.num_ctx[model]
            if model in man.reasoning_roundtrip:
                update["reasoning_roundtrip"] = True
            if model in man.failed_output:
                update["failed_output"] = True
            if update:
                role = role.model_copy(update=update)
        return role

    def ctx_ceiling(self, slot: str) -> int:
        """Hard num_ctx ceiling for `/ctx` on this slot.

        Two sources, and the ENDPOINT wins when it has one. If its catalog
        states a `context_length` for the model this slot resolves to, that IS
        the ceiling: it is the serving stack's own answer about the model it is
        running, where `num_ctx_max` and the manifest `ctx_max` are statements
        about how much KV cache THIS box can hold — meaningless for weights on
        somebody else's hardware, and wrong by a factor of 32 in practice (a
        session on a 1,048,576-token hosted model sat clamped at the local
        32K default, 2026-08-17).

        Otherwise, unchanged: the role's `num_ctx_max` (or its `num_ctx` when
        no expansion is configured), REPLACED by the host manifest's per-MODEL
        `ctx_max` when the model this slot currently resolves to has one, in
        either direction (2026-12-30: `big`'s Glimmer goes past the role's 256K).
        Overrides and auto-degrade included, so a session that lands on the
        fallback gets the fallback's ceiling automatically.
        """
        served = self.catalog_context_length(self.model_for(slot))
        if served:
            return served
        if self.manifest is not None:
            cap = self.manifest.ctx_max.get(self.model_for(slot), 0)
            if cap:
                return cap
        role = self.role_for(slot)
        return role.num_ctx_max or role.num_ctx

    def default_num_ctx(self, slot: str) -> int:
        """The window a turn uses when the user hasn't set one with `/ctx`.

        The role's `num_ctx` everywhere except a BILLABLE endpoint, where it
        is `BILLABLE_DEFAULT_NUM_CTX` clamped to the ceiling. That is a cost
        decision, not a capability one — the window governs how much history
        and tool output compaction carries forward, and carried prompt tokens
        are what a metered provider charges for on every step (chat/session.py).
        """
        from luxe.chat.session import BILLABLE_DEFAULT_NUM_CTX

        role = self.role_for(slot)
        if not self.is_billable():
            return role.num_ctx
        return min(BILLABLE_DEFAULT_NUM_CTX, self.ctx_ceiling(slot)) or role.num_ctx

    def catalog_context_length(self, model_id: str) -> int:
        """Window the ENDPOINT reports for `model_id`, or 0 when it doesn't.

        Reads `context_length`, falling back to `top_provider.context_length`
        (both appear on OpenRouter's `/v1/models` records; a provider-specific
        figure is the one that binds when the two differ, but the top-level
        value is the model's and is what the picker quotes).

        Deliberately does NOT warm the catalog on a local endpoint: oMLX and
        llama-server report ids only, so the GET could never answer, and
        `ctx_ceiling` runs on every turn. A local endpoint therefore keeps its
        exact pre-2026-08-17 call pattern, and answers from the cache if some
        other command (`/model find`) already filled it.
        """
        if not model_id:
            return 0
        cached = self._catalog_cache.get(self.backend_name)
        if cached is None:
            if not self.is_billable():
                return 0
            cached = self.catalog()
        for rec in cached or []:
            if not isinstance(rec, dict) or rec.get("id") != model_id:
                continue
            top = rec.get("top_provider")
            for raw in (rec.get("context_length"),
                        (top or {}).get("context_length")
                        if isinstance(top, dict) else None):
                try:
                    n = int(raw)
                except (TypeError, ValueError):
                    continue
                if n > 0:
                    return n
        return 0

    def set_override(self, slot: str, model_id: str) -> None:
        if slot not in _SLOTS:
            raise KeyError(f"Unknown slot {slot!r}; expected one of {_SLOTS}.")
        self.overrides[slot] = model_id

    # -- per-endpoint default model (chat-only) ------------------------------

    def _apply_entry_default_model(self) -> list[str]:
        """Point every UNPINNED slot at the active entry's `default_model:`.

        Slot defaults otherwise come from this HOST's manifest (or the
        champion), which is a set of local weight ids. On an endpoint serving
        a different catalog those resolve to nothing, so a session that opened
        there sat pointed at a model the server has never heard of until the
        user ran `/model all <id>`. Declaring the model on the ENTRY closes
        that; it is config-driven selection, not engine-driven — the engine
        field is not consulted here at all.

        It is a DEFAULT, so it yields to anything the user actually chose:

          - a runtime `/model <slot> <id>` override (a typed instruction), and
          - a startup `--chat/plan/code-model` flag or a `slots:` block entry,
            both of which arrive as a non-empty `SlotConfig.model_key`.

        Returns the slots it pinned ([] when the entry declares nothing, which
        is every local entry — their resolution is untouched).
        """
        self.default_model_applied = ""
        try:
            model_id = (self.cfg.backend_entry(self.backend_name)
                        .default_model or "").strip()
        except Exception:
            return []
        if not model_id:
            return []
        applied: list[str] = []
        for slot in _SLOTS:
            if slot in self.overrides:
                continue                       # the user already said otherwise
            try:
                if self.cfg.slot_config(slot).model_key:
                    continue                   # --<slot>-model / a `slots:` pin
            except Exception:
                continue
            self.overrides[slot] = model_id
            applied.append(slot)
        if applied:
            self.default_model_applied = model_id
        return applied

    @property
    def resident(self) -> str:
        return self._resident

    def active_entry(self) -> BackendEntry | None:
        """The `backends:` entry behind the active endpoint, or None.

        Guarded: every caller has a sane default for None, so a config luxe
        cannot read degrades to the pre-multi-engine behaviour instead of
        raising into a render path. The predicates below are the ONE guarded
        way to ask the entry a question (doctor, cost, and the commands used
        to each wrap `active_entry().is_…()` in their own try/except).
        """
        try:
            return self.cfg.backend_entry(self.backend_name)
        except Exception:
            return None

    def _ask_entry(self, question: str, default):
        entry = self.active_entry()
        if entry is None:
            return default
        try:
            return getattr(entry, question)()
        except Exception:
            return default

    def engine_label(self) -> str:
        """How to name the active endpoint in user-facing text ("oMLX" by
        default) — so a message never asserts the wrong serving stack."""
        return self._ask_entry("engine_label", "oMLX")

    def is_omlx(self) -> bool:
        """The active endpoint runs oMLX (the default when unknown)."""
        return bool(self._ask_entry("is_omlx", True))

    def is_cloud(self) -> bool:
        """The active endpoint is the hosted cloud engine (openrouter): no
        local process to start, no weights on this disk, and a key that is
        fatal rather than cosmetic. False when unknown."""
        return bool(self._ask_entry("is_openrouter", False))

    def is_billable(self) -> bool:
        """Tokens on the active endpoint cost money. False when unknown."""
        return bool(self._ask_entry("is_billable", False))

    def available_models(self) -> list[str]:
        """Selectable model ids: what the server serves, filtered to the roster.

        Guarded — returns [] if the server is unreachable so `/model` never
        crashes when oMLX is down. The roster keeps stale bake-off entries and
        HF-cache aliases out of the picker (chat-only; see config.visible). The
        ACTIVE entry's own `visible_models` wins when it has one: a cloud
        catalog cannot be governed by a list of local weight ids.
        """
        try:
            served = self.backend.list_models()
        except Exception:
            return []
        return self.cfg.visible(served, entry=self.active_entry())

    def catalog(self) -> list[dict]:
        """Full `/v1/models` records for the active endpoint, cached.

        `/model find` needs the fields `list_models()` throws away (pricing,
        supported_parameters) and a cloud catalog is ~300 entries, so the GET
        is paid once per endpoint per session. Guarded: [] when unreachable.
        """
        if self._catalog_cache.get(self.backend_name) is None:
            failed = self._catalog_failed_at.get(self.backend_name)
            if failed is not None and time.monotonic() - failed < _CATALOG_RETRY_S:
                return []
            try:
                records = self.backend.list_models_full()
            except Exception:
                self._catalog_failed_at[self.backend_name] = time.monotonic()
                return []
            self._catalog_failed_at.pop(self.backend_name, None)
            self._catalog_cache[self.backend_name] = records
            # A catalog that declares `supported_parameters` is a first-party
            # answer to "can this model call tools?" — better than the
            # fail-open UNKNOWN a remote endpoint otherwise gets.
            try:
                from luxe.chat import modelcaps
                modelcaps.note_catalog(
                    getattr(self.backend, "base_url", "") or "", records)
            except Exception:
                pass
        return self._catalog_cache[self.backend_name] or []

    def catalog_is_larger_than_roster(self) -> bool:
        """True when this endpoint serves more models than `/model` lists.

        Only ever True where a per-backend roster is deliberately hiding a
        large catalog (the cloud entry) — it uses the ALREADY-FETCHED id list
        and never triggers the full-catalog GET, so a local `/model` costs the
        same as it always did.
        """
        entry = self.active_entry()
        if entry is None or not entry.visible_models:
            return False
        try:
            return len(self.backend.list_models()) > len(entry.visible_models)
        except Exception:
            return False

    # -- backend switching (multi-backend, chat-only) ------------------------

    def probe_backend(self, name: str) -> bool:
        """Health-check a configured backend without switching to it. The
        active backend reuses the live client; others get a throwaway."""
        if name == self.backend_name:
            return self.backend.health()
        try:
            return self._build_backend(self.cfg.backend_entry(name)).health()
        except Exception:
            return False

    def switch_backend(self, name: str) -> list[str]:
        """Point the session at another configured oMLX endpoint.

        Builds a fresh Backend from the entry (base_url / env-resolved api_key /
        timeout_s), health-checks it, and drops any `/model` slot overrides
        whose model ids don't resolve on the new server (returned for the UI to
        report). The OLD server is left untouched — no unloads there; it may be
        the endpoint that just went down. The resident model is reset so the
        next turn re-confirms weights on the NEW server.

        Raises KeyError for an unknown name, BackendError if unreachable.
        """
        entry = self.cfg.backend_entry(name)
        backend = self._build_backend(entry)
        if not backend.health():
            raise BackendError(
                f"backend {name!r} unreachable at {entry.base_url}")
        try:
            available = set(backend.list_models())
        except Exception:
            available = set()
        dropped = [s for s in _SLOTS
                   if s in self.overrides and self.overrides[s] not in available]
        for s in dropped:
            del self.overrides[s]
        self.backend = backend
        self.backend_name = name
        # Now that the new entry is active, let it name its own default model
        # for the slots nobody pinned. Runs AFTER the drop above so a surviving
        # explicit override (one the new server does serve) keeps its slot.
        self._apply_entry_default_model()
        # Unknown residency on the new server: force the next backend_for() to
        # confirm/load the target there (never unloads the old server) — and
        # re-enforce single-residency on the NEW server's first use.
        self._resident = ""
        self._residency_enforced = False
        # What we loaded, used and reported was on the old server.
        self._loaded_by_us.clear()
        self._last_request.clear()
        self._left_loaded_said.clear()
        # Prime this endpoint's model provenance while we're off the UI thread,
        # so the status bar's origin marker is right from the first render.
        try:
            origin_mod.origins_for_backend(backend)
        except Exception:
            pass
        return dropped

    def unreachable_hint(self) -> str | None:
        """One line for a failed turn, keyed on whether the ENDPOINT is the
        thing that failed — or None when the config offers nowhere to go.

        Two outcomes, and the difference is the whole point (2026-08-24):

        * endpoint does not answer  → today's `/backend` escape hatch, VERBATIM.
          The fleet's outage path reads this string; it must not drift.
        * endpoint answers          → say so, and do NOT prescribe a switch.

        Before this, ANY turn-level backend error printed the escape hatch as
        soon as two backends were configured — no probe, no evidence. On
        2026-08-24 (session 168f1825a1fd) a turn that died on an oversized
        payload printed "openrouter OpenRouter unreachable — try /backend
        local" while OpenRouter was demonstrably up (turns succeeded on it at
        18:42 and 18:45 in the same session), and the `local` it advised has a
        32K window that had already failed the identical way half an hour
        earlier. Wrong diagnosis, wrong remedy, both stated confidently. See
        `acceptance/chat_bigread_2026_08_24/EVIDENCE.md` finding 2.

        The probe runs on the FAILURE path only, is bounded to
        `_HINT_PROBE_TIMEOUT_S`, and is fully guarded: an endpoint that cannot
        answer QUICKLY is treated as unreachable, i.e. today's behaviour. A
        hint must never hang or crash a turn that has already failed.
        """
        entries = self.cfg.backend_entries()
        if len(entries) < 2:
            return None
        other = next((n for n in entries if n != self.backend_name), None)
        if other is None:
            return None
        if self._endpoint_answers():
            return (f"{self.backend_name} {self.engine_label()} answered a "
                    f"health check — the endpoint is up, so this request "
                    f"failed on its own (this session's debug.log has the "
                    f"retry history)")
        return (f"{self.backend_name} {self.engine_label()} unreachable — "
                f"try /backend {other}")

    def _endpoint_answers(self) -> bool:
        """Bounded, guarded liveness probe for the ACTIVE endpoint.

        False on anything that is not a clean "yes" — unreachable, slow,
        raising, or a duck-typed backend that cannot take the bound. False is
        the pre-2026-08-24 answer, so every degraded case keeps the behaviour
        the outage path was written against.
        """
        probe = getattr(self.backend, "health", None)
        if probe is None:
            return False
        try:
            return bool(probe(timeout_s=_HINT_PROBE_TIMEOUT_S))
        except TypeError:
            # A Backend double predating the bound. Ask it the only way it
            # knows; it is a test/fake, so there is nothing to hang on.
            pass
        except Exception:
            return False
        try:
            return bool(probe())
        except Exception:
            return False

    # -- auto-degrade (manifest fallback, chat-only) --------------------------

    def _degrade(self, reason: str) -> bool:
        """Reroute the manifest main to its fallback for the rest of the
        session. Returns True when a degrade actually happened. Loud by
        contract: a session silently running a different model than asked
        is the failure mode this exists to kill."""
        m = self.manifest
        if m is None or not m.fallback or self.degraded_from is not None:
            return False
        if m.fallback == m.main:
            self._announce_same_model(reason)
            return False
        self.degraded_from = m.main
        self.degraded_to = m.fallback
        # Residency belief may refer to the failed main; force the next
        # backend_for() to confirm/load the fallback.
        if self._resident == m.main:
            self._resident = ""
        if self._on_status:
            self._on_status(
                f"⚠ DEGRADED: {m.main} unavailable ({reason}) — "
                f"running on fallback {m.fallback}. "
                f"Fix the main model and /model chat {m.main} to restore.")
        return True

    def _announce_same_model(self, reason: str) -> str | None:
        """The "same model, told loudly" degrade (the 8 GB host's manifest declares its
        main as its own fallback): there are no other weights to run, so no
        reroute — but the session must not fail SILENTLY either, which is
        what the old `fallback == main` early-return did. Announces once;
        returns the notice (None when already announced)."""
        if self._same_model_announced:
            return None
        self._same_model_announced = True
        m = self.manifest
        notice = (f"⚠ {m.main} unavailable ({reason}) — its declared "
                  "fallback is the same model, so there is nothing to "
                  "degrade to. Check the server (`luxe ready`), then /retry.")
        if self._on_status:
            self._on_status(notice)
        return notice

    def _served_models(self) -> set[str] | None:
        """Server catalog, or None when the endpoint can't answer (down /
        transient) — callers must treat None as "unknown", not "empty"."""
        try:
            return set(self.backend.list_models())
        except Exception:
            return None

    def try_self_repair(self, error_text: str) -> str | None:
        """Called by the front-ends after a turn-level BackendError, BEFORE
        `note_turn_failure`. When the failure carries the stale-oMLX
        signature (luxe.repair) and the active endpoint is a local,
        brew-installed oMLX, restart it, wait for health, and return a
        user-facing notice (the operator must see that luxe restarted a
        server). None = not a repair case, or the repair was refused
        (cooldown, remote endpoint, other engine) — the caller falls
        through to the fallback-degrade path exactly as before.

        Ordering matters: degrading to the fallback on a stale process is
        the WRONG diagnosis — the fallback fails the same lazy import
        (2026-09-11: both 409s in one smoke). Repair first, degrade second.
        """
        try:
            from luxe.repair import looks_stale, repair_omlx

            if not looks_stale(error_text):
                return None
            try:
                engine = self.cfg.backend_entry(self.backend_name).engine
            except Exception:
                engine = "omlx"
            if self._on_status:
                self._on_status("⟳ stale oMLX detected — restarting it")
            res = repair_omlx(base_url=self.backend.base_url,
                              health=self.backend.health,
                              error_text=error_text, engine=engine)
            logger.warning("self-repair: %s | %s", res.detail,
                           " → ".join(res.steps))
            if not res.attempted:
                return None
            self.stats.repairs += 1
            if res.ok:
                return (f"restarted a stale oMLX ({res.reason}) in "
                        f"{res.seconds:.0f}s — /retry to re-run your message")
            return (f"tried to restart a stale oMLX and it did not come back "
                    f"({' → '.join(res.steps)}) — `brew services info omlx`, "
                    "`tail ~/.omlx/omlx.log`")
        except Exception as e:  # noqa: BLE001 - repair must never take a turn down
            logger.error("self-repair crashed: %s", e)
            return None

    def note_turn_failure(self) -> str | None:
        """Called by the front-ends after a turn-level BackendError. When the
        endpoint itself is healthy but the manifest main was the model that
        failed (oMLX lazy-loads on first request, so missing/corrupt weights
        surface HERE, not at swap time), degrade and return a user-facing
        notice. Returns None when this isn't a degrade case (endpoint down,
        non-manifest model, no fallback, already degraded)."""
        m = self.manifest
        if m is None or self.degraded_from is not None:
            return None
        current = self.backend.model
        if current != m.main:
            return None
        try:
            healthy = self.backend.health()
        except Exception:
            healthy = False
        if not healthy:
            return None  # endpoint problem, not a model problem
        reason = "turn failed while the endpoint is healthy"
        if m.fallback and m.fallback == m.main:
            if self._announce_same_model(reason):
                return ("no other model to fall back to — /retry once "
                        "`luxe ready` is green")
            return None
        if self._degrade(reason):
            return (f"switched to fallback {m.fallback} — "
                    f"/retry to re-run your message on it")
        return None

    # -- swap orchestration -------------------------------------------------

    def expect_turn(self, *, num_ctx: int = 0,
                    cancel: CancelToken | None = None) -> None:
        """The next `backend_for` serves a turn someone watches: check the fit
        with its `/ctx` override, and wait for room up to ROOM_WAIT_S. Without
        this call (exit notes, `/init`) there is no wait."""
        self._expected = (num_ctx, cancel, ROOM_WAIT_S)

    def backend_for(self, slot: str) -> Backend:
        """Return a Backend whose resident model matches `slot`, swapping
        weights (quiet models out + thermal_guard) only when the target
        differs.

        First use also verifies the target against the server catalog: the
        resident model is assumed, never confirmed, at construction (gotcha:
        a missing-weights main would otherwise fail only at request time).

        Every call reads the server once, before residency is believed: the
        server unloads idle models on its own. Raises `TurnRefused` when the
        model cannot be loaded without harm (`_gate`)."""
        num_ctx, cancel, wait_s = self._expected
        self._expected = (0, None, 0)
        target = self.model_for(slot)
        if not self._catalog_checked:
            served = self._served_models()
            if served is not None:
                self._catalog_checked = True
                m = self.manifest
                if (m is not None and target == m.main
                        and target not in served and m.fallback in served
                        and self._degrade("not in the server catalog")):
                    target = self.model_for(slot)
        state = self.read_server()
        while True:
            state = self._gate(target, slot, state, num_ctx, cancel, wait_s)
            believed = self._resident
            self._learn_residency(state, target)
            if target != believed:
                self._residency_enforced = True
                swapped, state = self._swap_to(target, slot, state)
                if not swapped:          # degraded, which happens once
                    target = self.model_for(slot)
                    continue
            elif not self._residency_enforced or target != self._resident:
                # One model resident per host (headroom is for ctx), as far as
                # that disturbs nobody: on first use, and again when the server
                # dropped ours. Our request loads it; that is not a swap.
                state = self._make_room_for(target, "first use", state)
                self._residency_enforced = True
            self._resident = target
            self.backend.model = target
            self._say_loading(target, state)
            return self.backend

    def _swap_to(self, target: str, slot: str, state: serverstate.ServerState,
                 ) -> tuple[bool, serverstate.ServerState]:
        """`(swapped, state after making room)`. False: the target did not
        come up and the session degraded, so the slot has another model now."""
        if self._on_status:
            # Say where the incoming weights come from — a swap that streams
            # ~30 GB off a NAS or hits a remote host should never look like a
            # local disk read (chat/origin.py).
            try:
                org = origin_mod.origin_for(self.backend, target)
                whence = f" · {org.glyph} {org.label}"
            except Exception:
                whence = ""
            self._on_status(
                f"swapping weights: {self._resident} → {target} "
                f"(slot: {slot}){whence}"
            )
        t0 = time.monotonic()
        # Free the doubled RAM before loading the new weights.
        state = self._make_room_for(target, "swap", state)
        self.backend.model = target
        # Confirm the target is resident before the first chat call. The
        # guard's verdict used to be discarded; for the manifest main a False
        # here (not in the catalog within the wait) now triggers the fallback
        # instead of a doomed first request.
        ok = self.backend.thermal_guard(target)
        elapsed = time.monotonic() - t0
        self.stats.count += 1
        self.stats.seconds += elapsed
        if (not ok and self.manifest is not None
                and target == self.manifest.main
                and self._degrade("did not come up after a weight swap")):
            return False, state
        return True, state

    # -- the load gate ------------------------------------------------------

    def fit_for(self, slot: str, state: serverstate.ServerState,
                num_ctx: int = 0) -> Fit:
        """Whether `slot`'s model fits the server, with the window a turn on
        it would use (`num_ctx`: the `/ctx` override, 0 = the default)."""
        model = self.model_for(slot)
        window = min(num_ctx or self.default_num_ctx(slot),
                     self.ctx_ceiling(slot))
        kv = self.manifest.kv_bytes_for(model) if self.manifest else None
        return serverfit.fit(state, model, window, kv)

    def first_warning(self, f: Fit) -> bool:
        """True when this fit has a warning (the turn goes on all the same)
        that this session has not shown yet."""
        if f.verdict not in (Verdict.WINDOW_DOES_NOT_FIT, Verdict.NOT_CHECKED):
            return False
        key = (self.backend_name,
               "" if f.verdict is Verdict.NOT_CHECKED else f.model)
        if key in self._fit_said:
            return False
        self._fit_said.add(key)
        return True

    def _gate(self, target: str, slot: str, state: serverstate.ServerState,
              num_ctx: int, cancel: CancelToken | None,
              wait_s: float) -> serverstate.ServerState:
        """Refuse, wait, warn or pass, by the verdict for `target`. Returns
        the state the turn goes on with. Nothing it cannot read is a reason to
        refuse: the server's own memory guard is the backstop."""
        f = self.fit_for(slot, state, num_ctx)
        if f.verdict is Verdict.NEEDS_EVICTION:
            state, f = self._wait_for_room(f, slot, state, num_ctx, cancel,
                                           wait_s)
        if f.verdict is Verdict.WEIGHTS_EXCEED_CEILING:
            self._refuse(f, "pick a smaller model with `/model`")
        # An engine that never reports memory: nothing the user could do.
        if self._on_status and state.queried and self.first_warning(f):
            self._on_status(f.message)
        return state

    def _refuse(self, f: Fit, hint: str) -> None:
        logger.warning("turn refused: %s", f.message)
        raise TurnRefused(f"{f.message}. Nothing was sent: {hint}.")

    def _wait_for_room(self, f: Fit, slot: str, state: serverstate.ServerState,
                       num_ctx: int, cancel: CancelToken | None, wait_s: float,
                       ) -> tuple[serverstate.ServerState, Fit]:
        """Wait for the models in the way to go quiet and evict them, or
        refuse. Refuses at once where waiting cannot help: a browser session
        never evicts, nobody evicts another host's model (B5), and a model
        whose idle time is not reported never counts as quiet.

        `wait_s` is the cap. The notice gives the time until the models would
        be quiet; one that is used again moves that, never the cap.

        The rule is "asked", not "idle": a model only this session used is in
        nobody's way, so `/model` on a small host needs no two-minute pause."""
        if self.unload_policy == "server":
            self._refuse(f, "try again later (the server frees idle models "
                            "itself)")
        began, noticed = self._clocks()[1], None
        while f.verdict is Verdict.NEEDS_EVICTION:
            in_the_way = [e.model for e in f.evict]
            hint = "try again later, or free an idle model with `/unload`"
            idle = [e.idle_s for e in f.evict if e.idle_s is not None]
            if (not f.eviction_sufficient or len(idle) < len(in_the_way)
                    or (self._endpoint_is_shared()
                        and not self._loaded_by_us.issuperset(in_the_way))):
                self._refuse(f, hint)
            if not any(self._busy(state) or self._in_use(state, mid, "asked")
                       for mid in in_the_way):
                state = self._make_room_for(f.model, "room for a load", state,
                                            rule="asked")
                f = self.fit_for(slot, state, num_ctx)
                if f.verdict is not Verdict.NEEDS_EVICTION:
                    break
            waited = self._clocks()[1] - began
            if waited >= wait_s:
                self._refuse(f, f"still in use after {waited:.0f} s; {hint}"
                             if wait_s else hint)
            if self._on_status and (noticed is None
                                    or waited - noticed >= _ROOM_NOTICE_EVERY_S):
                noticed = waited
                # One poll of margin; the whole cap while requests are running.
                at_most = wait_s if self._busy(state) else min(
                    wait_s, waited + _ROOM_POLL_S
                    + max(0.0, IDLE_BEFORE_EVICT_S - min(idle)))
                self._on_status(f"waiting for {', '.join(in_the_way)} to go "
                                f"idle ({waited:.0f}s of at most {at_most:.0f}s)")
            self._pause(min(_ROOM_POLL_S, wait_s - waited), cancel)
            state = self.read_server()
            f = self.fit_for(slot, state, num_ctx)
        return state, f

    def _pause(self, seconds: float, cancel: CancelToken | None) -> None:
        """Sleep in short steps, so a cancel ends the wait at once."""
        until = self._clocks()[1] + seconds
        while True:
            if cancel is not None:
                raise_if_cancelled(cancel)
            left = until - self._clocks()[1]
            if left <= 0:
                return
            self._sleep(min(0.2, left))

    def _say_loading(self, target: str, state: serverstate.ServerState) -> None:
        """Say that the coming request loads the model, and how long that
        took the server before, if it has measured it at least twice."""
        model = state.model(target)
        if (not self._on_status or model is None or model.loaded is not False
                or model.is_loading):
            return
        size = model.resident_estimated_size
        if not size:
            self._on_status(f"loading {target} (size not reported)")
            return
        gb = size / 1024 ** 3
        per_gb = state.load_seconds_per_gb_estimate
        measured = per_gb and (state.load_time_observations or 0) >= 2
        self._on_status(
            f"loading {target} (~{gb:.0f} GB, "
            + (f"estimated ~{max(1, round(gb * per_gb))} s)" if measured
               else "load time not measured yet)"))

    # -- unloading ----------------------------------------------------------

    def read_server(self) -> serverstate.ServerState:
        """What the active server says now. Never raises."""
        if getattr(self.backend, "_client", None) is None:
            # A Backend double in a test: there is no server to ask.
            return serverstate.ServerState(
                queried=False, note=serverstate.NOT_BY_ENGINE)
        try:
            return serverstate.read_state(self.backend)
        except Exception as e:  # noqa: BLE001 - a guard must not end the turn
            logger.warning("server state unreadable: %s", e)
            return serverstate.ServerState(
                failures=((serverstate.MODELS, type(e).__name__),))

    def release_model(self, model_id: str, reason: str, *,
                      rule: str = "own") -> tuple[bool, str]:
        """Unload one model if that disturbs nobody: `(done, why)`.

        The ONE place chat sends an unload from. `reason` is for the log;
        `why` is one line for the user. `rule` says what must hold, beyond
        every read having worked and no request running or waiting:

        - "own" (exit): this session loaded it, and nobody used it after this
          session's own last request to it.
        - "idle" (first use, swap): nobody used it for IDLE_BEFORE_EVICT_S.
        - "asked" (`/unload`, and a load that does not fit without it): idle
          that long, or used last by this session.
        - "force" (`/unload --force`): nothing at all is checked.

        A "server" session is refused under every rule.

        Residual risk: the server has no "unload if idle" route, and its
        unload aborts running requests. A request that arrives between the
        check and the POST is still cut off. The check is therefore made here,
        immediately before the POST, never by the caller.
        """
        if self.unload_policy == "server":
            why = ("a browser session never unloads; the server frees idle "
                   "models itself")
        elif rule == "own" and model_id not in self._loaded_by_us:
            why = "this session did not load it"
        elif rule == "force":
            why = ""
        else:
            state = self.read_server()
            why = self._busy(state) or self._in_use(state, model_id, rule)
            if not why and state.model(model_id).loaded is False:
                self._loaded_by_us.discard(model_id)
                return True, "already unloaded"
        if why:
            logger.info("left %s loaded (%s): %s", model_id, reason, why)
            return False, why
        # False also covers 202: accepted, still aborting what was running.
        done = bool(self.backend.unload_model(model_id))
        logger.info("unload %s (%s): %s", model_id, reason,
                    "done" if done else "not confirmed")
        if not done:
            return False, "unload sent, but the server has not confirmed it"
        self._loaded_by_us.discard(model_id)
        return True, "unloaded"

    @staticmethod
    def _busy(state: serverstate.ServerState) -> str:
        """Why nothing may be unloaded from this server now, or ""."""
        if not state.queried:
            return f"model use is {state.note}"
        for route in (serverstate.HEALTH, serverstate.MODELS, serverstate.STATUS):
            if why := state.failure(route):
                return f"could not read {route} ({why})"
        for count, doing in ((state.active_requests, "running"),
                             (state.waiting_requests, "waiting")):
            if count is None:
                return f"the server did not report its {doing} requests"
            if count:
                return f"{count} request{'s' * (count != 1)} {doing} on the server"
        return ""

    def _in_use(self, state: serverstate.ServerState, model_id: str,
                rule: str) -> str:
        """Why `rule` does not allow unloading this model, or ""."""
        model = state.model(model_id)
        if model is None or model.loaded is None:
            return "the server did not report whether it is loaded"
        if model.is_loading:
            return "it is being loaded"
        if not model.loaded:
            return ""
        if model.last_access is None or state.server_time is None:
            return "the server did not report when it was last used"
        idle_s = max(0.0, state.server_time - model.last_access)
        quiet = idle_s >= IDLE_BEFORE_EVICT_S
        if rule == "idle":
            return "" if quiet else (f"used {idle_s:.0f}s ago (evicted after "
                                     f"{IDLE_BEFORE_EVICT_S:.0f}s idle)")
        if rule == "asked" and quiet:
            return ""
        ours = self._last_request.get(model_id)
        if ours is None:
            return f"used {idle_s:.0f}s ago, and not by this session"
        # The longer of the two: overstating our age errs towards "not ours".
        ours_s = max(now - then for now, then in zip(self._clocks(), ours))
        if idle_s < ours_s - _OWN_REQUEST_SLACK_S:
            return f"used {idle_s:.0f}s ago, after this session's last request"
        return ""

    def _learn_residency(self, state: serverstate.ServerState,
                         target: str) -> None:
        """Correct what this session believes by what the server says. The ONE
        place that decides whether OUR next request is what loads `target`;
        a browser session claims nothing, as it never unloads."""
        gone = {m.id for m in state.models or () if m.loaded is False}
        if self._resident in gone:
            self._resident = ""
        self._loaded_by_us -= gone
        ours = state.model(target)
        if (self.unload_policy == "owner" and target in gone
                and ours is not None and not ours.is_loading):
            self._loaded_by_us.add(target)

    def _make_room_for(self, target: str, reason: str,
                       state: serverstate.ServerState, *, rule: str = "idle",
                       ) -> serverstate.ServerState:
        """Keep one model resident, without disturbing anyone: evict the other
        models that are quiet, leave the rest to the server's memory guard and
        say so once. Returns `state` without the evicted models. Only a model
        that looks quiet in `state` costs another read (`release_model`)."""
        if self.unload_policy == "server" or not state.queried:
            return state
        if state.models is None:
            self._say_left_loaded(
                "", "other models left as they are: could not read "
                f"{serverstate.MODELS} ({state.failure(serverstate.MODELS)})")
            return state
        for other in state.models:
            if other.id == target or other.loaded is False:
                continue
            # B5: on a shared endpoint another resident model is another
            # host's, however quiet.
            if self._endpoint_is_shared() and other.id not in self._loaded_by_us:
                continue
            why = self._busy(state) or self._in_use(state, other.id, rule)
            if not why:
                done, why = self.release_model(other.id, reason, rule=rule)
                if done:
                    state = self._without(state, other)
                    continue
            self._say_left_loaded(other.id, f"{other.id} left loaded: {why}")
        return state

    @staticmethod
    def _without(state: serverstate.ServerState, gone: serverstate.ModelState,
                 ) -> serverstate.ServerState:
        """`state` after `gone` was unloaded, by the server's own estimate."""
        committed = state.current_model_memory
        if committed is not None:
            committed = max(0, committed - (gone.resident_estimated_size or 0))
        return replace(
            state, current_model_memory=committed,
            models=tuple(replace(m, loaded=False) if m.id == gone.id else m
                         for m in state.models or ()))

    def _say_left_loaded(self, key: str, line: str) -> None:
        if self._on_status and key not in self._left_loaded_said:
            self._left_loaded_said.add(key)
            self._on_status(line)

    def unload_all(self) -> list[tuple[str, bool, str]]:
        """Release at session end what this session loaded and nobody else has
        used since: `(model, done, why)` for each. Everything else stays, on a
        loopback endpoint too: a benchmark or another session may be using it.
        """
        return [(mid, *self.release_model(mid, "exit"))
                for mid in sorted(self._loaded_by_us)]

    def forget_resident(self) -> None:
        """Drop our belief about what's in RAM, so the next turn re-confirms
        and reloads. Call after unloading behind the manager's back (`/unload`)
        — otherwise `backend_for` thinks the target is still resident and skips
        the load."""
        self._resident = ""
