"""oMLX backend — OpenAI-compatible chat completions client.

Resilience features (rev 2):
- Startup health-check with model resolution (`assert_models_available`).
- Mid-flight retry that distinguishes transient (model loading/swapping)
  from terminal (server crashed / OOM) failures by inspecting the response
  body. Burning 21s of retry on a crashed server is wasteful; the body
  inspection lets us fail fast.
- Model-swap thermal guard — between stages where the model changes, sleep
  briefly and re-confirm /v1/models reports the target loaded before the
  first chat call.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from luxe import textfallback as _textfallback


logger = logging.getLogger(__name__)

#: Default bound for `Backend.health()` — a liveness probe, not a generation.
#: Loose enough for a remote endpoint behind a tunnel; tight enough that a
#: server that accepts the socket and never answers can't hold a failure path.
HEALTH_TIMEOUT_S = 10.0


# Names that mean "this machine" but are not parseable as an address.
_LOOPBACK_NAMES = frozenset({"localhost", "0.0.0.0"})


def is_loopback_url(url: str) -> bool:
    """True when `url`'s host is this machine (127.0.0.0/8, ::1, localhost).

    Used to build clients with `trust_env=False`. httpx trusts the environment
    by default, which on macOS means urllib's `getproxies_macosx_sysconf()` —
    the System Configuration proxy settings — on top of `HTTP(S)_PROXY`. That
    path silently DROPS the macOS ExceptionsList (httpx/urllib only honour a
    "no" key, which the macOS reader never returns), so a stale system proxy
    pointed at a dead port routes even `http://127.0.0.1:8000` into nothing.
    That is exactly how chat went silent on 2026-08-23 (session 3aabb18b0e07:
    ConnectError → retries exhausted, empty replies) — on the one day the
    network was broken and the local assistant was the tool of last resort.
    A localhost backend has no reason to use a proxy, ever.

    Only positive identification counts: an unparseable/absent host is NOT
    called loopback, so a non-local endpoint keeps httpx's default and stays
    routable through planeproxy's env vars when the operator wants that.
    """
    host = (urlparse(url).hostname or "").lower()
    if host in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.endswith(".localhost")


@dataclass
class GenerationTiming:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_s: float = 0.0
    time_to_first_token_s: float = 0.0
    # USD billed for this ONE request, when the server reports it (OpenRouter
    # puts `cost` inside `usage` once the body declares `usage:{include:true}`).
    # None on every local engine — "not reported" and "free" are different
    # facts, and the chat cost surfaces must not render a confident $0.00 for
    # an endpoint that simply never said.
    cost_usd: float | None = None
    # SERVER-reported prefill/decode accounting (2026-10-15). None = the
    # server did not say, which is different from 0: oMLX reports all three
    # in `usage` (`prompt_tokens_details.cached_tokens`, `prompt_eval_duration`,
    # `generation_duration`); llama-server reports them in a top-level
    # `timings` block (`cache_n`, `prompt_ms`, `predicted_ms`); OpenRouter
    # reports none. Display + telemetry only — no loop logic reads them.
    cached_tokens: int | None = None
    prefill_s: float | None = None
    decode_s: float | None = None

    @property
    def prefill_tok_per_s(self) -> float | None:
        """Prompt tokens actually COMPUTED per second — cached prefix tokens
        were restored, not prefilled, so they are excluded (oMLX's own rule)."""
        if not self.prefill_s or self.prefill_s <= 0:
            return None
        computed = max(self.prompt_tokens - (self.cached_tokens or 0), 0)
        return computed / self.prefill_s if computed else None

    @property
    def gen_tok_per_s(self) -> float | None:
        if not self.decode_s or self.decode_s <= 0 or self.completion_tokens <= 0:
            return None
        return self.completion_tokens / self.decode_s


@dataclass
class ToolCallResponse:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class ChatResponse:
    text: str = ""
    tool_calls: list[ToolCallResponse] = field(default_factory=list)
    finish_reason: str = ""
    timing: GenerationTiming = field(default_factory=GenerationTiming)
    retries: int = 0
    # How much REASONING the model emitted alongside (or instead of) `text`.
    # A count, never the text: reasoning is a separate channel that must not
    # reach the answer, the transcript, or the history fold (chat.sdd). It is
    # recorded because "the model produced nothing" and "the model spent 3,568
    # characters thinking and then said nothing" are different failures, and
    # the empty-completion guard has to be able to say which one happened
    # (live evidence 2026-08-17: content=255 chars vs reasoning=3568 on a
    # one-sentence question, 792 completion tokens billed).
    reasoning_chars: int = 0
    # The reasoning TEXT itself, kept only so the agent loop can hand it back
    # to the model as `reasoning_content` on the assistant message when
    # LUXE_REASONING_ROUNDTRIP=1 (model-facing history only — still never the
    # answer, the transcript, or the history fold). Empty when the server
    # split none off.
    reasoning_text: str = ""
    # Set only when `tool_calls` was salvaged from the reply's TEXT (and
    # `text` blanked): `form`, `calls`, `outside_chars`, `reply_chars` — see
    # `_describe_recovery`. Sizes, never the text; the agent loop records it
    # as `textfallback_recovered`. Nothing reads it to decide anything.
    text_recovery: dict[str, Any] | None = None
    # Set only under LUXE_TEXT_FALLBACK=strict, when the reply's text held a
    # call legacy would have salvaged but was not that call alone: its tool
    # `name` plus the facts above. `text` is then intact and `tool_calls`
    # empty. The backend cannot answer the model; the agent loop records
    # `textfallback_refused` and decides.
    text_refusal: dict[str, Any] | None = None


def _server_perf(usage: dict[str, Any], timings: Any) -> dict[str, Any]:
    """`cached_tokens`/`prefill_s`/`decode_s` from whichever shape the server
    used, as GenerationTiming kwargs. Absent fields stay None.

    oMLX: `usage.prompt_tokens_details.cached_tokens`, `usage.prompt_eval_duration`
    and `usage.generation_duration` (seconds). llama-server: a top-level
    `timings` block with `cache_n`, `prompt_ms`, `predicted_ms`. Malformed
    values are dropped, never raised — this is reporting, not control flow.
    """
    out: dict[str, Any] = {}

    def num(v: Any) -> float | None:
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None

    details = usage.get("prompt_tokens_details") if isinstance(usage, dict) else None
    if isinstance(details, dict) and num(details.get("cached_tokens")) is not None:
        out["cached_tokens"] = int(details["cached_tokens"])
    if isinstance(usage, dict):
        if num(usage.get("prompt_eval_duration")) is not None:
            out["prefill_s"] = float(usage["prompt_eval_duration"])
        if num(usage.get("generation_duration")) is not None:
            out["decode_s"] = float(usage["generation_duration"])
    if isinstance(timings, dict):
        if "cached_tokens" not in out and num(timings.get("cache_n")) is not None:
            out["cached_tokens"] = int(timings["cache_n"])
        if "prefill_s" not in out and num(timings.get("prompt_ms")) is not None:
            out["prefill_s"] = float(timings["prompt_ms"]) / 1000.0
        if "decode_s" not in out and num(timings.get("predicted_ms")) is not None:
            out["decode_s"] = float(timings["predicted_ms"]) / 1000.0
    return out


# --- Text-channel tool-call recovery -----------------------------------------
#
# Some models write a tool call into `content` instead of the template's
# native wrapper. Qwen2.5-Coder (1.5B/3B/7B, temp 0) does this consistently:
# it emits a fenced ```json {"name": ..., "arguments": {...}} ``` block, the
# server's template parser never sees a `<tool_call>` tag, and the response
# arrives with `tool_calls: null` and the call sitting in prose. The agent
# then counts 0 tool calls and the turn dies. (Root-caused 2026-08-03 during
# the 8 GB host's bake-off; micro-mind's equivalent recovery path measured
# native=0/recovered=1 on every Qwen2.5-Coder turn.)
#
# Recovery is deliberately narrow, mirroring micro-mind's belt-and-braces
# parser: only when the request OFFERED tools, only when the native channel
# is empty, and only when the extracted JSON names an offered tool with dict
# arguments. Prose that merely contains braces never matches; a model that
# names an un-offered tool is not "recovered" into calling it.


def _first_balanced_json(text: str, start: int) -> str | None:
    """The shortest balanced {...} substring starting at `start`, or None."""
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if esc:
            esc = False
            continue
        if ch == "\\":
            esc = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None


def _describe_recovery(text: str, start: int, end: int) -> dict[str, Any]:
    """How the recovered object `text[start:end]` sat in the reply.

    The salvage accepts one thing, a balanced JSON object, whatever surrounds
    it. `form` names the wrapper directly around that object: `tag`
    (`<tool_call>…</tool_call>`), `fenced_json` (a Markdown code fence) or
    `bare_json` (anything else). `outside_chars` counts what lies before and
    after object and wrapper, each side stripped: 0 is a reply that IS the
    call; more means it sat in other text and may have been a quotation."""
    before, after = text[:start].rstrip(), text[end:].lstrip()
    form = "bare_json"
    if before.endswith("<tool_call>") and after.startswith("</tool_call>"):
        form = "tag"
        before = before[:-len("<tool_call>")]
        after = after[len("</tool_call>"):]
    elif after.startswith("```"):
        fence = re.search(r"```\w{0,20}$", before[-23:])
        if fence:
            form = "fenced_json"
            before = before[:len(before) - len(fence[0])]
            after = after[3:]
    return {"form": form, "calls": 1,
            "outside_chars": len(before.strip()) + len(after.strip()),
            "reply_chars": len(text)}


def recover_tool_calls_from_text(
    text: str, tools: list[dict[str, Any]] | None,
    recovery: dict[str, Any] | None = None,
    *,
    strict: bool = False,
    refusal: dict[str, Any] | None = None,
) -> list[ToolCallResponse]:
    """Salvage a tool call the model wrote into `content`.

    Returns at most one call (single-action bias — a content-channel model
    that "chains" calls in prose is speculating, not acting). Empty list when
    nothing recoverable is present.

    Pass `recovery` (an empty dict) to have it filled with
    `_describe_recovery` when a call is returned; it stays empty otherwise.

    `strict` (LUXE_TEXT_FALLBACK=strict, `luxe.textfallback`): return the call
    only when the reply is nothing but it. `refusal` (an empty dict) is then
    filled, when a call legacy would have returned is withheld, with that
    call's tool name and the same facts. Legacy never fills it.
    """
    if strict:
        found: dict[str, Any] = {}
        legacy = recover_tool_calls_from_text(text, tools, found)
        if not legacy:
            return []
        body = _textfallback.reply_body(text)
        alone: dict[str, Any] = {}
        recover_tool_calls_from_text(
            _textfallback.sole_unit(body), tools, alone)
        if alone.get("outside_chars") != 0:
            if refusal is not None:
                refusal.update(name=legacy[0].name, **found)
            return []
        calls = recover_tool_calls_from_text(body, tools, recovery)
        if recovery is not None:
            recovery["reply_chars"] = len(text)
        return calls
    if not text or not tools:
        return []
    offered = {
        (t.get("function") or {}).get("name")
        for t in tools
        if isinstance(t, dict)
    }
    offered.discard(None)
    if not offered:
        return []
    pos = text.find("{")
    while pos != -1:
        candidate = _first_balanced_json(text, pos)
        if candidate:
            try:
                obj = json.loads(candidate)
            except json.JSONDecodeError:
                obj = None
            if isinstance(obj, dict) and obj.get("name") in offered:
                args = obj.get("arguments", {})
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        args = {"_raw": args}
                if isinstance(args, dict):
                    if recovery is not None:
                        recovery.update(_describe_recovery(
                            text, pos, pos + len(candidate)))
                    return [ToolCallResponse(
                        id="recovered_call_0",
                        name=obj["name"],
                        arguments=args,
                    )]
        pos = text.find("{", pos + 1)
    return []


# --- Retry classification ---------------------------------------------------

_TRANSIENT_BODY_MARKERS = ("loading", "swapping", "warming", "starting", "not yet ready")
_TERMINAL_BODY_MARKERS = ("unavailable", "crashed", "out of memory", "oom", "shut down")
_WARMUP_WINDOW_S = 5.0
_DEFAULT_MAX_ATTEMPTS = 3
_DEFAULT_BACKOFF_S = (1.0, 4.0, 16.0)

# --- Payload-suspect annotation (opt-in, OBSERVE-ONLY, UNBENCHED) -----------
# A transport-level failure that follows a prompt which grew sharply over the
# last request this endpoint ACCEPTED is suspicious: the same bytes are about
# to be re-dispatched, and if the size is what killed them the retry ladder is
# terminal by construction. On 2026-08-24 that cost two turns 81.5s and 76s of
# wall, three identical billed dispatches each
# (`acceptance/chat_bigread_2026_08_24/EVIDENCE.md` case 1).
#
# The lever ONLY annotates `RetryDecision.reason`; retry and delay are the
# values the existing rules produce, unchanged. See `luxe.sdd` for why the
# enforcing version (at most one retry) is a promotion step and not this
# commit.
_PAYLOAD_SUSPECT_GROWTH = 2.0
#: Absolute floor, in prompt CHARACTERS. ~16k tokens at chars/4 — half of the
#: smallest window luxe fields (32768). Below it, no plausible window is at
#: risk and a growth ratio means nothing.
_PAYLOAD_SUSPECT_MIN_CHARS = 65_536


def payload_suspect_enabled() -> bool:
    """Whether payload-suspect annotation is on for this process.

    Opt-IN grammar (`agents/flags.py`'s spelling for a lever that has not been
    benched): ONLY the exact string "1". Read at call time, never cached, so a
    test can set it per-case and so a long-lived chat process picks it up.
    """
    return os.environ.get("LUXE_PAYLOAD_SUSPECT_RETRY") == "1"


def prompt_chars(body: dict[str, Any]) -> int:
    """Characters of the prompt `body` carries, or 0 if it cannot be measured.

    Characters, not tokens: this is a RATIO test between two requests to the
    same endpoint, so any monotone measure works and characters need no
    tokenizer guess. Only `messages` counts — `tools` is a per-role constant
    that cannot grow mid-turn, and including it would dilute exactly the jump
    this is looking for.

    Never called unless `payload_suspect_enabled()`, so the default path pays
    nothing for it.
    """
    messages = body.get("messages") or []
    if not messages:
        return 0                      # nothing to measure is not a measurement
    try:
        return len(json.dumps(messages, ensure_ascii=False))
    except (TypeError, ValueError):
        return 0


def _payload_suspect(request_chars: int | None, last_accepted_chars: int | None) -> bool:
    """True when this request is big AND grew sharply over the last accepted one.

    Both conditions are required. Growth alone is the normal shape of an early
    agent turn (step 1 is system-prompt-and-tool-JSON; step 2 carries the first
    tool result), and size alone is a request the endpoint may be perfectly
    happy with. A missing baseline is NOT suspicion: with nothing accepted yet
    there is no growth to claim.
    """
    if not payload_suspect_enabled():
        return False
    if not request_chars or request_chars < _PAYLOAD_SUSPECT_MIN_CHARS:
        return False
    if not last_accepted_chars or last_accepted_chars <= 0:
        return False
    return request_chars >= last_accepted_chars * _PAYLOAD_SUSPECT_GROWTH


class ProgressStall(httpx.ReadTimeout):
    """A request that stayed ALIVE (keepalives kept arriving) but made no
    progress for a whole progress budget (`stall_timeout_s` /
    `decode_stall_timeout_s`, the B6 deadlines).

    A `ReadTimeout` subclass so every reader that already handles a read
    timeout — callers, `except httpx.HTTPError`, message formats — keeps
    working. Its own class so `classify_failure` can tell it apart from a
    plain read timeout: a plain one means the socket went silent for
    `timeout_s`, which a retry plausibly fixes; this one means the server
    spent the full, deliberately generous budget (1800s by default) holding
    the request open without producing anything. Retrying it bought up to
    `max_attempts × stall_timeout_s` (90 minutes by default) of one wedged
    request, with no evidence a retry ever rescued one (2026-09-26 review).
    """


@dataclass
class RetryDecision:
    # Do NOT add fields here without checking `scripts/bigread_drill.py:241`,
    # which parses this dataclass's REPR out of debug.log
    # (`RetryDecision(retry=…, reason='…', delay_s=…)`). That is why the
    # payload-suspect lever below annotates `reason` instead of carrying a
    # flag: a new field changes the repr of every decision on every path,
    # including with the lever off.
    retry: bool
    reason: str
    delay_s: float = 0.0


def classify_failure(
    *,
    exc: Exception | None = None,
    status_code: int | None = None,
    body: str = "",
    elapsed_since_start_s: float = 0.0,
    attempt: int = 0,
    max_attempts: int = _DEFAULT_MAX_ATTEMPTS,
    # Size of THIS request's prompt, and of the last one this endpoint
    # accepted, in characters (`prompt_chars`). Both default None = "not
    # measured", which is what every pre-2026-08-24 caller passes and what the
    # unit tests that call this function directly pass. Read ONLY by the
    # payload-suspect annotation below, and only when
    # `LUXE_PAYLOAD_SUSPECT_RETRY=1`; no decision anywhere else consults them.
    request_chars: int | None = None,
    last_accepted_chars: int | None = None,
) -> RetryDecision:
    """Decide whether to retry based on the failure shape and elapsed time.

    Retry on:
      - connection / read timeouts (httpx.RequestError, httpx.TimeoutException)
      - 5xx with body containing transient markers (loading / swapping / warming)
      - 5xx with empty body within `_WARMUP_WINDOW_S` of `elapsed_since_start_s`.
        `Backend` measures that from the REQUEST's first attempt, not from its
        own creation, so in practice a FAST empty 5xx retries until attempts
        run out; only a request that has already spent 5s fails fast. That is
        deliberate (2026-09-26 decision): availability beats a stricter
        reading for the fallback kit, and every bench to date ran this way

    Fail fast on:
      - 4xx (our request bug, retrying won't help) — EXCEPT 429, see below
      - 5xx with terminal markers (unavailable / crashed / OOM)
      - 5xx with empty body once the request has spent the window (assume
        terminal)
      - a `ProgressStall` (a full progress budget spent on keepalives — see
        the class for why that is not worth another budget)
      - any failure on the last attempt

    429 is the one 4xx that is not our bug (2026-08-17, openrouter): a rate
    limit is the normal backpressure signal from a metered provider and the
    same request succeeds moments later, which is exactly what the existing
    backoff is for. Local engines never emit it, so this cannot perturb them.
    402 (out of credits) deliberately stays terminal — retrying a request the
    account cannot pay for burns the retry budget to reach the same answer.

    `request_chars`/`last_accepted_chars` add a NON-BINDING annotation to the
    transient-transport reason when `LUXE_PAYLOAD_SUSPECT_RETRY=1` (see
    `_payload_suspect`). Every decision this function returns — retry and
    delay, on every branch — is what it has always been; the lever changes one
    string, and only with the env var set.
    """
    if attempt + 1 >= max_attempts:
        return RetryDecision(retry=False, reason="exhausted-attempts")

    delay = _DEFAULT_BACKOFF_S[min(attempt, len(_DEFAULT_BACKOFF_S) - 1)]

    # Before the transport branch: a ProgressStall IS a ReadTimeout.
    if isinstance(exc, ProgressStall):
        return RetryDecision(retry=False, reason="progress-stall")

    if isinstance(exc, (httpx.ConnectError, httpx.ReadTimeout, httpx.ConnectTimeout,
                        httpx.NetworkError, httpx.RemoteProtocolError)):
        reason = f"transient-{type(exc).__name__}"
        # Transport-level only, deliberately. A status-carrying failure was
        # ingested and answered by the server: 4xx (`context_length_exceeded`
        # among them) already fails fast, and a 5xx already has a body to
        # classify. Nothing there would be improved by a size guess.
        if _payload_suspect(request_chars, last_accepted_chars):
            reason = f"{reason}-payload-suspect"
            logger.warning(
                "payload-suspect: %s after prompt grew %.1fx (last accepted "
                "%d chars, this request %d chars) — retrying anyway "
                "(observe-only lever)",
                type(exc).__name__,
                (request_chars or 0) / max(last_accepted_chars or 1, 1),
                last_accepted_chars or 0,
                request_chars or 0,
            )
        return RetryDecision(retry=True, reason=reason, delay_s=delay)

    if status_code is None:
        # Other RequestError subclasses we don't specifically recognise — treat as terminal.
        if exc is not None:
            return RetryDecision(retry=False, reason=f"unknown-error-{type(exc).__name__}")
        return RetryDecision(retry=False, reason="no-status-no-exception")

    if status_code == 429:
        return RetryDecision(retry=True, reason="429-rate-limited", delay_s=delay)

    if 400 <= status_code < 500:
        return RetryDecision(retry=False, reason=f"4xx-{status_code}")

    if 500 <= status_code < 600:
        body_lc = (body or "").lower()
        for marker in _TERMINAL_BODY_MARKERS:
            if marker in body_lc:
                return RetryDecision(retry=False, reason=f"5xx-terminal-{marker}")
        for marker in _TRANSIENT_BODY_MARKERS:
            if marker in body_lc:
                return RetryDecision(retry=True, reason=f"5xx-transient-{marker}", delay_s=delay)
        if not body_lc.strip() and elapsed_since_start_s < _WARMUP_WINDOW_S:
            return RetryDecision(retry=True, reason="5xx-empty-warmup", delay_s=delay)
        return RetryDecision(retry=False, reason="5xx-empty-post-warmup")

    return RetryDecision(retry=False, reason=f"unexpected-{status_code}")


# --- Backend ---------------------------------------------------------------


class BackendError(Exception):
    """Raised when the backend gives up after retries."""


class _StatusFailure(Exception):
    """One attempt failed with an ANSWER rather than a transport error.

    Either an HTTP error status (classified by `classify_failure` from the
    status and body, as it always was) or a 200 whose body is itself an error
    or unparseable — those carry a preset `decision` and their own `message`,
    because `classify_failure`'s status table has no row for "200, but the
    body says it failed". Internal to `Backend._with_retries`; never escapes.
    """

    def __init__(self, status_code: int, body: str, *,
                 decision: RetryDecision | None = None, message: str = ""):
        super().__init__(message or body[:200])
        self.status_code = status_code
        self.body = body
        self.decision = decision
        self.message = message


@dataclass
class _Attempt:
    """Per-attempt state the retry loop reads after a failure."""
    # Set once ANY generation reached this process on the stream path —
    # content (already handed to `on_token`), reasoning (already handed to
    # `on_reasoning`), or a tool-call fragment. After that a retry would
    # replay the live tail from the start and, on a metered provider, bill
    # the generation a second time.
    output: bool = False


#: Reasons for the two 200-body failure shapes. Both TERMINAL — see
#: `Backend._parse_completion`.
_ERROR_BODY_REASON = "200-error-body"
_MALFORMED_BODY_REASON = "200-malformed-body"
_STREAM_ERROR_CHUNK_REASON = "stream-error-chunk"


def _error_text(err: Any) -> str:
    """The human part of an OpenAI-style `error` value (dict or string)."""
    if isinstance(err, dict):
        msg = err.get("message")
        code = err.get("code")
        if msg and code not in (None, ""):
            return f"{msg} [code={code}]"
        if msg:
            return str(msg)
        try:
            return json.dumps(err, ensure_ascii=False)[:200]
        except (TypeError, ValueError):
            return repr(err)[:200]
    return str(err)[:200]


# --- waiting for a model unload (opt-in: `Backend.unload_wait_s`) ------------
# oMLX refuses work for a model it is unloading ("... cannot start work while
# unload is pending ...") and aborts what was running ("... is being
# unloaded"). Both pass in about a second.
_UNLOAD_MARKERS = ("unload is pending", "being unloaded")
_UNLOAD_RETRY_S = 1.0
_UNLOAD_NOTICE_EVERY_S = 5.0
# The sleep is cut this fine so that a cancel lands at once. A power of two:
# the slices add up to `_UNLOAD_RETRY_S` exactly.
_UNLOAD_POLL_S = 0.125
_UNLOAD_PENDING_REASON = "unload-pending"
_UNLOAD_EXPIRED_REASON = "unload-wait-expired"
_SERVER_ERROR_NOTICE_RE = re.compile(r"\s*\[Error: (.*)\]\s*", re.DOTALL)


@dataclass
class _UnloadWait:
    """What one request has spent waiting for an unload, over all its waits."""
    waited_s: float = 0.0
    noticed_s: float | None = None      # `waited_s` at the last notice


def _mentions_unload(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _UNLOAD_MARKERS)


def _unload_text(fail: _StatusFailure) -> str | None:
    """The server's own words when `fail` says the model is being unloaded.

    Only a 409, or an error object inside a 200: a 400 that happens to quote
    the phrase is still our bug, and a malformed 200 is the model's output.
    """
    in_band = fail.decision is not None and fail.decision.reason in (
        _ERROR_BODY_REASON, _STREAM_ERROR_CHUNK_REASON)
    if fail.status_code != 409 and not in_band:
        return None
    try:
        data = json.loads(fail.body)
    except ValueError:
        data = None
    err = data.get("error") if isinstance(data, dict) else None
    text = _error_text(err) if err else ""
    if _mentions_unload(text):
        return text
    # Plain text, or JSON in a shape we do not know.
    return fail.body[:200] if _mentions_unload(fail.body) else None


def _unload_notice(chunk: dict[str, Any]) -> str | None:
    """The abort text of a chunk that is the server's notice, not the model's.

    oMLX announces an abort twice: first as ordinary text (answer or
    reasoning), "\\n\\n[Error: Request aborted because ... is being
    unloaded]", then as the error chunk. Shown to the caller, the first would
    count as output and rule out every retry.
    """
    choices = chunk.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices else None
    delta = choice.get("delta") if isinstance(choice, dict) else None
    if not isinstance(delta, dict):
        return None
    for key in ("content", *_REASONING_KEYS):
        text = delta.get(key)
        found = (_SERVER_ERROR_NOTICE_RE.fullmatch(text)
                 if isinstance(text, str) else None)
        if found and _mentions_unload(found[1]):
            return found[1]
    return None


#: Body fields `body_extras` may never set. Everything luxe assembles from the
#: role config and the loop's messages is off-limits: a per-endpoint dict is
#: configuration, and configuration must not be able to rewrite the request.
_PROTECTED_BODY_KEYS = frozenset({
    "model", "messages", "tools", "max_tokens", "temperature", "stream",
})


#: Keys a delta/message may carry the reasoning channel under. OpenRouter and
#: DeepSeek-style servers use `reasoning`; several OpenAI-compatible proxies
#: emit `reasoning_content` for the same thing. Both are tolerated because
#: guessing wrong means a reasoning model looks silent (chat.sdd).
_REASONING_KEYS = ("reasoning", "reasoning_content")


def _reasoning_text(blob: Any) -> str:
    """The reasoning fragment out of a delta or message object, or "".

    Never raises and never returns a non-str: this feeds a progress clock and
    a character counter, both of which must survive a provider sending
    something structured (`reasoning_details` is a list, and is ignored here).
    """
    if not isinstance(blob, dict):
        return ""
    for key in _REASONING_KEYS:
        val = blob.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def _usage_cost(usage: dict[str, Any]) -> float | None:
    """USD cost out of an OpenAI-compatible `usage` block, or None.

    OpenRouter nests it as `usage.cost` (a float) when the request body
    declared `usage: {"include": true}` — see BackendEntry.body_extras. None
    means "not reported", which the cost surfaces render as absent rather than
    as free.
    """
    if not isinstance(usage, dict):
        return None
    raw = usage.get("cost")
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _parse_sse_line(line: str) -> tuple[str, dict[str, Any]] | None:
    """One SSE line → (payload, chunk), or None for a line carrying no chunk.

    Blank lines, comments, `[DONE]`, non-JSON and non-object JSON are all
    skipped rather than raised: none of them is an answer, and `[DONE]` is
    not a terminator (the server closing the body is). `payload` is the line
    with its `data: ` prefix and surrounding whitespace removed — what an
    in-band error reports as the body.
    """
    if not line:
        return None
    if line.startswith("data: "):
        line = line[len("data: "):]
    line = line.strip()
    if not line or line == "[DONE]":
        return None
    try:
        chunk = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(chunk, dict):
        return None
    return line, chunk


@dataclass
class _StreamAccumulator:
    """Everything one streaming attempt has received, plus its progress clock.

    Owned by `Backend._stream_once`, one per attempt, so a retried attempt
    starts from nothing. Every method that sees a fragment updates the clock
    and `_Attempt.output` BEFORE firing the fragment's callback — a sink that
    raises must not leave the attempt looking output-free (and so retryable).
    """
    t0: float
    text_parts: list[str] = field(default_factory=list)
    reasoning_parts: list[str] = field(default_factory=list)
    reasoning_chars: int = 0
    tool_frags: dict[int, dict[str, Any]] = field(default_factory=dict)
    finish_reason: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    timings: dict[str, Any] | None = None
    ttft: float = 0.0
    started: bool = False
    # Distinct from `started` (which pins ttft to the first *content*
    # token): tool-call fragments are progress too, and a tool-only
    # turn must still get the tighter decode bound.
    decoding: bool = False
    # Time of the last event that advanced the work. Set when the response
    # headers arrive; keepalives never touch it.
    last_progress: float = 0.0

    def check_progress(self, stall_timeout_s: float,
                       decode_stall_timeout_s: float) -> None:
        """Raise `ProgressStall` once the gap since progress exceeds its bound."""
        now = time.monotonic()
        bound = decode_stall_timeout_s if self.decoding else stall_timeout_s
        if now - self.last_progress > bound:
            raise ProgressStall(
                f"progress stall: {now - self.last_progress:.0f}s of "
                f"keepalive chunks with no "
                f"{'tokens' if self.decoding else 'first token'} "
                f"(bound={bound:.0f}s)"
            )

    def add_chunk(
        self,
        chunk: dict[str, Any],
        progress: _Attempt,
        on_token: Callable[[str], None] | None,
        on_reasoning: Callable[[str], None],
    ) -> None:
        """Fold one (non-error) chunk in: usage, timings, then each choice."""
        # Usage-only terminal chunk has empty choices.
        if isinstance(chunk.get("usage"), dict):
            self.usage = chunk["usage"]
            self.last_progress = time.monotonic()
        if isinstance(chunk.get("timings"), dict):
            # llama-server's per-request accounting (final chunk).
            self.timings = chunk["timings"]
        for choice in chunk.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta", {}) or {}
            self._add_delta(delta, progress, on_token, on_reasoning)
            if choice.get("finish_reason"):
                self.finish_reason = choice["finish_reason"]
                self.last_progress = time.monotonic()

    def _add_delta(
        self,
        delta: dict[str, Any],
        progress: _Attempt,
        on_token: Callable[[str], None] | None,
        on_reasoning: Callable[[str], None],
    ) -> None:
        """One choice's delta, channel by channel: reasoning, content, tools."""
        # REASONING CHANNEL. Counts as progress — a reasoning model can think
        # for minutes before its first content token, and those chunks used
        # to be invisible to both clocks, so a working request looked like a
        # stall and died as a "timeout". It deliberately does NOT set
        # `decoding`: no answer token has arrived, so the generous
        # pre-first-token bound is still the right one.
        think = _reasoning_text(delta)
        if think:
            self.reasoning_parts.append(think)
            self.reasoning_chars += len(think)
            self.last_progress = time.monotonic()
            progress.output = True
            on_reasoning(think)
        piece = delta.get("content") or ""
        if piece:
            if not self.started:
                self.ttft = time.monotonic() - self.t0
                self.started = True
            self.text_parts.append(piece)
            self.last_progress = time.monotonic()
            self.decoding = True
            progress.output = True
            if on_token:
                on_token(piece)
        for tc in delta.get("tool_calls") or []:
            self._add_tool_fragment(tc, progress)

    def _add_tool_fragment(self, tc: dict[str, Any], progress: _Attempt) -> None:
        """Merge one tool-call fragment into its slot (keyed by `index`)."""
        self.last_progress = time.monotonic()
        self.decoding = True
        progress.output = True
        idx = tc.get("index", 0)
        slot = self.tool_frags.setdefault(
            idx, {"id": "", "name": "", "arguments": ""}
        )
        if tc.get("id"):
            slot["id"] = tc["id"]
        fn = tc.get("function") or {}
        if fn.get("name"):
            slot["name"] = fn["name"]
        if fn.get("arguments"):
            slot["arguments"] += fn["arguments"]

    def tool_calls(self) -> list[ToolCallResponse]:
        """The assembled native tool calls, in index order."""
        tc_list: list[ToolCallResponse] = []
        for idx in sorted(self.tool_frags):
            frag = self.tool_frags[idx]
            raw = frag["arguments"] or "{}"
            try:
                args = json.loads(raw)
            except json.JSONDecodeError:
                args = {"_raw": raw}
            tc_list.append(ToolCallResponse(
                id=frag["id"], name=frag["name"], arguments=args,
            ))
        return tc_list


class Backend:
    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000",
        model: str = "",
        # 600s suits the local box. Slow remote endpoints need more — dense
        # 16384-tok turns over a Tailscale link can run ~25 min, and a 600s
        # read-timeout there left dead-request hangs. That case is now expressed
        # per-endpoint via BackendEntry.timeout_s (configs/chat.yaml `backends:`
        # a remote Mac → 2400), NOT by raising this default.
        timeout_s: float = 600.0,
        api_key: str = "",
        max_attempts: int = _DEFAULT_MAX_ATTEMPTS,
        # --- progress deadlines (B6) ---------------------------------------
        # `timeout_s` above is httpx's PER-READ deadline: it fires only after
        # that long with NO byte at all. oMLX deliberately breaks the silence —
        # it emits keepalives so a long prefill doesn't trip the read timeout
        # (SSE chunks with `"model": "keepalive"` when streaming; a bare space
        # byte under chunked encoding when not). Those bytes reset the read
        # clock, so a request whose generation has STOPPED — model unloaded
        # mid-flight, worker crash, OOM recovery — used to hang forever with no
        # error and no log line. Observed at 23 minutes against a 600s timeout.
        #
        # So we keep a second clock, on PROGRESS rather than on bytes.
        # Keepalives are liveness, not progress, and never reset it.
        #
        # Two bounds, because a stalled request and a slow one look identical
        # until the first token: before any content arrives the wait is a
        # legitimate prefill (which is exactly what keepalives exist to cover),
        # so it gets a generous budget; once tokens are flowing a gap is
        # unambiguous and gets a tight one. Raising `timeout_s` cannot
        # substitute for either — no finite per-read value survives a trickle.
        stall_timeout_s: float = 1800.0,
        decode_stall_timeout_s: float = 120.0,
        # --- declared per-endpoint body fields (2026-08-17) -----------------
        # Vendor extensions this ENDPOINT wants on every chat body, merged at
        # the top level (never `extra_body` — see the note in `chat` below).
        # OpenRouter needs `{"usage": {"include": true}}` to report per-request
        # cost. CONSTRUCTOR-injected rather than a `chat()` kwarg on purpose:
        # `agents/loop.py`'s call site is frozen (chat.sdd Must-not), and a
        # Backend built by the benchmark path never receives extras, so
        # tests/test_golden_request.py stays byte-identical by construction.
        body_extras: dict[str, Any] | None = None,
        # Whether an EMPTY `api_key` may fall back to the ambient OMLX_API_KEY
        # (see below). True keeps the behaviour every local caller has always
        # had. Callers building a THIRD-PARTY endpoint pass False: the fleet's
        # oMLX key must never be sent to another vendor's server because the
        # endpoint's own variable happened to be unset (chat/slots.py).
        key_fallback: bool = True,
        # Whether `num_ctx` (the Ollama/oMLX window hint) belongs on the wire
        # for this endpoint. True is the shipped behaviour everywhere it has
        # ever been sent. Declared False by the chat wiring for endpoints where
        # the field is meaningless — a hosted provider fixes the window per
        # model and luxe's `num_ctx` there is pure CLIENT-SIDE accounting
        # (compaction thresholds, ctx%). This is a per-endpoint declaration
        # like `body_extras`, not an engine test: `Backend` is never told what
        # engine it is talking to, and nothing here reads one.
        send_num_ctx: bool = True,
        # How to NAME this endpoint's serving stack in a user-facing error
        # ("oMLX" | "OpenRouter" | a raw engine string). Diagnostics only —
        # nothing on the wire reads it, and `Backend` still learns no engine
        # BEHAVIOUR from it (chat.sdd: `engine:` is diagnostic-only).
        #
        # Exists because every failure string below was hardcoded "oMLX". On
        # 2026-08-24 a turn on the OpenRouter backend died with
        # "oMLX stream failed: RemoteProtocolError … (exhausted-attempts)",
        # naming a serving stack that was not in the request path at all — the
        # first thing a post-outage reader would chase is a local oMLX that was
        # perfectly healthy (session 168f1825a1fd; see
        # `acceptance/chat_bigread_2026_08_24/EVIDENCE.md` finding 1).
        #
        # The default is the literal string every message has always carried,
        # so a Backend built without it — which is every benchmark/maintain
        # construction (`maintain.py`) — raises byte-identical text.
        engine_label: str = "oMLX",
        # How long one request may wait, in total, for the server to finish
        # unloading its model (`_wait_for_unload`). 0 = such a 409 or abort is
        # terminal like any other, which is what the benchmark and maintain
        # path relies on; only chat opts in.
        unload_wait_s: float = 0,
    ):
        self.engine_label = engine_label or "oMLX"
        self.send_num_ctx = send_num_ctx
        # Live reasoning-channel sink, set by the CHAT front-end on the Backend
        # instance it owns (chat/slots.py builds it). An INSTANCE attribute
        # rather than a `chat()` kwarg on purpose: `agents/loop.py`'s
        # `backend.chat` call site and `run_agent`'s signature are frozen
        # (chat.sdd Must-not), and a benchmark Backend is constructed without
        # a front-end, so this stays None there and the deterministic path
        # never learns the channel exists. Display-only: it receives fragments
        # so a UI can show "thinking…", and nothing it is handed is ever
        # returned in `ChatResponse.text`.
        self.on_reasoning: Callable[[str], None] | None = None
        self.unload_wait_s = unload_wait_s
        # Instance attributes for the same reason as `on_reasoning`, and used
        # only while waiting for an unload. `on_wait` gets a status line for
        # the user. `check_cancel` raises to end the wait (ChatCancelled, as
        # the chat's `on_token` does): with no token arriving, a cancel
        # has no other way in when the turn runs off the main thread.
        self.on_wait: Callable[[str], None] | None = None
        self.check_cancel: Callable[[], None] | None = None
        self.body_extras: dict[str, Any] = dict(body_extras or {})
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s
        self.stall_timeout_s = stall_timeout_s
        self.decode_stall_timeout_s = decode_stall_timeout_s
        self.max_attempts = max_attempts
        # Pick api_key from arg first, then env → ~/.luxe/secrets.env →
        # keychain (luxe.secrets). Many oMLX deployments require auth;
        # without a key, every chat call 401s — and shells that source
        # secrets.env without exporting used to produce exactly that.
        # `key_fallback=False` suppresses it: for a third-party endpoint the
        # right outcome of a missing key is an unauthenticated request that
        # 401s (and a /doctor FAIL naming the variable), NOT the fleet's oMLX
        # credential in an Authorization header pointed at someone else's host.
        if not api_key and key_fallback:
            from luxe.secrets import resolve_api_key
            api_key = resolve_api_key()
        self.api_key = api_key
        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout_s, connect=30.0),
            headers=headers,
            # A loopback endpoint gets NO proxy — not the environment's, not
            # macOS's system one (`is_loopback_url`). Every other base_url
            # keeps httpx's `trust_env=True` default: remote endpoints are
            # deliberately routed through planeproxy's env vars sometimes.
            trust_env=not is_loopback_url(self.base_url),
        )
        # Size (in prompt characters) of the last request THIS endpoint
        # accepted — the baseline the payload-suspect annotation measures
        # growth against. Instance state, not a `chat()` kwarg, for three
        # reasons: (1) "the last request the server took" is a property of the
        # ENDPOINT, not of any one conversation, and this object is the only
        # thing that outlives a call while being scoped to one endpoint;
        # (2) `agents/loop.py`'s `backend.chat` call site and `run_agent`'s
        # signature are frozen (chat.sdd Must-not), so a parameter could never
        # be threaded from the path where the failure actually happens;
        # (3) it follows the precedent already set by `on_reasoning`.
        # It stays None on every process that has not set
        # `LUXE_PAYLOAD_SUSPECT_RETRY=1` — nothing measures it when off.
        self._last_accepted_prompt_chars: int | None = None
        # Running USD this instance has been billed, summed per REQUEST as
        # responses report `usage.cost` (0.0 forever on every local engine,
        # which reports none). Read-only bookkeeping: nothing on the wire or in
        # control flow consults it. It exists so chat's hard spend cap counts
        # requests billed by a turn that later errors or is interrupted — the
        # per-turn `AgentResult.cost_usd` sum is lost with the result
        # (chat/cost.py). An instance attribute for the same reason as
        # `on_reasoning`: `agents/loop.py`'s call site is frozen.
        self.cost_total_usd: float = 0.0

    def _note_cost(self, cost: float | None) -> float | None:
        """Add one response's reported cost to `cost_total_usd`; passthrough."""
        if cost:
            self.cost_total_usd += cost
        return cost

    def close(self) -> None:
        """Close the HTTP client (its pooled connections). Idempotent.

        A long-lived Backend (a chat session, a benchmark pipeline) is
        reclaimed at exit; this is for the short-lived ones — a one-shot
        unload probe — which otherwise leak a connection pool each.
        """
        self._client.close()

    def __enter__(self) -> "Backend":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int = 2048,
        temperature: float = 0.2,
        num_ctx: int | None = None,
        repeat_penalty: float | None = None,
        response_format: dict[str, Any] | None = None,
        stream: bool = False,
        on_token: Callable[[str], None] | None = None,
    ) -> ChatResponse:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": stream,
        }
        if tools:
            body["tools"] = tools
        if response_format is not None:
            # Constrained decoding (e.g. {"type": "json_object"}). Suppresses the
            # reasoning preamble for thinking models — load-bearing for the reflect
            # verifier, which must emit a parseable verdict, not a CoT trace.
            body["response_format"] = response_format
        # Vendor extensions go at the TOP LEVEL, not under an "extra_body" key
        # (2026-08-11). `extra_body` is an OpenAI *SDK* convention: the SDK
        # flattens that dict into the request body before sending. luxe posts
        # raw JSON (`json=body` below), so nesting it produced a literal
        # {"extra_body": {...}} field that no server has ever read — both knobs
        # below were dropped on the floor for the life of this file. Servers
        # ignore unknown top-level fields (oMLX's ChatCompletionRequest sets no
        # `extra` policy, so pydantic v2 defaults to "ignore"), which is what
        # makes flattening safe rather than a 400.
        if num_ctx is not None and self.send_num_ctx:
            # NOTE: oMLX has no per-request context knob at ANY spelling — it
            # enforces `validate_context_window()` against the model's native
            # length and 400s past it. This field is honoured by Ollama-style
            # backends and is kept for them; luxe's own `num_ctx` is meaningful
            # client-side regardless (compaction thresholds, ctx%). Do not read
            # its presence here as evidence the window was negotiated.
            body["num_ctx"] = num_ctx
        if repeat_penalty is not None:
            # Two spellings because the fleet runs two servers: llama.cpp
            # (`repeat_penalty`, llama-server/micro-mind) and oMLX (`repetition_penalty`
            # — a real field on its request model). Each ignores the other's.
            # Sending one spelling is how the C10 experiment came back a
            # "measured no-op": it was inert by construction. See lessons.md
            # 2026-08-11.
            body["repeat_penalty"] = repeat_penalty
            body["repetition_penalty"] = repeat_penalty
        if self.body_extras:
            # Endpoint-declared vendor fields, same top-level placement and for
            # the same reason as the two knobs above. Last so an endpoint can
            # state what it needs without a config file being able to silently
            # rewrite `model`/`messages`/`tools` — those are asserted below.
            for key, value in self.body_extras.items():
                if key in _PROTECTED_BODY_KEYS:
                    logger.warning(
                        "body_extras key %r ignored: it would overwrite the "
                        "request luxe assembled", key)
                    continue
                body[key] = value

        # Opt-in streaming path for the interactive chat front-end. The default
        # (stream=False) leaves the body byte-identical to the legacy request and
        # never touches `on_token` — the benchmark/maintain path is unchanged.
        if stream:
            return self._chat_stream(body, on_token=on_token)

        return self._with_retries(
            body, lambda _progress: self._chat_once(body, tools),
            failed="call failed", exhausted="retries exhausted")

    def _with_retries(
        self,
        body: dict[str, Any],
        run_once: Callable[[_Attempt], ChatResponse],
        *,
        failed: str,
        exhausted: str,
    ) -> ChatResponse:
        """The ONE retry loop both response paths run: attempt → classify →
        log → sleep or raise.

        It was two hand-copied loops until 2026-09; they had already drifted
        once (the stream path logged nothing until 2026-08-04). The two log
        lines are byte-identical to what both loops emitted —
        `scripts/toolcall_taxonomy.py` and `scripts/bigread_drill.py` parse
        them out of debug.log (luxe.sdd) — and `failed`/`exhausted` carry the
        only wording the two paths ever differed in.

        `run_once` performs one attempt and returns the response, or raises:
        `_StatusFailure` for an answered failure, `httpx.HTTPError`/`OSError`
        for a transport one. Anything else propagates untouched, as before.

        With `unload_wait_s` set, a failure that says the model is being
        unloaded is waited for here without using up an attempt.
        """
        attempt = 0
        last_decision: RetryDecision | None = None
        # The empty-5xx warmup clock: from this request's first attempt (see
        # classify_failure — kept per-request on purpose).
        request_t0 = time.monotonic()
        # Measured once (the body does not change between attempts) and ONLY
        # when the lever is on, so the default path never serialises the
        # prompt a second time. `_chat_stream` rewrites `stream`/
        # `stream_options` only, so both paths measure the same `messages`.
        req_chars = prompt_chars(body) if payload_suspect_enabled() else None
        unload = _UnloadWait()

        while attempt < self.max_attempts:
            progress = _Attempt()
            attempt_t0 = time.monotonic()
            try:
                resp = run_once(progress)
            except _StatusFailure as fail:
                unload_text = (
                    _unload_text(fail)
                    if self.unload_wait_s > 0 and not progress.output else None)
                if unload_text is not None:
                    # A refusal the server sat on is waiting too. The time of
                    # an aborted request is not: that one was running.
                    if unload.waited_s and fail.status_code == 409:
                        unload.waited_s += time.monotonic() - attempt_t0
                    wait_t0 = time.monotonic()
                    self._wait_for_unload(fail, unload_text, unload)
                    spent = time.monotonic() - wait_t0
                    unload.waited_s += spent
                    # Waiting does not age the request (empty-5xx warmup).
                    request_t0 += spent
                    continue
                decision = fail.decision or classify_failure(
                    status_code=fail.status_code,
                    body=fail.body,
                    elapsed_since_start_s=time.monotonic() - request_t0,
                    attempt=attempt,
                    max_attempts=self.max_attempts,
                )
                last_decision = decision
                logger.warning(
                    "backend %s status=%d body=%r decision=%s",
                    self.model, fail.status_code, fail.body[:200], decision,
                )
                if not decision.retry:
                    raise BackendError(
                        fail.message
                        or f"{self.engine_label} returned {fail.status_code}: "
                           f"{fail.body[:200]} ({decision.reason})"
                    ) from None
            except (httpx.HTTPError, OSError) as exc:
                decision = classify_failure(
                    exc=exc,
                    elapsed_since_start_s=time.monotonic() - request_t0,
                    attempt=attempt,
                    max_attempts=self.max_attempts,
                    request_chars=req_chars,
                    last_accepted_chars=self._last_accepted_prompt_chars,
                )
                if decision.retry and progress.output:
                    # Output already left this process (live tail, reasoning
                    # sink) and a metered provider already billed it: a retry
                    # would replay the tail from the start and bill twice.
                    # Fail the turn instead — chat keeps the REPL alive on a
                    # BackendError and `/retry` resends deliberately. The
                    # suffix keeps the `transient-<Exc>` prefix every reader
                    # matches on.
                    decision = RetryDecision(
                        retry=False, reason=f"{decision.reason}-after-output")
                last_decision = decision
                logger.warning(
                    "backend %s exception=%s decision=%s",
                    self.model, type(exc).__name__, decision,
                )
                if not decision.retry:
                    raise BackendError(
                        f"{self.engine_label} {failed}: {type(exc).__name__}: "
                        f"{exc} ({decision.reason})"
                    ) from exc
            else:
                # The server ingested this prompt and answered it: it becomes
                # the baseline the next failure's growth is measured against.
                if req_chars is not None:
                    self._last_accepted_prompt_chars = req_chars
                resp.retries = attempt
                return resp
            time.sleep(decision.delay_s)
            attempt += 1

        # Loop exhausted without success
        reason = last_decision.reason if last_decision else "unknown"
        raise BackendError(
            f"{self.engine_label} {exhausted} after "
            f"{self.max_attempts} attempts ({reason})"
        )

    def _wait_for_unload(
        self, fail: _StatusFailure, server_text: str, unload: _UnloadWait,
    ) -> None:
        """Sleep once before asking again, or raise BackendError when this
        request has already waited `unload_wait_s`."""
        remaining = self.unload_wait_s - unload.waited_s
        if remaining > 0:
            decision = RetryDecision(
                retry=True, reason=_UNLOAD_PENDING_REASON,
                delay_s=min(_UNLOAD_RETRY_S, remaining))
        else:
            decision = RetryDecision(retry=False, reason=_UNLOAD_EXPIRED_REASON)
        logger.warning(
            "backend %s status=%d body=%r decision=%s",
            self.model, fail.status_code, fail.body[:200], decision,
        )
        if not decision.retry:
            raise BackendError(
                f"{self.engine_label} refused the request: {server_text} "
                f"({decision.reason}). The model was being unloaded and that "
                f"did not finish within {self.unload_wait_s:g}s; retry the "
                f"turn (/retry in chat)."
            ) from None

        if self.check_cancel:
            self.check_cancel()
        if self.on_wait and (
                unload.noticed_s is None
                or unload.waited_s - unload.noticed_s >= _UNLOAD_NOTICE_EVERY_S):
            unload.noticed_s = unload.waited_s
            self.on_wait(f"server is unloading {self.model}; waiting "
                         f"({unload.waited_s:.0f}s of {self.unload_wait_s:g})")
        left = decision.delay_s
        while left > 0:
            time.sleep(min(_UNLOAD_POLL_S, left))
            left -= _UNLOAD_POLL_S
            if self.check_cancel:
                self.check_cancel()

    def _chat_once(
        self, body: dict[str, Any], tools: list[dict[str, Any]] | None,
    ) -> ChatResponse:
        """One non-stream attempt (the benchmark/maintain path)."""
        t0 = time.monotonic()
        # Read via stream() rather than post() purely for visibility: post()
        # hands back a fully-buffered body, which gives us no way to notice
        # that the only thing arriving is keepalive whitespace. The REQUEST is
        # unchanged (same method, URL and json=body), so the benchmark payload
        # stays byte-identical — tests/test_golden_request.py pins that.
        with self._client.stream(
            "POST", "/v1/chat/completions", json=body
        ) as resp:
            if resp.status_code >= 400:
                resp.read()
            else:
                raw_body = self._read_body_with_progress(resp)
            wall = time.monotonic() - t0
        if resp.status_code >= 400:
            raise _StatusFailure(resp.status_code, resp.text)
        return self._parse_completion(raw_body, tools, wall)

    def _parse_completion(
        self, raw_body: bytes, tools: list[dict[str, Any]] | None, wall: float,
    ) -> ChatResponse:
        """A non-stream 200 body → ChatResponse, or a TERMINAL `_StatusFailure`.

        A 200 is not a success until its body says so. oMLX answers a
        non-stream request 200 up front and pads it with keepalives, so an
        error found AFTER that (e.g. "Model output contains an unrecoverable
        tool call", code=incomplete_tool_call — live 2026-09-26) can only
        arrive as an error object in the body. Indexing `data["choices"]`
        blindly turned that into `KeyError: 'choices'`, which the loop
        recorded as abort_reason "Backend error: 'choices'".

        Both shapes are terminal, deliberately:
          - retrying is SAFE here (oMLX warns that tool calls it already
            delivered must not be re-executed on a retry; a non-stream
            response delivered none) but not USEFUL: this is the model's
            output failing, and the same prompt at the benchmark's temp=0
            reproduces the same output, so a retry spends a full generation
            to arrive at the same error;
          - it keeps every outcome the benchmark path could produce what it
            was — these responses aborted the run before, and still do; only
            the abort_reason now says why.
        `usage: null` is NOT a failure: usage is optional, and a response
        with a message in it is an answer.
        """
        body_text = raw_body.decode("utf-8", "replace").strip()
        snippet = body_text[:200]

        def malformed(detail: str) -> _StatusFailure:
            decision = RetryDecision(retry=False, reason=_MALFORMED_BODY_REASON)
            return _StatusFailure(
                200, body_text, decision=decision,
                message=(f"{self.engine_label} returned a malformed 200 "
                         f"response ({detail}): {snippet!r} "
                         f"({decision.reason})"))

        try:
            data = json.loads(body_text)
        except ValueError:
            raise malformed("body is not JSON") from None
        if isinstance(data, dict) and data.get("error"):
            decision = RetryDecision(retry=False, reason=_ERROR_BODY_REASON)
            raise _StatusFailure(
                200, body_text, decision=decision,
                message=(f"{self.engine_label} returned an error in a 200 "
                         f"response: {_error_text(data['error'])} — body: "
                         f"{snippet!r} ({decision.reason})"))
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices:
            raise malformed("no choices")
        choice = choices[0]
        msg = choice.get("message") if isinstance(choice, dict) else None
        if not isinstance(msg, dict):
            raise malformed("no message")
        usage = data.get("usage")
        if not isinstance(usage, dict):
            usage = {}

        timing = GenerationTiming(
            prompt_tokens=usage.get("prompt_tokens", 0),
            completion_tokens=usage.get("completion_tokens", 0),
            total_s=wall,
            cost_usd=self._note_cost(_usage_cost(usage)),
            **_server_perf(usage, data.get("timings")),
        )

        tc_list: list[ToolCallResponse] = []
        for tc in msg.get("tool_calls") or []:
            try:
                fn = tc["function"]
                name = fn["name"]
                args = fn.get("arguments", "{}")
                call_id = tc.get("id", "")
            except (KeyError, TypeError, AttributeError):
                raise malformed("tool call without function.name") from None
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {"_raw": args}
            tc_list.append(ToolCallResponse(
                id=call_id,
                name=name,
                arguments=args,
            ))

        text = msg.get("content") or ""
        # Reasoning is COUNTED, never merged into `text`. On this path
        # there is nothing live to show, but the count is what lets a
        # blank answer be reported as "thought and said nothing"
        # rather than "returned nothing".
        reasoning_text = _reasoning_text(msg)
        reasoning_chars = len(reasoning_text)
        recovery: dict[str, Any] = {}
        refusal: dict[str, Any] = {}
        if not tc_list:
            # Native channel empty — check the text channel (see
            # recover_tool_calls_from_text above for why).
            tc_list = recover_tool_calls_from_text(
                text, tools, recovery, refusal=refusal,
                strict=_textfallback.strict_enabled())
            if tc_list:
                text = ""

        return ChatResponse(
            text=text,
            tool_calls=tc_list,
            finish_reason=choice.get("finish_reason", ""),
            timing=timing,
            reasoning_chars=reasoning_chars,
            reasoning_text=reasoning_text,
            text_recovery=recovery or None,
            text_refusal=refusal or None,
        )

    def _read_body_with_progress(self, resp) -> bytes:
        """Accumulate a non-streamed response body, aborting if it stalls.

        oMLX pads a pending non-stream response with a bare space byte every
        ~10s under `Transfer-Encoding: chunked` (legal leading JSON
        whitespace, so the eventual parse still works). Those bytes keep
        httpx's read timeout from ever firing, so we time the gap between
        bytes that carry actual content instead.

        Raises `ProgressStall` (a `httpx.ReadTimeout`) on stall. It is NOT
        retried (`classify_failure`): the budget is already the generous
        "is this server still working" bound, and spending it again per
        attempt is how one wedged request held a benchmark for 90 minutes.
        """
        if resp.is_stream_consumed:
            # Already materialised (e.g. httpx.MockTransport in tests, or any
            # transport that buffers eagerly). Nothing can trickle, so there is
            # nothing to time — and iter_raw() would raise StreamConsumed.
            return resp.content
        buf = bytearray()
        last_progress = time.monotonic()
        for raw in resp.iter_raw():
            now = time.monotonic()
            if raw.strip():           # anything that isn't padding is progress
                last_progress = now
            elif now - last_progress > self.stall_timeout_s:
                raise ProgressStall(
                    f"progress stall: {now - last_progress:.0f}s of keepalive "
                    f"padding with no response content "
                    f"(stall_timeout_s={self.stall_timeout_s:.0f})"
                )
            buf += raw
        return bytes(buf)

    def _chat_stream(
        self,
        body: dict[str, Any],
        *,
        on_token: Callable[[str], None] | None = None,
    ) -> ChatResponse:
        """SSE streaming path (chat front-end only).

        Reconstructs the same `ChatResponse` shape the non-stream path returns,
        firing `on_token(delta)` for each text fragment so the REPL can render
        live. Retries cover only failures BEFORE any output — connection
        establishment, an error status, a transport error ahead of the first
        content/reasoning/tool fragment. Once output has flowed, a mid-stream
        error fails the turn with a BackendError instead of retrying (see
        `_Attempt.output`): the user sees what arrived, and `/retry` resends.
        An in-band `{"error": …}` chunk (OpenRouter's mid-stream failure
        shape) is an error too, never a completion. Never used by benchmarks.
        """
        # Ask oMLX to include a usage block in the terminal chunk.
        body = {**body, "stream": True, "stream_options": {"include_usage": True}}
        return self._with_retries(
            body, lambda progress: self._stream_once(body, progress, on_token),
            failed="stream failed", exhausted="stream retries exhausted")

    def _stream_once(
        self,
        body: dict[str, Any],
        progress: _Attempt,
        on_token: Callable[[str], None] | None,
    ) -> ChatResponse:
        """One streaming attempt. Marks `progress.output` as output leaves."""
        t0 = time.monotonic()
        acc = _StreamAccumulator(t0=t0)
        with self._client.stream("POST", "/v1/chat/completions", json=body) as resp:
            if resp.status_code >= 400:
                resp.read()
                raise _StatusFailure(resp.status_code, resp.text)

            acc.last_progress = time.monotonic()
            for line in resp.iter_lines():
                # Checked BEFORE the blank-line skip, and before the
                # keepalive chunks are discarded below: those are
                # precisely the events that must not count as progress.
                acc.check_progress(self.stall_timeout_s,
                                   self.decode_stall_timeout_s)
                parsed = _parse_sse_line(line)
                if parsed is None:
                    continue
                payload, chunk = parsed
                if chunk.get("error"):
                    raise self._stream_error(payload, chunk)
                if self.unload_wait_s > 0 and not progress.output:
                    notice = _unload_notice(chunk)
                    if notice is not None:
                        error = {"error": notice}
                        raise self._stream_error(json.dumps(error), error)
                acc.add_chunk(chunk, progress, on_token, self._emit_reasoning)

        wall = time.monotonic() - t0
        tc_list = acc.tool_calls()
        text = "".join(acc.text_parts)
        recovery: dict[str, Any] = {}
        refusal: dict[str, Any] = {}
        if not tc_list:
            # Same text-channel salvage as the non-streaming path.
            # The raw JSON already streamed to `on_token` (the UI
            # showed it); what matters here is that the agent loop
            # sees a call, not prose.
            tc_list = recover_tool_calls_from_text(
                text, body.get("tools"), recovery, refusal=refusal,
                strict=_textfallback.strict_enabled())
            if tc_list:
                text = ""

        return ChatResponse(
            text=text,
            tool_calls=tc_list,
            finish_reason=acc.finish_reason,
            timing=GenerationTiming(
                prompt_tokens=acc.usage.get("prompt_tokens", 0),
                completion_tokens=acc.usage.get("completion_tokens", 0),
                total_s=wall,
                time_to_first_token_s=acc.ttft,
                cost_usd=self._note_cost(_usage_cost(acc.usage)),
                **_server_perf(acc.usage, acc.timings),
            ),
            reasoning_chars=acc.reasoning_chars,
            reasoning_text="".join(acc.reasoning_parts),
            text_recovery=recovery or None,
            text_refusal=refusal or None,
        )

    def _stream_error(self, payload: str, chunk: dict[str, Any]) -> _StatusFailure:
        """The TERMINAL failure for an in-band `{"error": …}` chunk.

        In-band failure after a 200 (OpenRouter documents this shape:
        `error` beside a `finish_reason: "error"` choice). It used to be
        skipped, and the stream read as an ordinary — empty or truncated —
        completion. Terminal whether or not tokens preceded it: the provider
        has already run (and billed) the attempt.
        """
        decision = RetryDecision(retry=False, reason=_STREAM_ERROR_CHUNK_REASON)
        return _StatusFailure(
            200, payload, decision=decision,
            message=(f"{self.engine_label} stream returned an "
                     f"error: {_error_text(chunk['error'])} "
                     f"({decision.reason})"))

    def _emit_reasoning(self, think: str) -> None:
        """Hand a reasoning fragment to `on_reasoning`, when one is attached.

        Reads the attribute per fragment, as the inline loop always did, so a
        sink attached or cleared mid-stream takes effect from the next one.
        """
        if self.on_reasoning:
            self.on_reasoning(think)

    def health(self, timeout_s: float | None = None) -> bool:
        # OSError as well as httpx.HTTPError: a socket-level ETIMEDOUT (macOS
        # errno 60, e.g. a dropped Tailscale route) is an OSError and must read
        # as "unhealthy", not crash the caller.
        #
        # `timeout_s` overrides the client's per-read deadline for THIS probe
        # only. None (every pre-2026-08-24 caller) keeps the client's own
        # value, which is sized for GENERATION — 600s locally, 2400s for the
        # slow remote entry. That is the right bound for a chat completion and the wrong
        # one for a liveness question asked on a failure path: a hung endpoint
        # that accepts the socket and never answers would hold the probe for
        # the full read timeout. `chat/slots.unreachable_hint` passes a few
        # seconds for exactly that reason (EVIDENCE.md finding 2).
        #
        # None now means `HEALTH_TIMEOUT_S`, not the client's generation
        # timeout (2026-09 review): every caller asks a liveness question, and
        # most passed nothing — `luxe ready` ("seconds") and the degrade path
        # could hang 10 min locally / 40 min remotely against a wedged endpoint.
        try:
            r = self._client.get(
                "/v1/models",
                timeout=HEALTH_TIMEOUT_S if timeout_s is None else timeout_s)
            return r.status_code == 200
        except (httpx.HTTPError, OSError):
            return False

    def list_models(self, timeout_s: float | None = None) -> list[str]:
        # `timeout_s` bounds THIS request only, like `health(timeout_s=)`:
        # `/doctor` uses the catalog GET as its liveness probe too (one
        # request instead of three), and a liveness question must not wait
        # out the generation-sized read timeout. None = the client's own.
        kw = {} if timeout_s is None else {"timeout": timeout_s}
        r = self._client.get("/v1/models", **kw)
        r.raise_for_status()
        return [m["id"] for m in r.json().get("data", [])]

    def list_models_full(self, timeout_s: float | None = None,
                         ) -> list[dict[str, Any]]:
        """The RAW `/v1/models` records, not just their ids.

        `list_models()` discards everything but `id`, which is right for a
        local server whose catalog is a handful of ids. A cloud catalog
        carries the two facts a user needs before spending money — `pricing`
        (per-token USD strings) and `supported_parameters` (does it do
        `tools`?) — so `/model find` reads them from here. One GET; the caller
        caches (chat/slots.py). `timeout_s` as in `list_models`.
        """
        kw = {} if timeout_s is None else {"timeout": timeout_s}
        r = self._client.get("/v1/models", **kw)
        r.raise_for_status()
        data = r.json().get("data", [])
        return [m for m in data if isinstance(m, dict)]

    def credits(self) -> dict[str, Any] | None:
        """This key's spend state from `GET /v1/key`, or None.

        OpenRouter-only surface, called ON DEMAND from `/usage` and nowhere
        else — an endpoint balance is not something to poll from a render
        path. `/v1/credits` looks like the obvious route but OpenRouter
        refuses it for inference keys (403, management keys only — probed
        live 2026-08-17); `/v1/key` reports the CURRENT key's
        `limit`/`usage`/`limit_remaining`, which is the number the person
        holding this key can actually act on. None means "couldn't ask"
        (offline, no such route, bad key); the caller says so rather than
        inventing a number.
        """
        try:
            r = self._client.get("/v1/key")
            r.raise_for_status()
            data = r.json().get("data")
        except (httpx.HTTPError, OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def assert_models_available(self, required: list[str]) -> list[str]:
        """Confirm all required model IDs resolve via /v1/models. Returns missing list."""
        available = set(self.list_models())
        return [m for m in required if m not in available]

    def loaded_models(self) -> list[str]:
        """Return the list of model IDs currently loaded in memory.

        Distinct from list_models() — that returns *available* models;
        this returns only those actually in RAM. Uses /v1/models/status,
        which oMLX exposes alongside the OpenAI-compatible /v1/models.
        """
        return [m.get("id", "") for m in self._models_status() if m.get("loaded")]

    def model_paths(self, timeout_s: float | None = None) -> dict[str, str]:
        """Map model id → the path oMLX loads its weights from.

        Powers the chat front-end's local-vs-network provenance flag
        (`chat/origin.py`): the path can be a symlink into the HF cache, a
        network mount, or a cloud-sync placeholder tree. Best-effort — an old
        or unreachable server yields `{}`.

        `timeout_s` bounds THIS request only (like `list_models(timeout_s=)`):
        chat asks this at session startup, where a wedged endpoint must not
        hold the TUI for the generation-sized read timeout. None = the
        client's own, unchanged.
        """
        return {m.get("id", ""): m.get("model_path", "")
                for m in self._models_status(timeout_s=timeout_s) if m.get("id")}

    def _models_status(self, timeout_s: float | None = None) -> list[dict[str, Any]]:
        """`/v1/models/status` model records, or [] when unavailable."""
        kw = {} if timeout_s is None else {"timeout": timeout_s}
        try:
            r = self._client.get("/v1/models/status", **kw)
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, OSError, ValueError):
            return []
        models = data.get("models", [])
        return models if isinstance(models, list) else []

    def unload_model(self, model_id: str) -> bool:
        """Free memory for one model. Returns True on success.

        oMLX endpoint: POST /v1/models/{model_id}/unload. Idempotent —
        unloading an already-unloaded model returns 200. Errors are
        swallowed (best-effort) since unload is a cleanup-time concern.
        """
        try:
            r = self._client.post(f"/v1/models/{model_id}/unload")
            return r.status_code == 200
        except (httpx.HTTPError, OSError):
            return False

    def unload_all_loaded(self, *, except_for: list[str] | None = None) -> dict[str, bool]:
        """Best-effort unload of every currently-loaded model. Returns a map
        of model_id → success. Models in `except_for` stay resident — useful
        for keeping a small "always-warm" set across runs.
        """
        keep = set(except_for or [])
        results: dict[str, bool] = {}
        for mid in self.loaded_models():
            if mid in keep:
                continue
            results[mid] = self.unload_model(mid)
        return results

    def thermal_guard(self, target_model: str, settle_s: float = 2.0,
                      max_wait_s: float = 30.0) -> bool:
        """Sleep briefly after a model swap and confirm the target is loaded.

        Returns True if the target is reported loaded within max_wait_s,
        False if the wait timed out (caller may proceed; the subsequent chat
        will retry on transient failures regardless).
        """
        time.sleep(settle_s)
        deadline = time.monotonic() + max_wait_s
        while time.monotonic() < deadline:
            try:
                if target_model in set(self.list_models()):
                    return True
            except (httpx.HTTPError, OSError):
                pass
            time.sleep(1.0)
        return False
