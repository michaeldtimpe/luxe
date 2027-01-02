"""Chat conversation state + context assembly.

`ChatSession` accumulates `(user, assistant)` turns and builds, for each new
turn, the tagged `extra_context` block passed to `run_single`. The assembly
encodes the documented precedence (chat.sdd):

    current user turn  >  system_constraints  >  project memory  >  conversation summary

Structurally: `Goal:` (in run_single) carries the current message at the TOP;
`extra_context` then carries `<system_constraints>` (if any), `<project_memory>`,
`<conversation_history>`, and a trailing `<current_request>` echo so the model's
LAST-seen text is the ask, not a fact dump.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field

from luxe import ephemeral, quoteguard
from luxe.agents.flags import RunFlags
from luxe.agents.prompts import (
    GIT_WORKFLOW_HINT,
    GUEST_CHAT_HINT,
    MCP_ALL_HINT,
    MCP_ONLY_NO_TOOLS_HINT,
    MCP_ONLY_TERSE_HINT,
    NO_PROJECT_CHAT_HINT,
    NO_TOOLS_MODEL_HINT,
    PLANEPROXY_HINT,
    READ_ONLY_CHAT_HINT,
    TERSE_HINT,
    WEB_OWNER_CHAT_HINT,
    session_guide as render_session_guide,
)
from luxe.chat import agents_md, mcptools, posture
from luxe.chat.summarize import SUMMARIZER_VERSION, fold_history, user_budget_for
from luxe.chat.undostore import MemoryUndoStore, Uncovered, UndoStore
from luxe.memory import project as project_mem
from luxe.memory.session import session_dir
from luxe.tools.fs import get_repo_root

# Context-window sizes for `/ctx` and its slider (chat-only). The window applied
# each turn is clamped to the model's ceiling (`SlotManager.ctx_ceiling`): 256K
# or less for local weights unless the host's manifest says more for that model
# (`big`'s Glimmer: 1M), the catalog's own figure for a hosted model. From 128K
# the steps are 128K apart. 32K = the shipped default (configs/chat.yaml).
CTX_TIERS: dict[str, int] = {
    "32K": 32768,
    "64K": 65536,
    "128K": 131072,
    "256K": 262144,
    "384K": 393216,
    "512K": 524288,
    "640K": 655360,
    "768K": 786432,
    "896K": 917504,
    "1M": 1048576,
}

#: The names used before 2026-12-19. Not offered anywhere; still resolved
#: because fleet wrapper scripts pass them to `--ctx`.
_OLD_CTX_NAMES = {"small": 8192, "medium": 32768, "large": 65536,
                  "xlarge": 131072, "huge": 262144}


def resolve_ctx(text: str) -> int | None:
    """A `/ctx` or `--ctx` argument as tokens: a ladder size (`256K`), an
    absolute size (`500k`, `300000`), or None."""
    t = (text or "").strip().lower()
    for name, n in CTX_TIERS.items():
        if t == name.lower():
            return n
    return _OLD_CTX_NAMES.get(t) or parse_ctx_size(t)


def ctx_step_fits(n: int, ceiling: int) -> bool:
    """Whether a ladder size is selectable under `ceiling`. Catalogs quote
    decimal sizes (a "1M" model is often 1,000,000), so a step within 10% of
    the ceiling counts; the per-turn clamp gives it the real figure."""
    return n * 0.9 <= ceiling


# Suggest bumping the window up once a turn's peak context pressure crosses this.
CTX_SUGGEST_PRESSURE = 0.85

#: Default effective window on a BILLABLE endpoint (2026-08-17, user decision).
#: Not a capability limit — a cost bound. A hosted model may offer a 1M window,
#: and the window is what decides how much conversation + tool output
#: compaction lets a session carry forward; carried prompt tokens are exactly
#: what a metered provider bills, on every step of every turn. So a cloud
#: session starts at 128K (roomy — 4x the local default) and goes higher only
#: when the user asks with `/ctx`. Local endpoints keep the role's `num_ctx`.
BILLABLE_DEFAULT_NUM_CTX = 131072

#: Absolute `/ctx` arguments: `1m`, `500k`, `32768` (case-insensitive).
_CTX_SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([km]?)$")


def parse_ctx_size(text: str) -> int | None:
    """A `/ctx` argument as a token count, or None when it isn't one.

    Ladder sizes are resolved first (`resolve_ctx`); this covers the absolute
    form for anything between them. `k`/`m` are the decimal multipliers the
    provider catalogs quote in, NOT the binary ones `_ctx_size()` renders with
    — `/ctx 500k` asks for 500,000 and the ceiling clamp then reports what it
    actually got. Zero and negatives are not sizes.
    """
    m = _CTX_SIZE_RE.match((text or "").strip().lower())
    if not m:
        return None
    value = float(m.group(1)) * {"": 1, "k": 1_000, "m": 1_000_000}[m.group(2)]
    n = int(value)
    return n if n > 0 else None

#: Tiers that need more RAM than a typical dev box has, mapped to the floor
#: they want. THIS IS A STATEMENT ABOUT THE MACHINE HOLDING THE KV CACHE, and
#: it is meaningful only when that machine is this one. Against a hosted
#: endpoint the arithmetic below describes hardware that is not in the request
#: path at all — a provider serving a 1M-token model would be reported as
#: needing a box the user does not own to reach a window it is already
#: serving. Every caller must therefore gate it on the weights being local:
#: `cmd_toggles._ctx_on_local_ram` does that for `/ctx`, and
#: `ctx_suggestion(..., local_weights=...)` below does it for the automatic
#: suggestion (2026-08-24; noted in
#: `acceptance/chat_bigread_2026_08_24/PLAN.md` 1.4 — harmless on a 128 GB box,
#: wrong reasoning to leave unstated).
#:
#: 256K is the model's NATIVE limit, not this machine's:
#: the Qwen3.6 KV cache runs ~80 KiB/token (40 layers x 2 KV heads x 256
#: head_dim x 2 for K+V x 2 bytes, and turboquant KV is off), so 256K is ~20
#: GiB of cache on top of 21-28 GB of weights. That clears a 128 GB box and
#: collides with the 36 GB wired cap on a 64 GB one. `num_ctx_max` is set from
#: what the MODEL supports; this is what the HOST supports. Measured 2026-08-11.
CTX_TIER_MIN_RAM_GB: dict[str, int] = {"256K": 96}


def host_ram_gb() -> float | None:
    """Physical RAM in GiB, or None where it can't be determined.

    `sysconf` over `sysctl`: no subprocess, and it answers on both macOS and
    Linux. None must read as "unknown" at the call site, never as "too small" —
    a warning nobody can act on is worse than no warning."""
    import os as _os
    try:
        return (_os.sysconf("SC_PAGE_SIZE") * _os.sysconf("SC_PHYS_PAGES")) / 1024 ** 3
    except (ValueError, OSError, AttributeError):
        return None


def ctx_tier_ram_warning(tier: str) -> str | None:
    """Warning text for a tier this host is too small for, else None."""
    need = CTX_TIER_MIN_RAM_GB.get(tier)
    if need is None:
        return None
    have = host_ram_gb()
    if have is None or have >= need:
        return None
    return (f"{tier} ({CTX_TIERS[tier]:,} tokens) wants a {need}+ GB machine — "
            f"this host has {have:.0f} GB. The KV cache runs ~80 KiB/token, so "
            f"a filled window is ~{CTX_TIERS[tier] * 80 / 1024 ** 2:.0f} GiB on "
            f"top of the weights, past what the GPU memory cap can hold. The "
            f"window is a ceiling and grows as you use it, so the failure lands "
            f"mid-session when it fills, not now.")


def tier_label(num_ctx: int) -> str:
    """Name for an exact tier value, else `custom(<n>)`."""
    for name, n in CTX_TIERS.items():
        if n == num_ctx:
            return name
    return f"custom({num_ctx})"


def next_tier_up(num_ctx: int, ceiling: int) -> tuple[str, int] | None:
    """Smallest tier strictly larger than `num_ctx` and within `ceiling`,
    as (name, value), or None when already at/above the headroom."""
    for name, n in CTX_TIERS.items():
        if n > num_ctx and n <= ceiling:
            return name, n
    return None


# --- Is more window actually the answer? (2026-08-24) -----------------------
#
# `CTX_SUGGEST_PRESSURE` alone answers "was it tight", never "would a bigger
# window have helped". On 2026-08-24 (session 168f1825a1fd) a turn opened a
# 257,988-byte file and a 23,775-byte one in ONE step, the request died, and
# the footer offered `/ctx huge` — on a 128K window, for a turn where the
# problem was that a single tool result was ~64k tokens on its own. The next
# tier up would have bought a larger window for the same unbounded read to
# overflow. See `acceptance/chat_bigread_2026_08_24/EVIDENCE.md` finding 5.
#
# These are DISPLAY gates and nothing else: `CTX_SUGGEST_PRESSURE` keeps its
# value, no compaction threshold moves, and what gets dispatched is unchanged.

#: A single tool result at or above this share of the window is a read-BUDGET
#: problem (`LUXE_TOOL_BUDGET_CTX`, `limit=`, `grep`), not a window problem:
#: doubling the window doubles what one unbounded read is allowed to eat.
#: 0.25 is deliberately generous — a quarter of the window in one result is
#: already past anything a healthy multi-step turn produces.
CTX_SINGLE_RESULT_SHARE = 0.25

#: Abort reasons a bigger window genuinely addresses — the server saying the
#: prompt did not fit. Everything else (max steps, transport failures, a
#: cancelled turn) is a different problem wearing the same peak-pressure
#: number, and on an aborted turn that number is an EXTRAPOLATED estimate of a
#: request the server never accepted (EVIDENCE.md finding 3: 102.5% reported
#: on a request that was likely ~65% of the window), which makes it the
#: weakest possible basis for a recommendation.
_WINDOW_SHAPED_ABORT = (
    "context length",
    "context window",
    "context_length_exceeded",
    "maximum context",
    "prompt too long",
    "too many tokens",
)


def largest_tool_result_tokens(result) -> int:
    """Estimated tokens in the single biggest tool result of a turn, 0 if none.

    chars/4 on `ToolCall.bytes_out` — the same estimator the pressure signal
    uses, so this compares like with like. Reads reporting fields only; no
    loop state.
    """
    best = 0
    for call in getattr(result, "tool_calls", None) or []:
        try:
            b = int(getattr(call, "bytes_out", 0) or 0)
        except (TypeError, ValueError):
            continue
        best = max(best, b)
    return best // 4


def single_result_dominated(result, num_ctx: int) -> bool:
    """True when ONE tool result accounts for `CTX_SINGLE_RESULT_SHARE`+ of
    the window — the signature of a budget problem, not a window problem."""
    if num_ctx <= 0:
        return False
    return largest_tool_result_tokens(result) >= num_ctx * CTX_SINGLE_RESULT_SHARE


def abort_addressable_by_window(result) -> bool:
    """For an ABORTED turn: did it fail for a reason more window would fix?

    True only when the reason text names a context/window overflow. A turn
    that did not abort is not this function's business — callers check
    `aborted` first.
    """
    reason = (getattr(result, "abort_reason", "") or "").lower()
    return any(marker in reason for marker in _WINDOW_SHAPED_ABORT)


def ctx_suggestion(result, num_ctx: int, ceiling: int, *,
                   local_weights: bool = True) -> tuple[str, int] | None:
    """The `/ctx` tier to offer after a turn, or None to stay quiet.

    `local_weights=False` for a hosted endpoint: `CTX_TIER_MIN_RAM_GB` is
    about the machine holding the KV cache, and on a cloud backend that is not
    this one (see its note above). Defaults True — the pre-2026-08-24 answer,
    and the safe one when the origin lookup cannot tell.
    """
    peak = float(getattr(result, "peak_context_pressure", 0.0) or 0.0)
    if peak < CTX_SUGGEST_PRESSURE:
        return None
    if getattr(result, "aborted", False) and not abort_addressable_by_window(result):
        return None
    if single_result_dominated(result, num_ctx):
        return None
    nxt = next_tier_up(num_ctx, ceiling)
    if nxt is None:
        return None
    if local_weights and ctx_tier_ram_warning(nxt[0]):
        # Never RECOMMEND a tier this host cannot hold. `/ctx <tier>` typed by
        # hand still warns and proceeds — an explicit request is an
        # instruction; an unprompted suggestion that luxe already knows will
        # run out of memory mid-session is just bad advice.
        return None
    return nxt


def _fmt_tokens(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def aborted_ctx_line(result, num_ctx: int) -> str | None:
    """One qualified context line for an ABORTED turn, or None.

    The footer's `ctx:` is `last_prompt_tokens` — the last step the server
    ACCEPTED — while the peak-pressure figure describes the step that FAILED.
    Printed side by side without qualifiers they read as a contradiction: on
    2026-08-24 one turn rendered `ctx: 2% of 128K` directly above `context
    pressure 103%` and neither number was wrong (EVIDENCE.md finding 4). This
    line names which step each number is about; display only.
    """
    if not getattr(result, "aborted", False):
        return None
    accepted = int(getattr(result, "last_prompt_tokens", 0) or 0)
    peak = float(getattr(result, "peak_context_pressure", 0.0) or 0.0)
    bits: list[str] = []
    if accepted > 0:
        window = f"/{num_ctx // 1024}K" if num_ctx > 0 else ""
        bits.append(f"last accepted {_fmt_tokens(accepted)}{window}")
    if peak > 0:
        # `peak x num_ctx` lands back in SERVER-TRUTH tokens, not chars/4:
        # pressure is measured against `calibrated_ctx_limit` (= num_ctx / the
        # measured ratio), so the product is est x ratio. In session
        # 168f1825a1fd that was 71,616 est x 1.88 ~ 135k against a 128K
        # window — which is exactly why it reported 103%. Still an ESTIMATE of
        # a request the server never accepted, hence the label.
        est = f" ~{_fmt_tokens(int(peak * num_ctx))} est" if num_ctx > 0 else ""
        bits.append(f"attempted{est} ({peak:.0%}, estimated)")
    if not bits:
        return None
    return "context: " + " · ".join(bits)


#: Cap on the `<current_request>` recency echo (chars). The whole message is
#: already the Goal at the top of the prompt; the echo only has to put the ASK
#: last, so its head and tail are what matter.
CURRENT_REQUEST_ECHO_CAP = 2000


def cap_echo(message: str, cap: int = CURRENT_REQUEST_ECHO_CAP) -> str:
    """The `<current_request>` body: the message, head+tail capped."""
    from luxe.chat.summarize import head_tail

    return head_tail(message.strip(), cap,
                     marker="[… {n} chars elided — the full message is the "
                            "Goal above …]")


@dataclass
class ChatTurn:
    user: str
    assistant: str = ""
    slot: str = "chat"
    model: str = ""
    run_id: str = ""


# `/frontier` — the three loop limits set together for a hosted near-frontier
# model (OpenRouter): long autonomous turns, room to reason, no repeat-abort
# (strong models trip it legitimately). Values, not a mode: the session holds
# the same overrides /steps, /maxtokens and /loopguard set, so any one can be
# adjusted afterwards. Here (not cmd_toggles) so the status bar can read it.
FRONTIER_STEPS = 500
FRONTIER_MAX_TOKENS = 16384


def apply_frontier(session) -> None:
    """The `/frontier on` / `--frontier` preset."""
    session.max_steps_override = FRONTIER_STEPS
    session.max_tokens_override = FRONTIER_MAX_TOKENS
    session.loop_guard = False


def frontier_active(session) -> bool:
    """True when the session's limits are exactly the `/frontier` preset."""
    return (getattr(session, "max_steps_override", None) == FRONTIER_STEPS
            and getattr(session, "max_tokens_override", None) == FRONTIER_MAX_TOKENS
            and not getattr(session, "loop_guard", True))


