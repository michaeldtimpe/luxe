"""`RunFlags.from_env` must read exactly what `run_agent`'s preamble read.

Sixteen `os.environ.get(...)` calls with sixteen different default and
fallback conventions moved into one dataclass on 2026-08-04. These tests are
the field-by-field proof that nothing shifted: an unset environment gives the
documented defaults, "1"/"0" mean what they meant per variable, and every
malformed value degrades silently to the same value it degraded to before.

Malformed input matters more than it looks: these are read on the benchmark
path, and a sweep script exporting `LUXE_TIERED_COMPACT_THRESHOLD=high` must
cost a default, not a crashed run.
"""

from __future__ import annotations

import pytest

from luxe.agents.convergence import _DEFAULT_MAX_DELTA
from luxe.agents.flags import (
    DEFAULT_BAND_RESPONSE,
    DEFAULT_TIERED_COMPACT_THRESHOLD,
    RunFlags,
)
from luxe.agents.guardrails import _TRUNCATED_TURN_MAX_RETRIES
from luxe.context import (
    CALIBRATION_MAX,
    CALIBRATION_MIN,
    CALIBRATION_UNMEASURED_RATIO,
)


def test_empty_environment_gives_the_documented_defaults():
    f = RunFlags.from_env({})
    assert f.suppress_tool_log is False
    assert f.write_pressure is False
    assert f.early_bail is False
    assert f.action_density_gate is False
    assert f.convergence_gate is False
    assert f.ctx_cal_damp is False                        # opt-in 2026-08-24
    assert f.ctx_cal_unmeasured_ratio == CALIBRATION_UNMEASURED_RATIO
    assert f.tool_result_clamp is False                   # opt-in 2026-08-24
    assert f.adaptive_policy is False
    # The three that are NOT off-by-default:
    assert f.tiered_compact is True                       # default-ON 2026-05-28
    assert f.truncated_turn_retry is True                 # default-ON 2026-08-10
    assert f.ctx_server_truth is True                     # default-ON 2026-08-11
    assert f.empty_turn_retry is True                     # default-ON 2026-08-17
    assert f.ctx_cal_tools is True                        # default-ON 2026-10-20
    assert f.adaptive_no_write is True
    assert f.adaptive_score_trend is True
    assert f.truncated_turn_max_retries == _TRUNCATED_TURN_MAX_RETRIES
    assert f.tiered_compact_threshold == DEFAULT_TIERED_COMPACT_THRESHOLD
    assert f.tiered_compact_phase_thresholds is None
    assert f.adaptive_max_delta == _DEFAULT_MAX_DELTA
    assert f.early_bail_band_response == DEFAULT_BAND_RESPONSE


def test_from_env_defaults_to_the_process_environment(monkeypatch):
    monkeypatch.setenv("LUXE_EARLY_BAIL", "1")
    assert RunFlags.from_env().early_bail is True


def test_for_role_adds_only_what_the_role_asks_for():
    from luxe.config import RoleConfig

    base = RunFlags.from_env({})
    assert base.for_role(RoleConfig(model_key="m"), {}) is base   # bench path
    role = RoleConfig(model_key="m", reasoning_roundtrip=True, failed_output=True)
    on = base.for_role(role, {})
    assert on.reasoning_roundtrip and on.failed_output
    assert not base.reasoning_roundtrip
    off = base.for_role(role, {"LUXE_REASONING_ROUNDTRIP": "0",
                               "LUXE_FAILED_OUTPUT": "0"})
    assert off == base


def test_the_record_is_frozen():
    with pytest.raises(Exception):
        RunFlags.from_env({}).early_bail = True          # type: ignore[misc]


# --- opt-in switches: only the exact string "1" turns them on ---------------

