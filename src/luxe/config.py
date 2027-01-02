"""Pipeline configuration loading and validation."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, Field, PrivateAttr, field_validator


ENGINE_OMLX = "omlx"
ENGINE_LLAMA_SERVER = "llama-server"
#: Cloud, metered, OpenAI-compatible (2026-08-17). The sanctioned chat-only
#: carve-out from luxe.sdd's "no cloud provider backends": opt-in per session,
#: hard-capped by `budget_usd`, never a bench target. See chat.sdd.
ENGINE_OPENROUTER = "openrouter"
#: Serving stacks luxe knows how to talk to. Every one of them speaks the
#: OpenAI-compatible `/v1` surface — which is all the CHAT PATH needs — so this
#: only ever changes DIAGNOSTICS, provisioning, and (openrouter only) the
#: DECLARED `body_extras` merge; never how a turn is otherwise sent.
KNOWN_ENGINES = (ENGINE_OMLX, ENGINE_LLAMA_SERVER, ENGINE_OPENROUTER)


#: HuggingFace orgs `luxe pull` / `/pull` fetch from without asking
#: (2026-10, model provenance). A chat template is Jinja that runs on every
#: prompt, and models from unknown publishers (abliterated merges, re-uploads)
#: are the highest-risk class for a tool-using agent. An HF pull from an org
#: NOT on this list is refused unless `--allow-untrusted`. Overridable per
#: config file via the top-level `trusted_publishers:` key (an out-of-tree
#: host config sets its own). Matched case-insensitively — HF
#: org names are. Chat/pull/doctor only; the benchmark path never reads it.
DEFAULT_TRUSTED_PUBLISHERS: tuple[str, ...] = (
    "mlx-community", "lmstudio-community", "Qwen", "bartowski", "unsloth",
    "ggml-org", "google", "meta-llama", "mistralai", "deepseek-ai", "zai-org",
    "THUDM", "microsoft", "nvidia", "ibm-granite", "LiquidAI",
)


#: `/reasoning` settings. "" is "say nothing and let the provider decide",
#: which is distinct from "off" (ask it not to return reasoning at all).
REASONING_EFFORTS = ("low", "medium", "high")
REASONING_SETTINGS = REASONING_EFFORTS + ("off", "default")


def reasoning_extras(setting: str) -> dict[str, Any] | None:
    """The top-level `reasoning` body field for a `/reasoning` setting.

    None means "send nothing" — both for `default` and for anything
    unrecognised, because a body field a provider rejects is worse than the
    provider's own default. `off` sends `{"exclude": true}`: the model may
    still think, but the channel is not returned (and not billed back to the
    user as visible output).
    """
    norm = (setting or "").strip().lower()
    if norm in REASONING_EFFORTS:
        return {"effort": norm}
    if norm == "off":
        return {"exclude": True}
    return None


class BackendEntry(BaseModel):
    """One named model endpoint for the interactive `luxe chat` front-end.

    Chat-only (like `slots:`): the benchmark/maintain path keeps reading
    `omlx_base_url` and never consults `backends:`. API keys are NEVER stored
    in YAML — `api_key_env` names the environment variable holding the key,
    resolved at Backend construction time (Backend falls back to OMLX_API_KEY
    when the variable is empty/unset). `timeout_s` exists because remote
    endpoints (e.g. another Mac over Tailscale running dense 16384-tok turns, ~25 min)
    need a far larger read timeout than the local default.

    `stall_timeout_s` / `decode_stall_timeout_s` are the PROGRESS deadlines
    (B6). `timeout_s` above is a per-read deadline and cannot bound a request
    that oMLX is keeping alive with keepalive bytes while producing nothing;
    these bound it by time-since-actual-progress instead. Both are `None` by
    default, meaning "whatever `Backend` defaults to" — the numbers live in
    `backend.py` alone so a per-endpoint override here can never silently
    drift from the shipped default.

    `engine` names the SERVING STACK behind the URL (2026-08-13). It
    exists because several of luxe's *diagnostics* are oMLX-specific and lie
    against anything else: the 8 GB host serves a GGUF through
    llama.cpp's `llama-server`, which needs no API key, exposes no model-path
    catalog, and has no `brew services` unit or admin download API. Declaring
    the engine lets `/doctor` / `luxe ready` skip or reword those checks and
    lets `luxe pull` refuse cleanly, instead of emitting warnings whose fixes
    do not apply. It does NOT change the request luxe sends: every supported
    engine is OpenAI-compatible, and the chat/benchmark request bodies are
    byte-identical across them. Default `omlx` — an entry that does not
    mention `engine` behaves exactly as it did before this field existed.
    """

    base_url: str
    engine: str = ENGINE_OMLX
    api_key_env: str = "OMLX_API_KEY"
    timeout_s: float = 600.0
    stall_timeout_s: float | None = None
    decode_stall_timeout_s: float | None = None
    default: bool = False
    # Whether this endpoint is shared with other clients (B5). luxe's
    # single-residency policy evicts every other model on the server — correct
    # when luxe owns the box, actively harmful on a fleet endpoint,
    # where it pulls weights out from under another host mid-turn. `None` =
    # auto-detect: loopback is owned, anything reachable over the network is
    # assumed shared. Set explicitly to override either way.
    shared: bool | None = None
    # PER-BACKEND model roster (chat-only). Wins over PipelineConfig's global
    # `visible_models:` for this endpoint. It exists for the cloud engine: the
    # global roster is a list of local MLX ids, and applying it to OpenRouter's
    # ~300-model catalog hides all of it. Empty = fall back to the global
    # roster, i.e. exactly the pre-2026-08-17 behaviour for every local entry.
    visible_models: list[str] = Field(default_factory=list)
    # The model every UNPINNED slot resolves to while this endpoint is active
    # (chat-only). Exists because slot defaults come from the HOST manifest —
    # this machine's local weight ids — which an endpoint serving somebody
    # else's catalog does not have: a session that opened on it would sit
    # pointed at a model the server has never heard of until the user typed
    # `/model all <id>`. This is CONFIG-driven selection (the entry names the
    # model), not engine-driven: two entries on the same engine may declare
    # different ones, and an entry that omits it selects exactly as before.
    # It never outranks a user's own choice — see chat/slots.py.
    default_model: str = ""
    # Default reasoning effort for this endpoint (chat-only): "low" | "medium"
    # | "high" | "off" | "" (send nothing, i.e. the provider's own default).
    # A THINKING model bills every reasoning token: a one-sentence question
    # measured 255 characters of answer against 3,568 of reasoning and 792
    # billed completion tokens (2026-08-17). For interactive chat that is a
    # tax on latency and on the bill, so the shipped cloud entry asks for
    # "low" and `/reasoning high` buys the depth back per session.
    reasoning_effort: str = ""
    # HARD spend cap for a session on this endpoint, in USD (chat-only). Only
    # meaningful on a billable engine. None = no cap AND no cost segment — a
    # local endpoint should not grow a "$0.00" chip. A turn is refused BEFORE
    # dispatch once the session's accumulated cost reaches it; `/usage budget
    # <usd>` raises it for the session. See chat.sdd.
    budget_usd: float | None = None
    # Vendor body fields this endpoint DECLARES it wants, merged at the TOP
    # LEVEL of the chat body (never `extra_body` — see backend.py 2026-08-11).
    # OpenRouter needs `{"usage": {"include": true}}` to report per-request
    # cost. Empty for every other entry, and omitted from `backend_kwargs()`
    # when empty, so their requests stay byte-identical.
    body_extras: dict[str, Any] = Field(default_factory=dict)
    # llama-server only (diagnostic, like `engine`): the `--models-preset` ini
    # this server was started with. It maps each model id to its GGUF file,
    # which is where the chat template lives — the one thing luxe needs it
    # for is pinning and linting that template (`luxe pull --pin`, `/doctor`'s
    # `template:<id>` lines). Empty = templates on this endpoint are not
    # checked, and doctor says how to turn it on. Never changes a request.
    models_preset: str = ""

    @field_validator("engine")
    @classmethod
    def _known_engine(cls, v: str) -> str:
        """Reject an unknown engine at LOAD time, not at first diagnostic.

        A typo here would silently restore the oMLX assumptions this field
        exists to switch off — and it would do it on the fallback host, in an
        outage, where nobody is reading warnings. Fail loudly instead.
        """
        norm = (v or "").strip().lower()
        if norm not in KNOWN_ENGINES:
            raise ValueError(
                f"unknown engine {v!r}; expected one of {', '.join(KNOWN_ENGINES)}")
        return norm

    def is_omlx(self) -> bool:
        """True when this endpoint is oMLX — i.e. when the oMLX-only
        diagnostics (`/v1/models/status` weight paths, the stale-Cellar probe,
        `brew services`, the `/admin/api/*` downloader) mean anything."""
        return self.engine == ENGINE_OMLX

    def is_openrouter(self) -> bool:
        """True for the cloud carve-out: metered, provider-hosted weights, no
        local process to start and nothing to `luxe pull`."""
        return self.engine == ENGINE_OPENROUTER

    def is_billable(self) -> bool:
        """True when tokens on this endpoint cost money. Drives whether the
        cost segment/footer/cap exist at all — a local endpoint must not grow
        a permanent "$0.00" chip."""
        return self.is_openrouter()

    def engine_label(self) -> str:
        """How to name this endpoint in a check line."""
        if self.is_omlx():
            return "oMLX"
        if self.is_openrouter():
            return "OpenRouter"
        return self.engine

    def needs_api_key(self) -> bool:
        """Whether a missing key is worth reporting. llama-server is keyless
        unless started with `--api-key`, so warning about it there is a
        permanent false alarm with a fix that does nothing. On OpenRouter the
        key is not cosmetic at all: without it EVERY request 401s, which is
        why `/doctor` treats a missing one as a FAIL there (chat.sdd)."""
        return self.is_omlx() or self.is_openrouter()

    def is_shared(self) -> bool:
        """True when other clients may be using this endpoint.

        Auto-detection is deliberately conservative: the cost of wrongly
        assuming *shared* is some extra RAM held on a machine luxe owns; the
        cost of wrongly assuming *owned* is evicting a colleague's model
        mid-generation. Default to the cheap mistake.
        """
        if self.shared is not None:
            return self.shared
        host = urlparse(self.base_url).hostname or ""
        return host not in ("127.0.0.1", "localhost", "::1", "0.0.0.0", "")

    def backend_kwargs(self) -> dict[str, Any]:
        """Constructor kwargs for `Backend(...)`, omitting anything unset.

        Omission matters: passing `None` through would override Backend's
        defaults with nothing. An entry that doesn't mention the progress
        deadlines — or `body_extras` — must behave exactly as it did before
        they existed, which is what keeps every local endpoint's request
        byte-identical (tests/test_golden_request.py).
        """
        kw: dict[str, Any] = {"timeout_s": self.timeout_s}
        if self.stall_timeout_s is not None:
            kw["stall_timeout_s"] = self.stall_timeout_s
        if self.decode_stall_timeout_s is not None:
            kw["decode_stall_timeout_s"] = self.decode_stall_timeout_s
        extras = dict(self.body_extras)
        # `reasoning_effort:` is sugar over the same declared-body mechanism —
        # spelled as its own key because it is the one vendor field a user is
        # expected to set, and `/reasoning` rewrites it live on the Backend
        # this builds. Only meaningful where the provider reads it, so it is
        # confined to the cloud engine rather than posted at oMLX.
        if self.is_openrouter():
            reasoning = reasoning_extras(self.reasoning_effort)
            if reasoning is not None:
                extras["reasoning"] = reasoning
        if extras:
            kw["body_extras"] = extras
        if self.is_openrouter():
            # `num_ctx` is an Ollama/oMLX-ism. A hosted provider fixes the
            # window per model and ignores the field, so sending it is noise
            # on the wire; luxe's own num_ctx stays meaningful client-side
            # (compaction thresholds, ctx%). Omitted for every other entry, so
            # nothing that has ever sent it stops.
            kw["send_num_ctx"] = False
        if self.is_billable():
            # A third-party endpoint must never inherit the fleet's oMLX key
            # because its own `api_key_env` happened to be unset — that would
            # put a local credential in an Authorization header pointed at
            # someone else's server. Omitted (not passed as True) for every
            # local entry so their Backend construction is untouched.
            kw["key_fallback"] = False
        return kw

    def build_backend(self, model: str = "", *, base_url: str | None = None,
                      backend_cls=None):
        """The ONE chat-side `Backend` constructor for this entry.

        Before 2026-09-26 this was spelled out ~7 times (slots, smoke, the
        kit CLI commands) and the copies drifted: the repair / teardown /
        self-repair sites dropped `backend_kwargs()` and the engine label, so
        a stale-oMLX restart on a billable entry could send the fleet key and
        name the wrong stack. Everything a Backend needs from an entry —
        env-resolved key (luxe.secrets, never YAML), `backend_kwargs()`, and
        the display-only `engine_label` — is applied here.

        `base_url` overrides the entry's URL (`--base-url`). `backend_cls`
        lets a caller keep its own module-level `Backend` name (tests patch
        `chat.slots.Backend`); default is `luxe.backend.Backend`, resolved at
        call time. The label is set as an ATTRIBUTE, not a kwarg — see
        `chat/slots.py`: it is display-only and must stay out of the pinned
        `backend_kwargs()` wire/timeout surface.
        """
        from luxe.secrets import resolve_api_key

        if backend_cls is None:
            from luxe.backend import Backend as backend_cls
        backend = backend_cls(base_url=base_url or self.base_url, model=model,
                              api_key=resolve_api_key(self.api_key_env),
                              **self.backend_kwargs())
        try:
            backend.engine_label = self.engine_label()
        except Exception:
            pass
        return backend


class RoleConfig(BaseModel):
    model_key: str
    num_ctx: int = 8192
    # Hard ceiling for the interactive `luxe chat` /ctx size flag. 0 (default)
    # means "no expansion" — /ctx can never raise num_ctx above `num_ctx`, so a
    # box that hasn't opted in stays exactly where it is. Set per-machine to the
    # largest window the model + RAM can hold (e.g. 131072 on a 64 GB M-series).
    # Chat-only: the benchmark/maintain path never reads it.
    num_ctx_max: int = 0
    max_steps: int = 12
    max_tokens_per_turn: int = 2048
    # Whether the consecutive-repeat guard (guardrails.ConsecutiveRepeatGuard)
    # may ABORT the run. True everywhere a config is read from YAML; only
    # `luxe chat`'s `/loopguard off` flips it, per turn, via model_copy —
    # the guard rescues local models that re-issue the same call, and is a
    # false stop for stronger hosted ones. The dedup substitution and the
    # step counter still run either way; max_steps remains the bound.
    stuck_loop_abort: bool = True
    temperature: float = 0.2
    # Allowlist of native tools. Omitted (None) = no allowlist, every tool;
    # an EMPTY list = no native tool at all.
    tools: list[str] | None = None
    # Prompt-shaping bake-off levers (default to baseline-equivalent).
    # See src/luxe/agents/prompts.py for the registry.
    system_prompt_id: str = "baseline"
    task_prompt_id: str = "baseline"
    # Per-task-type overlay (Branch B). Empty string = no overlay; use
    # the role-level prompt ids above for every task type. When set,
    # the overlay's by_task mapping wins for matching task types.
    # See ~/.claude/plans/task-type-overlays.md.
    task_overlay_id: str = ""
    # Sampling penalty forwarded as oMLX extra_body. None = omit (current
    # behaviour). Small values (1.02-1.10) discourage repeated tokens; too
    # aggressive corrupts code-gen by forcing identifier divergence.
    repeat_penalty: float | None = None
    # Loop switches a MODEL needs, set per model by the host manifest (chat
    # only). True turns on the matching opt-in, LUXE_REASONING_ROUNDTRIP /
    # LUXE_FAILED_OUTPUT; the env var set to exactly "0" still turns it off.
    reasoning_roundtrip: bool = False
    failed_output: bool = False


class SlotConfig(BaseModel):
    """A single model slot for the interactive `luxe chat` front-end.

    `model_key` indexes `PipelineConfig.models`; an empty string falls back to
    the `monolith` role's model_key (the champion). `role` selects which
    `RoleConfig` drives `run_single` for turns routed to this slot.
    """

    model_key: str = ""
    role: str = "monolith"


class ChatSlots(BaseModel):
    """Per-work-type model slots for `luxe chat` (opt-in fan-out).

    Default-constructed slots have empty `model_key`, so `model_for_slot`
    resolves every slot to the champion — byte-identical model selection to a
    config with no `slots:` block at all. See luxe.sdd for the sanctioned-exception
    contract.
    """

    chat: SlotConfig = Field(default_factory=SlotConfig)
    plan: SlotConfig = Field(default_factory=SlotConfig)
    code: SlotConfig = Field(default_factory=SlotConfig)


class HostManifest(BaseModel):
    """What one class of machine runs in the interactive front-end (chat-only).

    An entry of `profiles:` in configs/chat.yaml, keyed by role; the private
    site file (`luxe/sitefile.py`) maps a short hostname to a role. (Legacy: an
    entry of `hosts:`, keyed by short hostname.) `main` is the
    model every slot resolves to on this host (unless `slots:` or a CLI/`/model`
    override says otherwise); `fallback` is the model the session auto-degrades
    to — loudly — when `main` cannot be served or fails to load (the 2026-07-29
    deleted-weights incident is the motivating failure). `keep` lists extra
    model ids that must stay on disk (e.g. the benchmark champion) so
    `/doctor` watches them and `luxe pull --remove` refuses them.

    The manifest is a declaration about DISK as well as selection: main,
    fallback, and keep are expected to be locally cached on the host
    (`luxe pull` provisions, `/doctor` verifies). Benchmark/maintain never
    read `profiles:` or `hosts:`.
    """

    main: str
    fallback: str = ""
    keep: list[str] = Field(default_factory=list)
    # Per-MODEL `/ctx` ceilings (tokens), keyed by model id. The role-level
    # `num_ctx_max` says what the BOX allows; this says what a specific model
    # on this box allows — KV-cache cost differs wildly per architecture
    # (Qwen3.6 dense = 64 KB/token vs MoE = 20 KB/token, 2026-07-30 audit), so
    # one role ceiling can't be right for both. An entry for the CURRENT model
    # replaces the role ceiling, lower or higher; absent entry = the role's.
    # Applies live: a session degraded to the fallback gets the fallback's
    # ceiling on its next turn.
    ctx_max: dict[str, int] = Field(default_factory=dict)
    # Per-MODEL step limit (model calls per turn), keyed by model id; replaces
    # the role's `max_steps` while a slot resolves to that model. Models differ
    # in how many steps the same work takes (Glimmer 1.5 6-bit: 0/2 at 30 steps,
    # 2/2 at 40 on one fixture, 2026-12-19), and raising the shared role would
    # move every host. Absent entry = the role's limit; `/steps` still wins.
    max_steps: dict[str, int] = Field(default_factory=dict)
    # Per-MODEL default window (tokens), same keying. `/ctx` still wins and
    # both are clamped by the ceiling. For a model benched at a larger window
    # than the shared role's (Glimmer 1.5 at 128K, m5_quality_2026_12).
    num_ctx: dict[str, int] = Field(default_factory=dict)
    # KV-cache cost in BYTES per token, keyed by model id: what a full window
    # adds on top of the weights in the server memory check
    # (chat/serverfit.py). Nothing of it is sent to the model. An absent model
    # is "window not estimated", never a guess.
    kv_bytes_per_token: dict[str, int] = Field(default_factory=dict)
    # Models whose own reasoning is sent back to them between steps, and
    # models that see a failed command's output (see RoleConfig). Both are
    # part of how a model was benched, so they follow the model.
    reasoning_roundtrip: list[str] = Field(default_factory=list)
    failed_output: list[str] = Field(default_factory=list)
    # Optional main for `luxe code` sessions only (2026-10-17, m5max_moe_r2:
    # on the 64 GB host the 4-bit MoE main is 23/30 hand-verified on code fixtures, the
    # 4-bit dense fallback 30/30). Empty = code sessions use `main` like chat.
    # See `for_code`.
    code_main: str = ""

    def kv_bytes_for(self, model_id: str) -> int | None:
        """The configured KV bytes per token of `model_id`, or None."""
        return self.kv_bytes_per_token.get(model_id)

    def all_models(self) -> list[str]:
        """main + fallback + code_main + keep, deduped, order-preserving."""
        out: list[str] = []
        for mid in [self.main, self.fallback, self.code_main, *self.keep]:
            if mid and mid not in out:
                out.append(mid)
        return out

    def for_code(self) -> "HostManifest":
        """The manifest a `luxe code` session runs under.

        With a `code_main` that differs from `main`, the pair is reordered:
        code_main becomes the main and the chat main becomes its fallback, so
        auto-degrade still lands on a model this host keeps. Otherwise self.
        """
        if not self.code_main or self.code_main == self.main:
            return self
        return self.model_copy(update={"main": self.code_main,
                                       "fallback": self.main,
                                       "code_main": ""})


def short_hostname() -> str:
    """Lowercased first label of this machine's hostname.

    Mirrors the normalization chat/origin.py uses for endpoint locality.
    Guarded: returns "" when gethostname fails (it can raise OSError).
    """
    import socket

    try:
        return short_host(socket.gethostname())
    except OSError:
        return ""


def short_host(name: str) -> str:
    """"BigHost.local" -> "bighost": the form every host lookup compares."""
    return name.split(".")[0].lower()


class CaptureConfig(BaseModel):
    """`capture:` of the private site file: the operator's page-capture
    program, offered to the model as `web_capture` (web.sdd). Validated in
    `sitefile.parse_capture`."""

    command: list[str]              # argv; the element "{url}" is the URL
    text_file: str = "page.md"      # read from the directory it prints
    timeout_s: float = 180


# A name put into an argv (a voice, a session id): no spaces, no leading dash.
VOICE_NAME = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.-]*\Z")


@dataclass(frozen=True)
class VoiceEngine:
    """One engine of the site file's `voice:` (`free:` or `paid:`). Validated
    in `sitefile.parse_voice`; the last four fields are paid's. A cap of None
    means `voice:` sets none of its own."""

    command: tuple[str, ...]        # argv; whole elements "{voice}", "{session}"
    voices: Mapping[str, str]       # "female"/"male" -> the program's name
    file_command: tuple[str, ...] = ()      # as `command`, plus "{out}"
    service: str = ""                       # shown to the user
    check_command: tuple[str, ...] = ()
    usd_per_1k_chars: float = 0.0
    max_usd_per_session: float | None = None

    def argv(self, gender: str, session: str = "",
             out: str | os.PathLike | None = None) -> list[str]:
        """The argv to run, `file_command` when `out` is given. Whole elements
        are replaced, once; there is no shell. ValueError when it cannot be
        built."""
        template = self.command if out is None else self.file_command
        if not template:
            raise ValueError("this voice engine cannot write to a file")
        if gender not in self.voices:
            raise ValueError(f"no {gender!r} voice is configured")
        values = {"{voice}": self.voices[gender]}
        if "{session}" in template:
            if not VOICE_NAME.match(session):
                raise ValueError("the session id is not usable as an argument")
            values["{session}"] = session
        if out is not None:
            target = os.fspath(out)
            if not target or target.startswith("-"):
                raise ValueError("the output path is not usable as an argument")
            values["{out}"] = target
        return [values.get(element, element) for element in template]


@dataclass(frozen=True)
class VoiceSite:
    """`voice:` of the private site file: the operator's own speak program."""

    free: VoiceEngine
    paid: VoiceEngine | None = None
    cwd: str = ""                   # absolute or `~`; checked when used
    keeps: str = "content"          # none | metadata | content
    timeout_s: float = 180