@dataclass
class TurnCarry:
    """What the last freeform turn hands the next one (chat/turn.py turn
    carry): the conversation as the server last saw it plus the final answer,
    and the frame it was built under. In memory only — never persisted, so
    `/resume` and a restart begin a fresh segment."""
    messages: list[dict]
    frame: str
    # len(session.turns) right after the turn that produced this carry. A
    # carry is valid only while that still holds, which is what retires it on
    # `/clear`, `/retry`, `/resume` and any turn that ended without one.
    turn_count: int
    # Server-reported size of the last request, the budget check's input.
    prompt_tokens: int = 0


@dataclass
class TurnUndo:
    """One turn as `/undo` has to describe it, filled by the capture in
    chat/turn.py while the turn runs. The store's rows have the files; this
    also has what no row can show: MCP calls, and which limits applied."""
    run_id: str                 # the turn's row in the store
    turn: str                   # its label there
    root: str = ""
    kind: str = ""              # git | dir | none; none: write tools only
    ephemeral: bool = False     # write tools only, in memory
    bash_runs: int = 0
    uncovered: list[Uncovered] = field(default_factory=list)
    mcp_tools: list[str] = field(default_factory=list)  # one name per call that ran
    notice: str = ""            # what the user was told during the turn


@dataclass
class ChatSession:
    repo_path: str = ""
    session_id: str = ""
    project_hash: str = ""
    index_head: str = ""  # repo HEAD when BM25/symbol indices were built (staleness check)
    # What this session is about: "git" | "dir" | "none" (chat/project.py).
    # "none" = started somewhere that isn't a codebase: no index is built, and
    # the index-backed tools are withheld rather than failing per call.
    project_kind: str = "git"
    # Set per-turn by prepare_turn when the routed model's chat template can't
    # do tool calls (chat/modelcaps.py): the whole tool surface is withheld, so
    # the frame must say so or the model will narrate tool use it never did.
    tools_withheld: bool = False
    # Set once at session build (repl/tui) when the planeproxy binary exists:
    # injects PLANEPROXY_HINT so the model reaches for planeproxy_diag instead
    # of shell forensics. Defaults False so tests stay machine-independent.
    planeproxy_present: bool = False
    languages: frozenset = field(default_factory=frozenset)
    # --mcp-only, fixed for the session: the model is offered the attached MCP
    # tools and `--ref` tools, nothing else, in every mode.
    mcp_only: bool = False
    # --guest, fixed for the session: a chat served to somebody other than the
    # operator (chat/posture.py). Declared before the switches below.
    guest: bool = False
    # --web-owner, fixed for the session: the operator in a browser, for whom
    # write, shell and gated MCP tools cannot be turned on.
    web_owner: bool = False
    write_enabled: bool = False
    unrestricted_bash: bool = False  # set by /bash; only effective in write mode
    # set by /web: exposes web_fetch (+ web_search when a provider key
    # resolves). Default OFF — luxe is the OFFLINE fallback kit, so network
    # egress from a tool is opt-in per session, independent of write mode
    # (reading a web page mutates nothing locally).
    web_enabled: bool = False
    # Downloads `web_download` has started, against its per-session limit.
    # Memory only, like the flags above.
    downloads: int = 0
    # set by /mcp (approval.MCP_MODES): off = mutating MCP tools refused, ask =
    # each call asks, all = every approval prompt is answered yes, bash too.
    mcp_mode: str = "off"
    # Gated MCP tools the user allowed for this session at a prompt (approval.py).
    # Memory only: never persisted, never resumed.
    mcp_allowed: set[str] = field(default_factory=set)
    # The last time an MCP server demanded approval (require_mcp_approval).
    mcp_demand: mcptools.ApprovalDemand | None = None
    pinned_slot: str | None = None  # set by /use; consumed on the next turn
    num_ctx_override: int | None = None  # set by /ctx; clamped per-turn to num_ctx_max
    # Per-session agent-loop limits (chat-only; never persisted, like /ctx).
    # None/True = the role's configured value, i.e. the turn is unchanged.
    max_steps_override: int | None = None    # set by /steps
    max_tokens_override: int | None = None   # set by /maxtokens (per model call)
    loop_guard: bool = True                  # /loopguard off → stuck_loop_abort=False
    turns: list[ChatTurn] = field(default_factory=list)

    # -- spend (billable backends only; chat/cost.py) -------------------------
    # USD this session has been billed, summed from every turn's
    # AgentResult.cost_usd. Stays 0.0 on every local engine, which reports no
    # cost at all — and "no cost reported" must not render as a confident
    # $0.00, so the cost surfaces key on the backend being billable, not on
    # this being zero.
    session_cost_usd: float = 0.0
    turn_costs: list[float] = field(default_factory=list)
    # Session-scoped raise of the entry's `budget_usd` hard cap, set by
    # `/usage budget <usd>`. None = use the configured cap. Never persisted:
    # raising a spend cap is a decision about THIS session.
    budget_override_usd: float | None = None
    system_constraints: list[str] = field(default_factory=list)  # set by /sys; injected every turn
    # /attach staging: [{path, content, size, sha256, truncated}] read+capped by
    # the command; injected as <attached_files> into the NEXT turn only
    # (one-shot — build_extra_context clears it on consumption).
    attachments: list[dict] = field(default_factory=list)
    # What `build_extra_context` last consumed from `attachments`. Held until
    # the turn completes so a turn that FAILS (BackendError, crash, abort,
    # interrupt) can re-stage it for `/retry` (repl.restore_attachments)
    # instead of the payload vanishing with the failed request.
    consumed_attachments: list[dict] = field(default_factory=list)
    # Turns cleared by `/clear` so far. Run ids are `<session>-<n>`; without
    # the offset a post-/clear turn would reuse `<session>-0` and append to
    # the earlier run's events on disk.
    turn_offset: int = 0
    # Session ids already folded in by `/resume`, so a second `/resume <id>`
    # can't duplicate every prior turn into the history.
    resumed_ids: set = field(default_factory=set)

    # -- observability (B2): tool-IO depth + reasoning stream are independent --
    verbose_level: str = "off"   # off | diff | full — set by /verbose
    show_reasoning: bool = False  # set by /reasoning; streams model prose live
    terse: bool = True           # set by /terse; injects TERSE_HINT to cut prose
    compact: bool = False        # set by /compact; tighter on-screen output ceiling

    # -- /plan mode (B5) ------------------------------------------------------
    plan_pending: str | None = None  # objective awaiting a planning turn
    plan_text: str = ""              # last drafted plan (run provenance)
    research_pending: str | None = None  # /research question awaiting its turn

    # -- session guide (chat.sdd): facts fixed at startup ---------------------
    mcp_unattached: list = field(default_factory=list)  # (name, description)
    mcp_config_flag: str = ""    # --mcp-config path when not the default
    guidance: list = field(default_factory=list)  # site file `guidance:`
    agents_md_enabled: bool = True   # chat.yaml `agents_md:`
    # (root, state, reason) of AGENTS.md problems already shown to the user.
    agents_md_reported: set = field(default_factory=set)

    # -- undo of agent edits (chat/undostore.py) ------------------------------
    # Here because the session outlives turns and `/project` switches, and is
    # what both the turn and the slash commands get. Read via `undo_store()`.
    undo_stores: dict = field(default_factory=dict)
    undo_turns: dict[str, TurnUndo] = field(default_factory=dict)   # by run_id
    undo_told: set = field(default_factory=set)  # stores whose bash limit was named
    # What `/undo` and `/redo` leave behind (chat/cmd_undo.py). The notes are
    # one-shot: `build_extra_context` moves them to `consumed_undo_notes`, and
    # a turn that failed puts them back (`turn.restore_attachments`).
    undo_notes: list[str] = field(default_factory=list)
    consumed_undo_notes: list[str] = field(default_factory=list)
    # Rows `/undo` took back, per root, so `/undo list` can still show them:
    # the store lists only what is left to undo.
    undone_rows: dict = field(default_factory=dict)

    # -- goal auto-runner (B4) ------------------------------------------------
    goal: str = ""               # objective for the autonomous runner
    goal_active: bool = False    # supervisor loop drives turns while True
    goal_round: int = 0          # rounds issued so far this goal
    goal_max_rounds: int = 20    # hard budget
    consecutive_crashes: int = 0  # reset to 0 on any clean round

    # -- turn carry (chat/turn.py) ------------------------------------------
    carry: TurnCarry | None = None

    def __setattr__(self, name: str, value: object) -> None:
        """A `--guest` or `--web-owner` session has no way to turn on a tool its
        posture forbids: whoever assigns one of the switches, now or in code not
        written yet, the value stays the one `posture.forced_value` gives.
        Neither posture ever goes back to False."""
        def forced(name, value):
            return posture.forced_value(
                name, value, guest=self.__dict__.get("guest", False),
                web_owner=self.__dict__.get("web_owner", False))
        super().__setattr__(name, forced(name, value))
        if name in ("guest", "web_owner") and value:
            for switch in posture.FORCED_SWITCHES:
                super().__setattr__(switch, forced(switch, getattr(self, switch)))

    # -- history --------------------------------------------------------------

    def history_pairs(self) -> list[tuple[str, str]]:
        return [(t.user, t.assistant) for t in self.turns]

    def fold(self, *, budget_chars: int = 4000, num_ctx: int = 0) -> tuple[str, str]:
        """Return (folded_history_text, summarizer_version) for the prior turns.
        `num_ctx` sizes the room for the user's own older messages."""
        return fold_history(self.history_pairs(), budget_chars=budget_chars,
                            user_budget=user_budget_for(num_ctx)), SUMMARIZER_VERSION

    # -- context assembly -----------------------------------------------------

    def memory_block(self) -> str:
        """The rendered `<project_memory>` block for this session's project
        ("" with none). Reads `.luxe/memory.md` — `prepare_turn` loads it ONCE
        per turn and hands it to both `carry_frame` and `build_extra_context`
        (each used to read the file itself)."""
        if not self.repo_path or self.guest:
            return ""
        return project_mem.render_block(project_mem.load_memory(self.repo_path))

    def load_agents_md(self) -> agents_md.AgentsMd:
        """One read of the project's AGENTS.md (chat/agents_md.py)."""
        if not self.repo_path or self.project_kind == "none" or self.guest:
            return agents_md.AgentsMd("no project")
        if not self.agents_md_enabled:
            return agents_md.AgentsMd("off")
        return agents_md.load(self.repo_path)

    def agents_md_problem(self, loaded: agents_md.AgentsMd) -> str:
        """The line for a refused or unreadable AGENTS.md, once per session;
        "" otherwise."""
        key = (self.repo_path, loaded.state, loaded.reason)
        if loaded.state not in ("refused", "unreadable") \
                or key in self.agents_md_reported:
            return ""
        self.agents_md_reported.add(key)
        return f"AGENTS.md: {loaded.describe()}"

    def agents_md_startup_line(self) -> str:
        """The startup line, "" when there is no file to speak of."""
        loaded = self.load_agents_md()
        if loaded.state in ("absent", "no project"):
            return ""
        return self.agents_md_problem(loaded) or f"AGENTS.md: {loaded.describe()}"

    def _consume_attachments(self) -> str:
        """The staged `/attach` payload as one `<attached_files>` block, or "".
        ONE-SHOT: moved to `consumed_attachments` (re-staged by
        `turn.restore_attachments` if the turn fails) so it feeds exactly the
        next turn; later turns recall it via history.
        LUXE_TOOLCALL_QUOTE_GUARD breaks tool-call markup in the block, as it
        does in tool results; `consumed_attachments` keeps the file as read."""
        if not self.attachments:
            return ""
        file_blocks = "\n".join(
            f'<file path="{a["path"]}">\n{a["content"]}\n</file>'
            for a in self.attachments
        )
        if RunFlags.from_env().toolcall_quote_guard:
            file_blocks, _ = quoteguard.neutralise(file_blocks)
        self.consumed_attachments = list(self.attachments)
        self.attachments = []
        return ("<attached_files>\nThe user attached these files for this "
                f"turn:\n{file_blocks}\n</attached_files>")

    def _consume_undo_notes(self) -> str:
        """What `/undo` or `/redo` changed since the last turn, or "". ONE-SHOT."""
        if not self.undo_notes:
            return ""
        self.consumed_undo_notes, self.undo_notes = self.undo_notes, []
        text = "\n".join(self.consumed_undo_notes)
        if RunFlags.from_env().toolcall_quote_guard:
            text, _ = quoteguard.neutralise(text)
        return text

    def restore_undo_notes(self) -> None:
        self.undo_notes = self.consumed_undo_notes + self.undo_notes
        self.consumed_undo_notes = []

    def session_guide(self) -> str:
        """What is switched off here and how to turn it on, "" when nothing
        applies. Not for `--mcp-only`, `--guest` or a model whose tools are
        withheld."""
        if self.mcp_only or self.guest or self.tools_withheld:
            return ""
        flag = shlex.quote(self.mcp_config_flag) if self.mcp_config_flag else ""
        return render_session_guide(
            web_off=not self.web_enabled, can_write=not self.web_owner,
            bash_allowlisted=self.write_enabled and not self.unrestricted_bash,
            mcp_servers=self.mcp_unattached, mcp_config=flag,
            notes=self.guidance)

    def _mode_hints(self) -> list[str]:
        """What `<session_mode>` says about this turn's tools and switches."""
        mode_hints: list[str] = []
        if self.tools_withheld:
            mode_hints.append(MCP_ONLY_NO_TOOLS_HINT if self.mcp_only
                              else NO_TOOLS_MODEL_HINT)
        if self.project_kind == "none" and not self.mcp_only:
            # No index here: say so once, in the frame, instead of letting the
            # model discover it by calling a tool that isn't on the list.
            mode_hints.append(NO_PROJECT_CHAT_HINT)
        if self.mcp_only:
            pass    # both hints describe native tools this session never has
        elif not self.write_enabled:
            mode_hints.append(WEB_OWNER_CHAT_HINT if self.web_owner
                              else READ_ONLY_CHAT_HINT)
        elif self.project_kind == "git":
            # Write mode in a git repo is the one state where the model can
            # actually run git; carry the user's workflow discipline (one
            # command per call, rebase not merge, no unrequested pushes).
            mode_hints.append(GIT_WORKFLOW_HINT)
        surf = mcptools.active()
        if self.mcp_mode == "all" and (self.write_enabled
                                       or (surf is not None and surf.gated_defs)):
            mode_hints.append(MCP_ALL_HINT)
        if self.planeproxy_present and not self.mcp_only:
            # This machine runs the user's SSH-tunnel tool: point the model
            # at planeproxy_diag (and its no-CA/no-bypass doctrine) up front.
            mode_hints.append(PLANEPROXY_HINT)
        guide = self.session_guide()
        if guide:
            mode_hints.append(guide)
        return mode_hints

    def build_extra_context(self, current_user_message: str, *, budget_chars: int = 4000,
                            memory: str | None = None,
                            agents: str | None = None,
                            num_ctx: int = 0) -> tuple[str, str]:
        """Assemble the tagged `extra_context` block + record the fold version.

        Returns (extra_context, fold_version). `extra_context` is "" only on a
        clean first turn with no project memory AND write mode on — keeping that
        path's prompt as close to legacy as possible (the current message is
        already the Goal). In read-only mode a low-precedence `<session_mode>`
        hint is always present so the model points the user at /write rather than
        claiming luxe can't create or edit files. `memory` is this turn's
        `memory_block()` when the caller already has it (None = read it).
        """
        memory_block = self.memory_block() if memory is None else memory
        agents_block = (self.load_agents_md().render() if agents is None
                        else agents)

        history_text, fold_version = self.fold(budget_chars=budget_chars,
                                               num_ctx=num_ctx)

        # B5 working-state fold: a compact record of decided/done/remaining so
        # `continue work` / `/goal` rounds consult known state instead of
        # re-reading plan.md + every source each turn. Empty on a fresh session.
        ledger_block = ""
        if self.session_id:
            from luxe.state import ledger as ledger_mod
            ledger_block = ledger_mod.render(ledger_mod.load(self.session_id))

        parts: list[str] = []
        # Lowest precedence: session-mode framing comes first so user/memory text
        # always reads as higher-priority. String lives in the prompt registry.
        # A guest's hint stands alone: the rest describe tools, commands or
        # programs of this machine.
        mode_hints = [GUEST_CHAT_HINT] if self.guest else self._mode_hints()
        if mode_hints:
            parts.append("<session_mode>\n" + "\n\n".join(mode_hints)
                         + "\n</session_mode>")
        if memory_block:
            parts.append(memory_block)
        if agents_block:
            parts.append(agents_block)
        if history_text:
            parts.append(f"<conversation_history>\n{history_text}\n</conversation_history>")
        # Working state sits just below the user's explicit constraints but above
        # memory/history precedence-wise — it's high-signal, low-token recall.
        if ledger_block:
            parts.insert(0, ledger_block)
        # Plan provenance (B5): while a /plan-seeded goal executes, the drafted
        # plan rides along so the agent keeps following what it committed to.
        if self.plan_text and self.goal_active:
            parts.insert(0, f"<plan>\n{self.plan_text.strip()}\n</plan>")
        # Terse output style (B2) — default on; cuts wordy prose. Behavioral, so
        # it rides above memory/history but below the user's explicit constraints.
        if self.terse:
            terse = (MCP_ONLY_TERSE_HINT if self.mcp_only or self.guest
                     else TERSE_HINT)
            parts.insert(0, f"<response_style>\n{terse}\n</response_style>")
        # System constraints sit above project memory and history — the user's
        # explicit rules should override anything the model infers from context.
        if self.system_constraints:
            numbered = "\n".join(f"{i+1}. {c}" for i, c in enumerate(self.system_constraints))
            parts.insert(0, f"<system_constraints>\nYou MUST follow these constraints for every turn in this session:\n{numbered}\n</system_constraints>")
        # /attach payload rides just BELOW <system_constraints> in the precedence
        # ladder (the user's explicit rules still outrank pasted file content)
        # and above everything else. ONE-SHOT (`_consume_attachments`).
        attached = self._consume_attachments()
        if attached:
            parts.insert(1 if self.system_constraints else 0, attached)
        if note := self._consume_undo_notes():
            parts.append(note)
        if not parts:
            # First turn, no memory, write mode on: nothing to disambiguate.
            return "", fold_version
        # Something precedes the request — echo it last for recency. The echo
        # is CAPPED: the full message is already the Goal, and repeating a
        # 200 KB paste verbatim doubled what one message cost the window.
        parts.append(f"<current_request>\n{cap_echo(current_user_message)}"
                     "\n</current_request>")
        return "\n\n" + "\n\n".join(parts), fold_version

    def fetch_and_execute_notice(self) -> str:
        """"Split the two powers" (2026-10-22, chat.sdd): one line when the
        session holds BOTH web tools and a shell — a model with both can
        fetch content and execute it, the shape a prompt-injected page needs.
        A WARNING, never a block. "" otherwise. Bash is exposed only in
        write mode, so "shell available" == `write_enabled`; `/bash` alone
        is inert until then."""
        if not (self.web_enabled and self.write_enabled):
            return ""
        shell = "UNRESTRICTED bash" if self.unrestricted_bash else "bash"
        return (f"web + {shell} are both on — a model with both can fetch "
                "content from the internet and execute it; turn one off "
                "(/web or /write) unless this session needs both")

    def carry_frame(self, *extra: object, memory: str | None = None,
                    agents: str | None = None) -> str:
        """Fingerprint of everything the first message of a carried
        conversation was built from, other than the history and the request
        itself: mode hints' inputs, project memory, AGENTS.md, constraints,
        style, plan.
        `extra` is the turn's own frame (model, persona ids, tool names) from
        prepare_turn. Two turns may share one conversation only when this is
        equal — otherwise the next turn re-folds and starts fresh. `memory`
        is this turn's `memory_block()` when the caller has it (None = read)."""
        import hashlib
        import json as _json

        memory_block = self.memory_block() if memory is None else memory
        agents_block = (self.load_agents_md().render() if agents is None
                        else agents)
        frame = [
            self.repo_path, self.project_kind, self.tools_withheld,
            self.write_enabled, self.unrestricted_bash, self.web_enabled,
            self.mcp_mode, self.planeproxy_present, self.terse, list(self.system_constraints),
            memory_block, agents_block, self.goal_active,
            self.plan_text if self.goal_active else "",
            self.session_guide(),
            [str(x) for x in extra],
        ]
        return hashlib.sha256(_json.dumps(frame, default=str).encode()).hexdigest()

    def require_mcp_approval(self, demand: mcptools.ApprovalDemand) -> str:
        """A server's demand, applied; returns the notice. Only ever tightens:
        `off` and `ask` stay, and loosening again is the user's `/mcp all`."""
        was = self.mcp_mode
        if was == "all":
            self.mcp_mode = "ask"
        self.mcp_allowed.clear()
        self.mcp_demand = demand
        return (f"MCP server {demand.server} (tool {demand.tool}) demands approval: "
                f"\"{demand.reason}\" (/mcp is {self.mcp_mode}"
                + (", was all)" if was == "all" else ")"))

    def undo_store(self) -> UndoStore:
        """The undo store of the current project. Making one writes nothing:
        its folder appears with the first captured call. An ephemeral session
        (or one that was never given an id) keeps it in memory."""
        root = self.repo_path or str(get_repo_root() or "")
        if not root:
            raise RuntimeError("no folder is set")
        in_memory = ephemeral.is_ephemeral() or not self.session_id
        # A memory store holds its history itself, so a `kind` that changes
        # (`/index` in a plain folder) must not start another one.
        key = (in_memory, root, "" if in_memory else self.project_kind)
        if key not in self.undo_stores:
            self.undo_stores[key] = (
                MemoryUndoStore(root, self.project_kind) if in_memory else
                UndoStore(session_dir(self.session_id) / "undo", root, self.project_kind))
        return self.undo_stores[key]

    def forget_undo(self) -> bool:
        """`/ephemeral` on or off: drop the undo history. True if there was
        anything to undo or redo, so the caller can say that it is gone.
        Call it BEFORE the purge deletes the files it looks at."""
        def _has_history(store: UndoStore) -> bool:
            try:
                return bool(store.turns()) or store.plan_redo().ok
            except Exception:
                return True     # unreadable: say it is gone rather than not
        had = any([_has_history(s) for s in self.undo_stores.values()])
        self.undo_stores.clear()
        self.undo_turns.clear()
        self.undo_told.clear()
        self.undone_rows.clear()
        return had

    def build_followup_context(self) -> str:
        """The extra blocks a CARRIED turn's message gets. Everything else
        (mode, memory, constraints, history) is already in the conversation;
        only a staged `/attach` payload is new. Consumed exactly as
        `build_extra_context` consumes it, so failure re-staging still works."""
        attached = self._consume_attachments()
        return f"\n\n{attached}" if attached else ""

    def add_turn(self, turn: ChatTurn) -> None:
        self.turns.append(turn)