OPT_IN = [
    ("LUXE_SUPPRESS_TOOL_LOG", "suppress_tool_log"),
    ("LUXE_WRITE_PRESSURE", "write_pressure"),
    ("LUXE_EARLY_BAIL", "early_bail"),
    ("LUXE_ACTION_DENSITY_GATE", "action_density_gate"),
    ("LUXE_CONVERGENCE_GATE", "convergence_gate"),
    ("LUXE_ADAPTIVE_POLICY", "adaptive_policy"),
    # 2026-08-24 (acceptance/chat_bigread_2026_08_24). Both deliberately take
    # the opt-IN grammar, not the default-ON one: neither has a maintain_suite
    # arm yet, so the benchmark path must be byte-identical until one exists.
    ("LUXE_CTX_CAL_DAMP", "ctx_cal_damp"),
    ("LUXE_TOOL_RESULT_CLAMP", "tool_result_clamp"),
    ("LUXE_SAVE_MESSAGES", "save_messages"),
    ("LUXE_TOOLCALL_QUOTE_GUARD", "toolcall_quote_guard"),
]


@pytest.mark.parametrize("var,field", OPT_IN)
@pytest.mark.parametrize("value,expected", [
    ("1", True), ("0", False), ("", False), ("true", False),
    ("yes", False), ("2", False), (" 1", False), ("01", False),
    ("1 ", False), ("TRUE", False), ("on", False),
])
def test_opt_in_switches_require_exactly_one(var, field, value, expected):
    assert getattr(RunFlags.from_env({var: value}), field) is expected


# --- default-ON switches: the disabling spelling differs per variable -------

@pytest.mark.parametrize("value,expected", [
    ("0", False),          # the ONLY disabling value
    ("1", True), ("", True), ("no", True), ("false", True),
])
def test_tiered_compact_is_on_unless_it_is_exactly_zero(value, expected):
    assert RunFlags.from_env({"LUXE_TIERED_COMPACT": value}).tiered_compact is expected


@pytest.mark.parametrize("value,expected", [
    ("0", False),          # the ONLY disabling value
    ("1", True), ("", True), ("no", True), ("false", True),
])
def test_truncated_turn_retry_is_on_unless_it_is_exactly_zero(value, expected):
    # Promoted to default-ON 2026-08-10 after the maintain_suite A/B; it now
    # follows the tiered_compact spelling, NOT the opt-in "only 1" spelling.
    got = RunFlags.from_env({"LUXE_TRUNCATED_TURN_RETRY": value})
    assert got.truncated_turn_retry is expected


@pytest.mark.parametrize("value,expected", [
    ("0", False),          # the ONLY disabling value
    ("1", True), ("", True), ("no", True), ("false", True),
])
def test_ctx_server_truth_is_on_unless_it_is_exactly_zero(value, expected):
    # Default-ON 2026-08-11: the chars//4 estimate reads ~1.9x low on code +
    # tool JSON, so compaction fired at roughly double the context it named.
    got = RunFlags.from_env({"LUXE_CTX_SERVER_TRUTH": value})
    assert got.ctx_server_truth is expected


@pytest.mark.parametrize("value,expected", [
    ("0", False),          # the ONLY disabling value
    ("1", True), ("", True), ("no", True), ("false", True),
])
def test_ctx_cal_tools_is_on_unless_it_is_exactly_zero(value, expected):
    # Default-ON 2026-10-20 (acceptance/ctx_cal_tools_2026_10): the tool
    # schemas are real prompt the messages-only estimate never saw.
    got = RunFlags.from_env({"LUXE_CTX_CAL_TOOLS": value})
    assert got.ctx_cal_tools is expected


@pytest.mark.parametrize("value,expected", [
    ("0", 0),                                  # never fire, telemetry intact
    ("1", 1),
    ("5", 5),
    (" 3 ", 3),                                # int() tolerates surrounding ws
    # Everything malformed degrades SILENTLY to the benched default — a sweep
    # script exporting junk must not change how many retries a run gets.
    ("", _TRUNCATED_TURN_MAX_RETRIES),
    ("-1", _TRUNCATED_TURN_MAX_RETRIES),
    ("two", _TRUNCATED_TURN_MAX_RETRIES),
    ("1.5", _TRUNCATED_TURN_MAX_RETRIES),
])
def test_truncated_turn_max_retries_parsing(value, expected):
    got = RunFlags.from_env({"LUXE_TRUNCATED_TURN_MAX_RETRIES": value})
    assert got.truncated_turn_max_retries == expected


@pytest.mark.parametrize("value,expected", [
    ("strict", "strict"), ("", "legacy"), ("1", "legacy"),
    ("Strict", "legacy"), ("strict ", "legacy"), ("legacy", "legacy")])