class WebuiConfig(BaseModel):
    """`webui:` of the private site file. Validated in `sitefile.parse_webui`."""

    # Minutes or "off"; None = no configured value (`cmd_idle.apply_idle_default`).
    idle_unload_minutes: int | Literal["off"] | None = None
    # A font the web pages use, absolute or `~`; checked when `luxe webui` starts.
    font_file: str | None = None


class PipelineConfig(BaseModel):
    omlx_base_url: str = "http://127.0.0.1:8000"
    # Named oMLX endpoints for `luxe chat` (`/backend`, `--backend`). Chat-only;
    # when absent, `backend_entries()` synthesizes {"local": omlx_base_url} so
    # every existing config parses (and behaves) identically. The benchmark/
    # maintain path reads omlx_base_url only.
    backends: dict[str, BackendEntry] = Field(default_factory=dict)
    # `profile:` and `task_types:` (swarm/phased-era sections) were removed
    # 2026-10: nothing read them. The model ignores unknown keys, so YAMLs
    # that still carry them parse exactly as before.
    models: dict[str, str] = Field(default_factory=dict)
    roles: dict[str, RoleConfig] = Field(default_factory=dict)
    # Interactive-only model slots (`luxe chat`). None or empty model_keys =>
    # champion-everywhere (no fan-out). Read only by the chat front-end.
    slots: ChatSlots | None = None
    # Chat-only roster filter: when non-empty, `/model` lists ONLY these ids and
    # slots may only resolve to them. The oMLX server can serve a dozen stale
    # models (old bake-off entries, HF-cache aliases); this is the working set.
    # Empty = show everything the server reports (previous behaviour).
    # Benchmark/maintain never read it.
    visible_models: list[str] = Field(default_factory=list)
    # Model manifests keyed by ROLE (chat-only; see HostManifest). Which
    # machine has which role is private and lives in the site file, never
    # here. Neither block => champion-everywhere via the monolith role. NOTE:
    # pydantic drops unknown top-level keys silently, so a typo'd `profiles:`
    # block vanishes without error — `/doctor` and `luxe smoke` assert the
    # resolved manifest to close that hole.
    profiles: dict[str, HostManifest] = Field(default_factory=dict)
    # LEGACY: full manifests keyed by short hostname. Still resolves (an
    # out-of-repo per-host config uses it); `/doctor` prints a deprecation line.
    hosts: dict[str, HostManifest] = Field(default_factory=dict)
    # Short hostname -> profile name, set by `apply_site` only. Private, so no
    # YAML handed to `load_config` can fill it.
    _site_hosts: dict[str, str] = PrivateAttr(default_factory=dict)
    # What `apply_site` decided that a session's debug.log should repeat (the
    # merge happens before that log exists).
    _site_notes: list[str] = PrivateAttr(default_factory=list)
    # The site file's `guidance:` lines (`sitefile.merge`; chat-only).
    _site_guidance: list[str] = PrivateAttr(default_factory=list)

    @property
    def site_guidance(self) -> list[str]:
        return list(self._site_guidance)
    # Chat-only: distil a few bullets of session working notes into
    # `<repo>/.luxe/memory.md` when a session with a project ends
    # (chat/notes.py). `/note` works regardless — an explicit invocation is
    # consent. Benchmark/maintain never read it.
    notes: bool = True
    # Chat-only turn carry (chat/turn.py): a freeform turn continues the
    # previous turn's conversation instead of re-sending a folded summary, so
    # its prompt extends the last one and the server's prefix cache serves it
    # (every turn otherwise started cold). Falls back to the fold whenever the
    # frame changed or the carried conversation reaches
    # `turn_carry_max_fraction` of the window. Benchmark/maintain never read it.
    turn_carry: bool = True
    turn_carry_max_fraction: float = 0.5
    # Chat-only: inject `<project root>/AGENTS.md` into chat/code turns
    # (chat/agents_md.py). Benchmark/maintain never read it.
    agents_md: bool = True

    # `/research` (chat-only): the hard per-question budget on search calls
    # (web_search + web_answer) and page reads (web_fetch + web_page opens).
    research_max_searches: int = Field(6, ge=0)
    research_max_pages: int = Field(8, ge=0)
    # Publisher allowlist for `luxe pull` / `/pull` (see
    # DEFAULT_TRUSTED_PUBLISHERS) and `/doctor`'s template lines. Chat/pull
    # only — benchmark/maintain never read it.
    trusted_publishers: list[str] = Field(
        default_factory=lambda: list(DEFAULT_TRUSTED_PUBLISHERS))
    # Chat-only `web_download` (web.sdd): the one folder it saves into (`~` is
    # this host's home; the site file may override it), the time limit of one
    # download, and the size limit of a `file` download.
    download_dir: str = "~/Downloads/luxe-downloads"
    download_timeout_s: float = Field(default=7200, gt=0)
    download_max_mb: float = Field(default=2048, gt=0)
    # Set by `apply_site` only, like `_site_hosts`: a program to run must come
    # from the operator's private file, never from a config someone shared.
    _capture: CaptureConfig | None = PrivateAttr(default=None)

    @property
    def capture(self) -> CaptureConfig | None:
        return self._capture

    # Set by `apply_site` only, for the same reason.
    _voice: VoiceSite | None = PrivateAttr(default=None)

    @property
    def voice(self) -> VoiceSite | None:
        return self._voice
    # Set by `apply_site` only: the private file's settings for the web UI.
    _webui: WebuiConfig | None = PrivateAttr(default=None)

    @property
    def webui(self) -> WebuiConfig | None:
        return self._webui

    def role(self, name: str) -> RoleConfig:
        if name not in self.roles:
            raise KeyError(f"Unknown pipeline role: {name}")
        return self.roles[name]

    def model_for_role(self, role_name: str) -> str:
        role_cfg = self.role(role_name)
        return self.models[role_cfg.model_key]

    def visible(self, model_ids: list[str], *,
                entry: "BackendEntry | None" = None) -> list[str]:
        """Filter server-reported model ids to the configured roster.

        `entry` is the ACTIVE backend entry. When it declares its own
        `visible_models`, that roster wins outright: the global list names
        local MLX weights, and intersecting it with a cloud catalog of ~300
        third-party ids leaves nothing selectable. Omitting `entry` (every
        pre-2026-08-17 caller) keeps the global-roster behaviour exactly.

        Server order is preserved so `/model <slot> <n>` indexes stay stable.
        An id in `visible_models` that the server does NOT serve is dropped
        silently — the roster is a filter, not a claim about what exists.
        This host's manifest models (main/fallback/keep) are always allowed:
        a fallback that isn't rostered would be invisible to `/model` and
        `/doctor` exactly when it matters most.
        """
        if entry is not None and entry.visible_models:
            allowed_entry = set(entry.visible_models)
            return [m for m in model_ids if m in allowed_entry]
        if not self.visible_models:
            return list(model_ids)
        allowed = set(self.visible_models)
        manifest = self.host_manifest()
        if manifest is not None:
            allowed.update(manifest.all_models())
        return [m for m in model_ids if m in allowed]

    # -- per-host manifest (chat-only) ---------------------------------------

    def host_manifest(self, hostname: str | None = None) -> HostManifest | None:
        """This host's (or `hostname`'s) manifest, or None (no entry).
        Chat-only; benchmark/maintain never call this."""
        return self.resolve_manifest(hostname)[0]

    def resolve_manifest(self, hostname: str | None = None
                         ) -> tuple[HostManifest | None, str]:
        """`(manifest, origin)`; origin is the profile name, "hosts:" for a
        legacy entry, or "" when nothing matched.

        Order: the site mapping onto `profiles:`, then a legacy `hosts:` entry.
        Matching is by lowercased short hostname, so `bighost.local` matches
        `bighost`. A config with no `profiles:` has nothing the mapping could
        name, so the mapping is ignored there; otherwise a mapping to a profile
        that does not exist raises ValueError (`apply_site` checks it at load).
        """
        name = short_host(hostname if hostname is not None else short_hostname())
        if not name:
            return None, ""
        if self.profiles and name in self._site_hosts:
            profile = self._site_hosts[name]
            if profile not in self.profiles:
                raise ValueError(
                    f"host {name!r} has profile {profile!r}, which this config "
                    f"does not define (known: {', '.join(self.profiles)})")
            return self.profiles[profile], profile
        for key, manifest in self.hosts.items():
            if short_host(key) == name:
                return manifest, "hosts:"
        return None, ""

    def apply_site(self, hosts: dict[str, str],
                   backends: dict[str, BackendEntry], *,
                   download_dir: str = "",
                   capture: CaptureConfig | None = None,
                   voice: VoiceSite | None = None,
                   webui: WebuiConfig | None = None) -> None:
        """Lay the private site file's content over this config (chat-only;
        called by `sitefile.load_chat_config` and nothing else).

        Raises ValueError for a host mapped to a profile this config does not
        define. A site backend replaces a public one of the same name, and one
        flagged `default: true` takes the default over.
        """
        self._site_hosts = {short_host(h): p for h, p in hosts.items()}
        if self.profiles:
            for host in self._site_hosts:
                self.resolve_manifest(host)
        elif self._site_hosts:
            self._site_notes.append(
                "site file: this config has no profiles:, host mapping not used")
        if download_dir:
            self.download_dir = download_dir
        self._capture = capture
        self._voice = voice
        self._webui = webui
        if not backends:
            return
        merged = dict(self.backend_entries())   # keeps a synthesized "local"
        self._site_notes += [
            f"site file: backend {n!r} replaces the public entry of that name"
            for n in backends if n in merged]
        if any(e.default for e in backends.values()):
            merged = {n: e.model_copy(update={"default": False})
                      for n, e in merged.items()}
        self.backends = {**merged, **backends}

    def apply_code_posture(self) -> None:
        """Re-point every profile and legacy host manifest at its `luxe code`
        pair (`for_code`).

        Called once at `luxe code` startup, before the session resolves a
        model, so slots, auto-degrade, `/doctor` and the status bar all see
        the same pair. `luxe chat` never calls it."""
        self.profiles = {k: m.for_code() for k, m in self.profiles.items()}
        self.hosts = {k: m.for_code() for k, m in self.hosts.items()}

    def slot_config(self, slot: str) -> SlotConfig:
        """Return the SlotConfig for `slot`, defaulting to an empty SlotConfig
        (which resolves to the champion) when `slots:` is absent."""
        if slot not in ("chat", "plan", "code"):
            raise KeyError(f"Unknown chat slot: {slot}. Expected chat|plan|code.")
        if self.slots is None:
            return SlotConfig()
        return getattr(self.slots, slot)

    def model_for_slot(self, slot: str, *, manifest_host: str | None = None) -> str:
        """Resolve a chat slot to a concrete model id.

        Resolution order for an unconfigured slot (empty `model_key`):
        the manifest `main` (when this host has one), else the
        `monolith` role's model. An explicit `slots:` entry or CLI/`/model`
        override always wins over the manifest. Chat-only — the benchmark/
        maintain path never calls this, so a manifest cannot perturb it.

        `manifest_host` picks WHOSE manifest resolves the default: None (the
        chat-session rule, chat.sdd — this host's) or an endpoint host (the
        drill rule — `luxe ready --backend remote1` judges the remote host's
        pair, not ours).
        """
        sc = self.slot_config(slot)
        if sc.model_key:
            return self.models[sc.model_key]
        manifest = self.host_manifest(manifest_host)
        if manifest is not None and manifest.main:
            return manifest.main
        return self.models[self.role("monolith").model_key]

    # -- multi-backend (chat-only) -------------------------------------------

    def backend_entries(self) -> dict[str, BackendEntry]:
        """The configured `backends:` map, or a synthesized single "local"
        entry built from `omlx_base_url` when the block is absent — so configs
        that predate multi-backend behave identically."""
        if self.backends:
            return self.backends
        return {"local": BackendEntry(base_url=self.omlx_base_url)}

    def backend_entry(self, name: str) -> BackendEntry:
        entries = self.backend_entries()
        if name not in entries:
            raise KeyError(
                f"Unknown backend: {name!r}. Available: {list(entries)}")
        return entries[name]

    def default_backend_name(self) -> str:
        """The entry flagged `default: true`, else the first entry (insertion
        order — synthesized configs have exactly one, "local")."""
        entries = self.backend_entries()
        for name, entry in entries.items():
            if entry.default:
                return name
        return next(iter(entries))

    def build_backend(self, name: str | None = None, model: str = "", *,
                      base_url: str | None = None, backend_cls=None):
        """`Backend` for the named `backends:` entry (default entry when None).
        Chat-side only — benchmark/maintain keep reading `omlx_base_url`.
        See `BackendEntry.build_backend`."""
        entry = self.backend_entry(name or self.default_backend_name())
        return entry.build_backend(model, base_url=base_url,
                                   backend_cls=backend_cls)


def load_config(path: str | Path | None = None) -> PipelineConfig:
    if path is None:
        path = Path(__file__).parent.parent.parent / "configs" / "single_64gb.yaml"
    path = Path(path)
    raw: dict[str, Any] = yaml.safe_load(path.read_text())
    return PipelineConfig.model_validate(raw)
