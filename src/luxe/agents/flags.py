"""The `LUXE_*` environment switches `run_agent` reads, in one frozen record.

Sixteen `os.environ.get(...)` calls were spread through the first two hundred
lines of `run_agent`, each with its own default and its own malformed-value
fallback. Reading them in one place makes the run's configuration inspectable
and testable without driving the loop.

This is a MOVE, not a redesign. Same variables, same defaults, same fallbacks,
same read order, read at the same point in the run. `run_agent` and its step
helpers read the fields directly (`flags.<field>`, since 2026-10-22; before
that each was copied to the local name it used pre-extraction).
No new switch belongs here without the `.sdd` entry that justifies it; the
opt-in modes each have invariants in `agents.sdd` that gate promotion.

One `LUXE_*` read deliberately does NOT live here:
`LUXE_TOKEN_LOG_INTERVAL`, read once at loop.py import (module constant).
(`LUXE_LOAD_PRIORS`, read by `cohort_priors`, and
`LUXE_EARLY_BAIL_TRAJECTORY_SHAPE`, read by `guardrails`, were the other two
until their mechanisms were removed on 2026-10-22.)
(`LUXE_EARLY_BAIL_MODE` used to be a third — re-read by `EarlyBailGuard` up
to three times per step. It moved here in 2026-09 as `early_bail_mode`.)
"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from typing import Any, Mapping

from luxe.agents.convergence import _DEFAULT_MAX_DELTA
from luxe.agents.guardrails import _TRUNCATED_TURN_MAX_RETRIES
from luxe.context import (
    CALIBRATION_MAX,
    CALIBRATION_MIN,
    CALIBRATION_UNMEASURED_RATIO,
)
from luxe.textfallback import strict_enabled as _text_fallback_strict

# LUXE_IDLE_NARROW=capped default budget (2026-11-19). From the wide arm of
# acceptance/idle_narrow_ab_2026_11: the runs wide recovered a report on had
# 2-6 refusal spares; replaying their event streams, a budget of 3 or less
# would still have ended 3-6 of them at the idle exit, 4 ends none.
_IDLE_REFUSAL_SPARES_DEFAULT = 4

#: LUXE_TEXT_FALLBACK=strict: nudges per run after a refused text call. 0 since
#: 2026-12-31: on a 4B model the nudge turned 1 of 7 refused quotations into an
#: executed call (scripts/quoted_call_probe.py), which is what strict is against.
_TEXT_FALLBACK_MAX_NUDGES = 0

#: Fallback compaction trigger; also the value any out-of-band override
#: silently degrades to (see `from_env`).
DEFAULT_TIERED_COMPACT_THRESHOLD = 0.75

#: Default policy for the score<LOW early-bail suppression branch (v1.10.4).
DEFAULT_BAND_RESPONSE = "breadth_probe_hybrid"

#: LUXE_EARLY_BAIL_MODE when unset.
DEFAULT_EARLY_BAIL_MODE = "default"


@dataclass(frozen=True)
class RunFlags:
    """One `run_agent` invocation's environment-derived configuration."""

    # Telemetry
    suppress_tool_log: bool = False

    # Intervention gates (all opt-in; see agents.sdd)
    write_pressure: bool = False
    early_bail: bool = False
    action_density_gate: bool = False
    convergence_gate: bool = False
    # v1.10.4 — band-response policy for the score<LOW suppression branch.
    # "silent"               = v1.10.3 behavior (blanket silent suppression)
    # "breadth_probe_hybrid" = v1.10.4 default (fire breadth_probe on the
    #                         first suppression AND on the Nth escalation
    #                         suppression where N=_BREADTH_PROBE_ESCALATION_COUNT;
    #                         silent on intervening suppressions)
    # The hybrid restores the v1.10.2-style first-event nudge that
    # sphinx-10435 needs, while keeping suppression silent enough on
    # subsequent events to avoid the v1.10.1 wasted-runway shape that
    # broke matplotlib-14623.
    early_bail_band_response: str = DEFAULT_BAND_RESPONSE
    # LUXE_EARLY_BAIL_MODE — which early_bail message variant fires
    # (default/no_abstain/soft_anchor/...). Raw string, unvalidated: an unknown
    # value selects the default message inside EarlyBailGuard, and the
    # `early_bail_fired` event reports it verbatim as `msg_variant`.
    # Read here once (2026-09) instead of by the guard on every step.
    early_bail_mode: str = DEFAULT_EARLY_BAIL_MODE

    # Treat a turn truncated at max_tokens with no tool call as recoverable
    # (nudge + continue) instead of terminal. DEFAULT-ON since 2026-08-10:
    # the A/B took maintain_suite 27/30 -> 30/30 with zero regressions.
    # Set to "0" to disable for ablation. See agents.sdd "Truncated-turn retry".
    truncated_turn_retry: bool = True

    # How many times that retry may fire in one run. Default 2 is the benched
    # value; each retry costs a full capped generation, so an interactive
    # session that wants a shorter leash lowers it rather than disabling the
    # mechanism. 0 = never fire (telemetry still records the truncation).
    truncated_turn_max_retries: int = _TRUNCATED_TURN_MAX_RETRIES

    # Treat a terminal turn with no tool call AND no text as recoverable
    # (nudge + continue) instead of a finished answer. DEFAULT-ON since
    # 2026-08-17: an empty completion was indistinguishable from a real one at
    # the loop's `if not tool_calls:` test, so a blank reply was recorded as a
    # clean turn. Set to "0" to disable for ablation. See agents.sdd
    # "Empty-completion retry".
    empty_turn_retry: bool = True

    # Calibrate context pressure against the server's own usage.prompt_tokens
    # instead of trusting the chars//4 estimate. DEFAULT-ON since 2026-08-11:
    # the estimate reads ~1.9x low on code + tool JSON, so compaction phases
    # fired at roughly double the context they name. Set to "0" to disable for
    # ablation. See agents.sdd "Server-truth context calibration".
    ctx_server_truth: bool = True

    # Damp the server-truth calibration when the prompt has outgrown the
    # sample the ratio was measured on. Opt-in: default OFF keeps the
    # benchmark path byte-identical until a maintain_suite run says
    # otherwise. See agents.sdd "Calibration extrapolation damping".
    # The ratio describes the PREVIOUS request; at step 1 that request is
    # system prompt + tool JSON (observed 1.79-2.64x) and the next one can be
    # 96% prose (1.21-1.27x in the same sessions), which is how a request at
    # ~65% of a 128K window reported 102.5% and was blamed on the endpoint.
    ctx_cal_damp: bool = False

    # Count the tool schemas in the estimate the server-truth ratio divides,
    # and charge them against the window. Default-ON 2026-10-20 after the
    # champion no-harm 10x3 (acceptance/ctx_cal_tools_2026_10); "0" restores
    # the messages-only estimate. See agents.sdd "Tool schemas in the calibration".
    ctx_cal_tools: bool = True

    # The ratio `damped_calibration` assumes for prompt material the live
    # calibration never saw. 1.2 is MEASURED (two recalibrations in one
    # markdown-heavy session, EVIDENCE.md finding 3) but it is still a free
    # parameter derived from one workload, so the promotion bench must be able
    # to sweep it without editing source — the C10 trap was a knob benched in a
    # form that could not move. Inert while `ctx_cal_damp` is off.
    ctx_cal_unmeasured_ratio: float = CALIBRATION_UNMEASURED_RATIO

    # Bound a SINGLE tool result at the moment it is appended to `messages`,
    # so one oversized `bash`/`grep`/MCP payload cannot blow the window past
    # anything compaction is allowed to touch. Opt-in: default OFF keeps the
    # benchmark path byte-identical until a maintain_suite run says
    # otherwise. See agents.sdd "Single tool-result clamp".
    tool_result_clamp: bool = False

    # Hand the model's own reasoning back on its assistant messages
    # (`reasoning_content`), as the Qwen3.6 template expects within an agent
    # turn. Opt-in: default OFF keeps the benchmark path byte-identical.
    # Benched 2026-10-15 and NOT promoted (-28% wall but it changes the
    # trajectory, 29/30; acceptance/cache_ab_2026_10). See agents.sdd
    # "Prefix-cache accounting + the two cache experiments".
    reasoning_roundtrip: bool = False

    # Narrow idle test for the post-write idle exit (2026-11-03, opt-in until
    # benched; acceptance/idle_narrow_ab_2026_11). Legacy counts a call idle
    # when it returned no bytes OR any error, which ends real verification
    # (a silent `python -c` compile, `npx eslint` exiting 2 with output).
    # Narrow: only a call that returned nothing AND failed without running
    # (a refusal, unknown tool, timeout, exit 126/127) is idle; repeats are
    # still idle through the dedup short-circuit. agents.sdd "Narrow idle".
    idle_narrow: bool = False
    # LUXE_IDLE_NARROW=wide (slice probe, 2026-11-03): refusals are spared
    # too, so only the dedup short-circuit (an identical repeat) is idle.
    idle_narrow_wide: bool = False
    # LUXE_IDLE_NARROW=capped (opt-in, being A/B'd in
    # acceptance/idle_capped_ab_2026_11): narrow, plus refusals are spared
    # until a per-run budget of LUXE_IDLE_REFUSAL_SPARES (default
    # _IDLE_REFUSAL_SPARES_DEFAULT) is spent; after that a refusal counts
    # idle again. Wide fixed the empty reports at +18% wall; the cap keeps
    # the recovery while bounding a run that keeps getting refused.
    idle_narrow_capped: bool = False
    idle_refusal_spares: int = _IDLE_REFUSAL_SPARES_DEFAULT


    # Cache-friendly compaction: phase 1 batches its truncations and never
    # re-truncates an already-truncated result, so the server's prefix cache
    # is invalidated less often. Default ON since 2026-10-15 (A/B on the 128 GB host: 30/30,
    # fires 66->27, prefill -16%, inert where compaction never fires —
    # acceptance/cache_ab_2026_10/REPORT.md). `LUXE_COMPACT_CACHE_FRIENDLY=0`
    # restores the legacy re-truncating phase 1. See agents.sdd.
    compact_cache_friendly: bool = True

    # Context compaction (default ON since 2026-05-28). The n=75 rep-1+rep-2
    # validation at phase_thresholds=(0.50, 0.85, 0.95) confirmed: resolve
    # rate equivalent to no-compaction baseline (within substrate noise band
    # ±2.8 at n=75), 42-56% wall savings, 2 protected wrong_target instances
    # healed (matplotlib-25775, pylint-6528). LUXE_TIERED_COMPACT=0 disables
    # for ablation. LUXE_TIERED_COMPACT_THRESHOLD overrides the default
    # trigger for stress-testing; LUXE_TIERED_COMPACT_PHASE_THRESHOLDS
    # ("p1,p2,p3") beats it when valid, mirroring forge's
    # TieredCompact.phase_thresholds; None = TieredCompact's own defaults.
    tiered_compact: bool = True
    tiered_compact_threshold: float = DEFAULT_TIERED_COMPACT_THRESHOLD
    tiered_compact_phase_thresholds: tuple[float, float, float] | None = None

    # v1.11 adaptive policy substrate. The write_pressure/early_bail biases
    # are pinned at 0.0 and the soft_anchor consumer was reverted, so in
    # practice it is observability (the adaptive_state event) — agents.sdd
    # "Stage 3 / v1.11". Disable-equivalence: off means zero adaptive_state
    # events and zero new state. The two per-signal ablation toggles default
    # ON; adaptive_max_delta is the agents.sdd-pinned slew-rate limit (0.3).
    adaptive_policy: bool = False
    adaptive_no_write: bool = True
    adaptive_score_trend: bool = True
    adaptive_max_delta: float = _DEFAULT_MAX_DELTA

    # LUXE_SAVE_MESSAGES (opt-in, exact "1"; 2026-11-19). Write-only
    # recording: at run end `run_agent` saves the final message list to
    # `<run_dir>/messages*.jsonl.gz` so a bench failure can be read with its
    # tool observations and prose. Never touches a request, a message,
    # dispatch or control flow; off = no file, byte-identical run. The bench
    # runners export it by default (`--no-save-messages` opts out).
    save_messages: bool = False

    # LUXE_FAILED_OUTPUT (opt-in, exact "1"; 2026-11-19, being A/B'd in
    # acceptance/failed_output_ab_2026_11). A tool that returns BOTH an error
    # and output (bash on a non-zero exit: `exit code N` + the test/build
    # output) has always reached the model as the bare error line, because
    # `_dispatch_one` sends `error or result`. On: the tool message is
    # `error + "\n" + result`, through the same redaction + clamp. Off =
    # byte-identical (golden snapshots unchanged).
    failed_output: bool = False

    # LUXE_TOOLCALL_QUOTE_GUARD (opt-in, exact "1"; 2026-12-31; probed
    # 2027-01-01 and not promoted, acceptance/quoted_call_probe_2027_01). A
    # tool result that holds literal tool-call markup is a call waiting to be
    # quoted: the server's parser or the text fallback runs the quotation. On:
    # `luxe.quoteguard.neutralise` breaks such markers in every tool result,
    # right after the secret redaction (and in chat's /attach block). Off =
    # byte-identical (golden snapshots unchanged).
    toolcall_quote_guard: bool = False

    # LUXE_TEXT_FALLBACK (opt-in, exact "strict"; 2026-12-31, unbenched). On: a
    # call is recovered from reply TEXT only when the reply is nothing but that
    # call; a refused one is recorded and is then the answer. Opt-in nudge, at
    # most `text_fallback_max_nudges` per run (default 0 = never). `Backend.chat` reads the
    # same switch through `luxe.textfallback`. A word, not a bool: the other
    # mode has a name ("legacy"). Off = byte-identical (goldens unchanged).
    text_fallback: str = "legacy"
    text_fallback_max_nudges: int = _TEXT_FALLBACK_MAX_NUDGES

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "RunFlags":
        """Read the switches. `env` defaults to `os.environ`.

        Every malformed value degrades SILENTLY to the documented default —
        a benchmark run must not die because a sweep script exported
        `LUXE_TIERED_COMPACT_THRESHOLD=high`.
        """
        e = os.environ if env is None else env

        # --- compaction thresholds: two knobs, the tuple wins when valid ---
        # Out-of-band (<=0 or >=1) or unparseable falls back to the default.
        try:
            threshold = float(e.get("LUXE_TIERED_COMPACT_THRESHOLD", "0.75"))
            if not (0.0 < threshold < 1.0):
                threshold = DEFAULT_TIERED_COMPACT_THRESHOLD
        except ValueError:
            threshold = DEFAULT_TIERED_COMPACT_THRESHOLD

        # Comma-separated "p1,p2,p3". Wrong arity or an out-of-band member
        # leaves it None, i.e. TieredCompact's own defaults apply.
        phase_thresholds: tuple[float, float, float] | None = None
        phase_raw = e.get("LUXE_TIERED_COMPACT_PHASE_THRESHOLDS", "")
        if phase_raw:
            try:
                parts = [float(x.strip()) for x in phase_raw.split(",")]
                if len(parts) == 3 and all(0.0 < p < 1.0 for p in parts):
                    phase_thresholds = (parts[0], parts[1], parts[2])
            except ValueError:
                pass

        # Retry bound: a non-negative int, anything else degrades silently to
        # the benched default (same contract as every other knob here).
        try:
            max_tt_retries = int(e.get("LUXE_TRUNCATED_TURN_MAX_RETRIES", ""))
            if max_tt_retries < 0:
                max_tt_retries = _TRUNCATED_TURN_MAX_RETRIES
        except ValueError:
            max_tt_retries = _TRUNCATED_TURN_MAX_RETRIES

        # Nudge bound for LUXE_TEXT_FALLBACK=strict: same grammar.
        try:
            max_tf_nudges = int(e.get("LUXE_TEXT_FALLBACK_MAX_NUDGES", ""))
            if max_tf_nudges < 0:
                max_tf_nudges = _TEXT_FALLBACK_MAX_NUDGES
        except ValueError:
            max_tf_nudges = _TEXT_FALLBACK_MAX_NUDGES

        # Refusal-spare budget for LUXE_IDLE_NARROW=capped: a non-negative
        # int, anything else degrades silently to the default.
        try:
            refusal_spares = int(e.get("LUXE_IDLE_REFUSAL_SPARES", ""))
            if refusal_spares < 0:
                refusal_spares = _IDLE_REFUSAL_SPARES_DEFAULT
        except ValueError:
            refusal_spares = _IDLE_REFUSAL_SPARES_DEFAULT

        # Unmeasured-material ratio: same grammar and same silent degradation
        # as LUXE_TIERED_COMPACT_THRESHOLD above. Out of the pinned
        # [CALIBRATION_MIN, CALIBRATION_MAX] band or unparseable falls back to
        # the measured default, so a sweep script exporting junk costs a
        # default arm rather than a crashed run.
        try:
            unmeasured = float(e.get("LUXE_CTX_CAL_UNMEASURED_RATIO", ""))
            if not (CALIBRATION_MIN <= unmeasured <= CALIBRATION_MAX):
                unmeasured = CALIBRATION_UNMEASURED_RATIO
        except ValueError:
            unmeasured = CALIBRATION_UNMEASURED_RATIO

        # Empty string means "unset" here, not "zero" — hence the `or`.
        try:
            max_delta = float(
                e.get("LUXE_ADAPTIVE_MAX_INTENSITY_DELTA_PER_STEP", "")
                or _DEFAULT_MAX_DELTA
            )
        except ValueError:
            max_delta = _DEFAULT_MAX_DELTA

        return cls(
            suppress_tool_log=e.get("LUXE_SUPPRESS_TOOL_LOG") == "1",
            write_pressure=e.get("LUXE_WRITE_PRESSURE") == "1",
            early_bail=e.get("LUXE_EARLY_BAIL") == "1",
            action_density_gate=e.get("LUXE_ACTION_DENSITY_GATE") == "1",
            convergence_gate=e.get("LUXE_CONVERGENCE_GATE") == "1",
            # Default ON: only the exact string "0" disables it.
            truncated_turn_retry=(
                e.get("LUXE_TRUNCATED_TURN_RETRY", "1") != "0"
            ),
            truncated_turn_max_retries=max_tt_retries,
            # Default ON: only the exact string "0" disables it.
            empty_turn_retry=e.get("LUXE_EMPTY_TURN_RETRY", "1") != "0",
            # Default ON: only the exact string "0" disables it.
            ctx_server_truth=e.get("LUXE_CTX_SERVER_TRUTH", "1") != "0",
            # Opt-in: only the exact string "1" enables it.
            ctx_cal_damp=e.get("LUXE_CTX_CAL_DAMP") == "1",
            # Default ON: only the exact string "0" disables it.
            ctx_cal_tools=e.get("LUXE_CTX_CAL_TOOLS", "1") != "0",
            ctx_cal_unmeasured_ratio=unmeasured,
            # Opt-in: only the exact string "1" enables it.
            tool_result_clamp=e.get("LUXE_TOOL_RESULT_CLAMP") == "1",
            # Opt-in: only the exact string "1" enables it.
            reasoning_roundtrip=e.get("LUXE_REASONING_ROUNDTRIP") == "1",
            # Opt-in: only the exact string "1" enables it.
            idle_narrow=e.get("LUXE_IDLE_NARROW") in ("1", "wide", "capped"),
            idle_narrow_wide=e.get("LUXE_IDLE_NARROW") == "wide",
            idle_narrow_capped=e.get("LUXE_IDLE_NARROW") == "capped",
            idle_refusal_spares=refusal_spares,
            # Default ON: only the exact string "0" disables it.
            compact_cache_friendly=(
                e.get("LUXE_COMPACT_CACHE_FRIENDLY", "1") != "0"
            ),
            early_bail_band_response=e.get("LUXE_EARLY_BAIL_BAND_RESPONSE",
                                           DEFAULT_BAND_RESPONSE),
            # Same `get(name, default)` the guard used: exported-but-empty is
            # "" (-> default message), not the default string.
            early_bail_mode=e.get("LUXE_EARLY_BAIL_MODE",
                                  DEFAULT_EARLY_BAIL_MODE),
            # Default ON: only the exact string "0" disables it.
            tiered_compact=e.get("LUXE_TIERED_COMPACT", "1") != "0",
            tiered_compact_threshold=threshold,
            tiered_compact_phase_thresholds=phase_thresholds,
            adaptive_policy=e.get("LUXE_ADAPTIVE_POLICY") == "1",
            # Per-signal ablations: ON unless explicitly set to something
            # other than "1" (so `=0` disables, unset keeps them on).
            adaptive_no_write=e.get("LUXE_ADAPTIVE_NO_WRITE", "1") == "1",
            adaptive_score_trend=e.get("LUXE_ADAPTIVE_SCORE_TREND", "1") == "1",
            adaptive_max_delta=max_delta,
            # Opt-in: only the exact string "1" enables it.
            save_messages=e.get("LUXE_SAVE_MESSAGES") == "1",
            # Opt-in: only the exact string "1" enables it.
            failed_output=e.get("LUXE_FAILED_OUTPUT") == "1",
            # Opt-in: only the exact string "1" enables it.
            toolcall_quote_guard=e.get("LUXE_TOOLCALL_QUOTE_GUARD") == "1",
            # Opt-in: only the exact string "strict" enables it. The predicate
            # of LUXE_TEXT_FALLBACK is shared with `Backend.chat`.
            text_fallback="strict" if _text_fallback_strict(e) else "legacy",
            text_fallback_max_nudges=max_tf_nudges,
        )

    def for_role(self, role_cfg: Any,
                 env: Mapping[str, str] | None = None) -> "RunFlags":
        """These switches plus the opt-ins `role_cfg` asks for.

        The host manifest sets them for a model that was benched with them
        (chat only). A role that asks for nothing returns `self`, so the
        benchmark path is unchanged. The env var set to exactly "0" wins, for
        ablation.
        """
        e: Mapping[str, str] = os.environ if env is None else env
        on = {name: True for name, var in (
                  ("reasoning_roundtrip", "LUXE_REASONING_ROUNDTRIP"),
                  ("failed_output", "LUXE_FAILED_OUTPUT"))
              if getattr(role_cfg, name, False) is True and e.get(var) != "0"}
        return replace(self, **on) if on else self