def test_text_fallback_takes_only_the_exact_word(value, expected):
    assert RunFlags.from_env({"LUXE_TEXT_FALLBACK": value}).text_fallback == expected
    assert RunFlags().text_fallback == RunFlags.from_env({}).text_fallback == "legacy"


@pytest.mark.parametrize("value,expected", [
    ("0", 0), ("1", 1), ("4", 4), ("", 0), ("-1", 0), ("two", 0), ("1.5", 0)])
def test_text_fallback_max_nudges_parsing(value, expected):
    got = RunFlags.from_env({"LUXE_TEXT_FALLBACK_MAX_NUDGES": value})
    assert got.text_fallback_max_nudges == expected
    assert RunFlags().text_fallback_max_nudges == 0


def test_the_retry_bound_is_independent_of_the_on_off_switch():
    """Lowering the bound is not the same as ablating the mechanism: the
    switch stays on, so `terminal_turn_truncated` still records
    retry_enabled=True and the two states stay distinguishable in the data."""
    got = RunFlags.from_env({"LUXE_TRUNCATED_TURN_MAX_RETRIES": "0"})
    assert got.truncated_turn_retry is True
    assert got.truncated_turn_max_retries == 0


@pytest.mark.parametrize("field,var", [
    ("adaptive_no_write", "LUXE_ADAPTIVE_NO_WRITE"),
    ("adaptive_score_trend", "LUXE_ADAPTIVE_SCORE_TREND"),
])
@pytest.mark.parametrize("value,expected", [
    ("1", True),
    ("0", False), ("", False), ("true", False),   # anything but "1" disables
])
def test_adaptive_per_signal_ablations_require_one_to_stay_on(field, var,
                                                              value, expected):
    """Note the asymmetry with LUXE_TIERED_COMPACT above, which only "0"
    disables. Both are preserved exactly as they were."""
    assert getattr(RunFlags.from_env({var: value}), field) is expected


# --- compaction thresholds --------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    ("0.5", 0.5),
    ("0.99", 0.99),
    ("0.75", 0.75),
    # out of band → default
    ("0", DEFAULT_TIERED_COMPACT_THRESHOLD),
    ("1", DEFAULT_TIERED_COMPACT_THRESHOLD),
    ("1.5", DEFAULT_TIERED_COMPACT_THRESHOLD),
    ("-0.5", DEFAULT_TIERED_COMPACT_THRESHOLD),
    # malformed → default, never an exception
    ("high", DEFAULT_TIERED_COMPACT_THRESHOLD),
    ("", DEFAULT_TIERED_COMPACT_THRESHOLD),
    ("0.5,0.6", DEFAULT_TIERED_COMPACT_THRESHOLD),
])
def test_compact_threshold_parsing(value, expected):
    got = RunFlags.from_env({"LUXE_TIERED_COMPACT_THRESHOLD": value})
    assert got.tiered_compact_threshold == expected


@pytest.mark.parametrize("value,expected", [
    ("0.50,0.85,0.95", (0.50, 0.85, 0.95)),
    (" 0.5 , 0.6 , 0.7 ", (0.5, 0.6, 0.7)),        # members are stripped
    # wrong arity → None (TieredCompact's own defaults apply)
    ("0.5,0.6", None),
    ("0.5,0.6,0.7,0.8", None),
    ("0.5", None),
    # an out-of-band member invalidates the whole tuple
    ("0.5,0.6,1.0", None),
    ("0.0,0.6,0.9", None),
    # malformed / absent
    ("a,b,c", None),
    ("", None),
])
def test_phase_threshold_parsing(value, expected):
    got = RunFlags.from_env({"LUXE_TIERED_COMPACT_PHASE_THRESHOLDS": value})
    assert got.tiered_compact_phase_thresholds == expected


def test_phase_thresholds_are_independent_of_the_single_knob():
    """Both may be set; the loop prefers the tuple. from_env just reports
    both, exactly as the two separate parse blocks did."""
    got = RunFlags.from_env({
        "LUXE_TIERED_COMPACT_THRESHOLD": "0.4",
        "LUXE_TIERED_COMPACT_PHASE_THRESHOLDS": "0.5,0.6,0.7",
    })
    assert got.tiered_compact_threshold == 0.4
    assert got.tiered_compact_phase_thresholds == (0.5, 0.6, 0.7)


# --- slew-rate limit --------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    ("0.5", 0.5),
    ("0", 0.0),                       # explicit zero IS honoured
    ("2", 2.0),                       # not range-checked, unlike the others
    ("-1", -1.0),
    ("", _DEFAULT_MAX_DELTA),         # empty means unset, not zero
    ("wide", _DEFAULT_MAX_DELTA),     # malformed → default
])
def test_adaptive_max_delta_parsing(value, expected):
    got = RunFlags.from_env(
        {"LUXE_ADAPTIVE_MAX_INTENSITY_DELTA_PER_STEP": value})
    assert got.adaptive_max_delta == expected


# --- band response is a free-form string, not a flag ------------------------

@pytest.mark.parametrize("value", ["silent", "breadth_probe_hybrid", "nonsense"])
def test_band_response_passes_through_unvalidated(value):
    """Unrecognised values are the loop's problem, not from_env's — matching
    the bare `os.environ.get(..., "breadth_probe_hybrid")` it replaced."""
    assert RunFlags.from_env(
        {"LUXE_EARLY_BAIL_BAND_RESPONSE": value}).early_bail_band_response == value


def test_band_response_empty_string_is_not_the_default():
    """`os.environ.get(name, default)` returns "" for an exported-but-empty
    variable. Preserved, quirk and all."""
    assert RunFlags.from_env({"LUXE_EARLY_BAIL_BAND_RESPONSE": ""}
                             ).early_bail_band_response == ""


# --- early_bail mode: moved out of EarlyBailGuard's per-step env reads -------

def test_early_bail_mode_defaults_to_default():
    assert RunFlags.from_env({}).early_bail_mode == "default"


@pytest.mark.parametrize("value", [
    "default", "no_abstain", "soft_anchor", "commit_imperative",
    "breadth_probe", "nonsense", "",
])
def test_early_bail_mode_passes_through_verbatim(value):
    """Same `os.environ.get("LUXE_EARLY_BAIL_MODE", "default")` the guard
    used to call every step: unvalidated (an unknown value selects the
    default message in the guard and is reported verbatim as
    `msg_variant`), and exported-but-empty stays ""."""
    assert RunFlags.from_env(
        {"LUXE_EARLY_BAIL_MODE": value}).early_bail_mode == value


def test_early_bail_guard_no_longer_reads_the_environment():
    """EarlyBailGuard takes the mode as a parameter. Since the 2026-10-22
    removal of LUXE_EARLY_BAIL_TRAJECTORY_SHAPE, guardrails reads no
    environment at all."""
    import inspect

    from luxe.agents import guardrails

    src = inspect.getsource(guardrails)
    assert "LUXE_EARLY_BAIL_MODE\")" not in src
    assert 'environ.get("LUXE_EARLY_BAIL_MODE"' not in src
    assert "environ.get(" not in src
    assert "import os" not in src


# --- the loop actually uses it ---------------------------------------------

def test_run_agent_reads_its_switches_through_run_flags(monkeypatch):
    """Guards against a stray `os.environ.get` creeping back into the loop's
    preamble: patch RunFlags.from_env and the loop must obey the patch."""
    from luxe.agents import loop as loop_mod

    seen: list[bool] = []
    real = RunFlags.from_env

    def _spy(env=None):
        flags = real({"LUXE_TIERED_COMPACT": "0"})
        seen.append(flags.tiered_compact)
        return flags

    monkeypatch.setattr(loop_mod.RunFlags, "from_env", staticmethod(_spy))

    class _Backend:
        def chat(self, *a, **k):
            from luxe.backend import ChatResponse
            return ChatResponse(content="done", tool_calls=[])

    from luxe.config import RoleConfig

    role = RoleConfig(model_key="test", num_ctx=4096, max_steps=1,
                      max_tokens_per_turn=2048, temperature=0.0)
    loop_mod.run_agent(_Backend(), role, system_prompt="s", task_prompt="t",
                       tool_defs=[], tool_fns={})
    assert seen == [False]


def test_loop_module_has_no_direct_environ_reads():
    """The whole point of the extraction. No function in the loop module may
    reach into os.environ — new switches go through RunFlags. Scanned over
    the WHOLE module (2026-10-22), not just `run_agent`'s own source, so a
    helper split out of the loop body cannot escape it. The one sanctioned
    module-level read is `LUXE_TOKEN_LOG_INTERVAL` (agents.sdd)."""
    import ast
    import inspect

    from luxe.agents import loop as loop_mod

    tree = ast.parse(inspect.getsource(loop_mod))
    in_functions = [
        f"{fn.name}:{node.lineno}"
        for fn in ast.walk(tree)
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        for node in ast.walk(fn)
        if isinstance(node, ast.Attribute) and node.attr == "environ"
    ]
    assert not in_functions, (
        f"loop.py reads os.environ inside {in_functions} — add the switch "
        "to luxe/agents/flags.py instead."
    )
    reads = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "environ"
    ]
    names = [r.args[0].value for r in reads if isinstance(r.args[0], ast.Constant)]
    assert names == ["LUXE_TOKEN_LOG_INTERVAL"] and len(reads) == len([
        n for n in ast.walk(tree)
        if isinstance(n, ast.Attribute) and n.attr == "environ"
    ]), "loop.py gained a module-level os.environ read"


@pytest.mark.parametrize("value,expected", [
    ("0", False),          # the ONLY disabling value
    ("1", True), ("", True), ("no", True), ("false", True),
])
def test_empty_turn_retry_is_on_unless_it_is_exactly_zero(value, expected):
    # Default-ON from the day it shipped (2026-08-17): a blank reply recorded
    # as a finished turn is a wrong measurement, not a tuning preference. It
    # follows the tiered_compact spelling like the other default-ON switches.
    got = RunFlags.from_env({"LUXE_EMPTY_TURN_RETRY": value})
    assert got.empty_turn_retry is expected


# --- unmeasured-material ratio (LUXE_CTX_CAL_UNMEASURED_RATIO, 2026-08-24) --
#
# `damped_calibration`'s 1.2 is MEASURED, but from one markdown-heavy session.
# The promotion bench has to sweep it, and a knob benched in a form that cannot
# move is the C10 trap (lessons.md 2026-08-11). Same grammar and same silent
# degradation as LUXE_TIERED_COMPACT_THRESHOLD.

@pytest.mark.parametrize("value,expected", [
    # the arms the promotion gate names
    ("1.0", 1.0),
    ("1.2", 1.2),
    ("1.6", 1.6),
    ("2.4", 2.4),
    # the pinned band's own edges are legal
    (str(CALIBRATION_MIN), CALIBRATION_MIN),
    (str(CALIBRATION_MAX), CALIBRATION_MAX),
    # outside [CALIBRATION_MIN, CALIBRATION_MAX] -> the measured default
    ("0.4", CALIBRATION_UNMEASURED_RATIO),
    ("9", CALIBRATION_UNMEASURED_RATIO),
    ("0", CALIBRATION_UNMEASURED_RATIO),
    ("-1.2", CALIBRATION_UNMEASURED_RATIO),
    # malformed -> default, never an exception
    ("high", CALIBRATION_UNMEASURED_RATIO),
    ("", CALIBRATION_UNMEASURED_RATIO),
    ("1.2,1.6", CALIBRATION_UNMEASURED_RATIO),
])
def test_unmeasured_ratio_parsing(value, expected):
    got = RunFlags.from_env({"LUXE_CTX_CAL_UNMEASURED_RATIO": value})
    assert got.ctx_cal_unmeasured_ratio == expected


def test_the_ratio_is_independent_of_the_damping_switch():
    """Setting the sweep value must not turn the lever on: an arm that exports
    a ratio without exporting LUXE_CTX_CAL_DAMP=1 is a DEFAULT arm, and the
    bench matrix has to be able to say so."""
    got = RunFlags.from_env({"LUXE_CTX_CAL_UNMEASURED_RATIO": "1.6"})
    assert got.ctx_cal_damp is False
    assert got.ctx_cal_unmeasured_ratio == 1.6
