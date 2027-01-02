"""Bottom-toolbar status bar for `luxe chat` — a port of the applicable segments
from the user's `yet-another-statusline` format (compact, Monaco-safe, ` · `
separated, model pinned last).

WHAT PORTED (applies to luxe): home-relative path · state-coloured git label
`git <branch>/<commit> +U ~M -D RN ↑a ↓b ✓` · `ctx N%` (zone-coloured) · gen rate
· `start <date time> · last <HH:MM>` session timing · `<slot>:<model>` last.
WHAT DIDN'T (Claude-Code-subscription specifics): 5h/7d plan quotas,
thinking-effort pill. (Cache-read share and server-measured prefill/decode
rates arrived 2026-10-15 as `cache N%` and `pp · tg t/s`; `$` arrived with the
OpenRouter backend.) Plus luxe-specific WRITE/BASH/READ-ONLY
mode chips (chat.sdd requires write-mode visibility every turn).

LIGHTWEIGHT variant: a static bar pinned under the input line, refreshed from
`StatusState` BETWEEN turns (the tool tail-log streams above for live progress).
`fields()` is the single source of segment order/content; `status_markup()`
(line REPL), `to_rich_text()` (TUI bar + in-turn live view) render from it.
Width-responsive like YASL: `fit(segments, width)` drops the low-value
segments first (each `Segment` carries a drop `priority`) and then
middle-ellipsises the home-relative path; path/git/ctx/model are protected.
"""

from __future__ import annotations

import re
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable


# Colours follow the user's ACTIVE Claude statusline theme (resolved live by
# `chat/theme.py`): each span is styled by a theme ROLE (pwd/branch/commit/dirty/
# label/ctx/model/white_brt/safe/warn/alert), drawn from the terminal ANSI
# palette so luxe tracks the same iTerm2 profile as the Claude statusline.
from luxe import ephemeral as _ephemeral
from luxe import gitcmd
from luxe import textfmt
from luxe.chat import theme as theme_mod

# A styled span: (text, ptk_style, rich_style).
Span = tuple[str, str, str]


def _sp(text: str, role: str = "") -> Span:
    """Span styled by the active theme's ROLE (see chat/theme.role_styles)."""
    if not role:
        return (text, "", "")
    ptk, rich = theme_mod.role_styles().get(role, ("", ""))
    return (text, ptk, rich)


def _sep_style() -> tuple[str, str]:
    """(ptk, rich) for the ` · ` separator — the theme's label/gray role."""
    return theme_mod.role_styles().get("label", ("", ""))


# Sparing luxe palette (ANSI-named so it tracks the terminal profile; values use
# the terminal default fg so they read on light OR dark backgrounds). Per the
# user's spec: path blue, model yellow, write-on yellow / bash-on red, everything
# else grey label + default-fg value. git keeps the theme's role colours.
_GREY = ("ansibrightblack", "bright_black")
_DEFAULT = ("", "default")           # "white" labels: terminal default fg (light-bg safe)
_CYAN = ("ansicyan", "cyan")         # path (ANSI cyan; the terminal's ANSI-blue slot renders orange)
_YELLOW = ("ansiyellow", "yellow")   # model name
_PURPLE = ("ansimagenta", "magenta")  # luxe mode / slot
_GREEN = ("ansigreen", "green")      # state ON
_RED = ("ansired", "red")            # state OFF


def _S(text: str, style: tuple[str, str]) -> Span:
    return (text, style[0], style[1])


def _human(n: int) -> str:
    if n < 1000:
        return str(n)
    if n < 1_000_000:
        return f"{n / 1000:.1f}k" if n < 10_000 else f"{n / 1000:.0f}k"
    return f"{n / 1_000_000:.1f}m"


def _ctx_size(n: int) -> str:
    """Context window size in the K/M convention used for context windows
    (binary, K-tokens): 131072 → '128K', 1048576 → '1.0M', 8192 → '8K'."""
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f}M"
    if n >= 1024:
        return f"{n / 1024:.0f}K"
    return str(n)


@dataclass
class Segment:
    """A status-bar segment: styled spans + responsive-fit metadata."""
    spans: list[Span]
    priority: int = 5    # higher → dropped sooner when the bar overflows
    path: bool = False   # the elastic path segment (middle-ellipsised, not dropped)


def _seg_text(seg: Segment) -> str:
    return "".join(t for t, _p, _r in seg.spans)


# ---------------------------------------------------------------- git ------

_GIT_TTL = 5.0
_git_cache: dict[str, tuple[float, "GitInfo | None"]] = {}
# Repos with a background refresh in flight (see `git_info(background=True)`).
_git_inflight: set[str] = set()
_git_lock = threading.Lock()


@dataclass
class GitInfo:
    branch: str = ""
    commit: str = ""
    untracked: int = 0
    modified: int = 0
    deleted: int = 0
    renamed: int = 0
    ahead: int = 0
    behind: int = 0
    has_upstream: bool = False
    detached: bool = False

    @property
    def clean(self) -> bool:
        return not (self.untracked or self.modified or self.deleted
                    or self.renamed or self.ahead or self.behind)

    @property
    def state(self) -> str:
        if self.detached or self.behind:
            return "drift"      # red
        if self.untracked or self.modified or self.deleted or self.renamed or self.ahead:
            return "pending"    # yellow
        return "clean"          # green


def _run_git(repo: str, *args: str) -> subprocess.CompletedProcess | None:
    try:
        return gitcmd.run(repo, *args, timeout=2)
    except Exception:
        return None


def git_info(repo: str, *, background: bool = False,
             on_update: Callable[[], None] | None = None) -> GitInfo | None:
    """Rich git state for `repo`, or None if not a git repo. TTL-cached so a
    redraw doesn't spawn git each time. Mirrors the yet-another-statusline
    porcelain=v1 -b parse.

    `background=True` is for RENDER paths (the TUI bar, the in-turn live
    view): a stale entry is refreshed on a daemon thread and the last known
    value (None the first time) is returned at once — three `git`
    subprocesses with 2s timeouts used to run on the UI thread every 5s.
    `on_update` fires from that thread when fresh data lands."""
    if not repo:
        return None
    now = time.monotonic()
    hit = _git_cache.get(repo)
    if hit and (now - hit[0]) < _GIT_TTL:
        return hit[1]
    if background:
        with _git_lock:
            start = repo not in _git_inflight
            _git_inflight.add(repo)
        if start:
            def _refresh() -> None:
                try:
                    _git_cache[repo] = (time.monotonic(), _read_git(repo))
                except Exception:
                    pass
                finally:
                    with _git_lock:
                        _git_inflight.discard(repo)
                if on_update is not None:
                    try:
                        on_update()
                    except Exception:
                        pass

            threading.Thread(target=_refresh, name="luxe-git-status",
                             daemon=True).start()
        return hit[1] if hit else None

    res = _read_git(repo)
    _git_cache[repo] = (now, res)
    return res


def _read_git(repo: str) -> GitInfo | None:
    """The three git calls behind `git_info` (blocking; ≤2s each)."""
    res: GitInfo | None = None
    head = _run_git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if head is not None and head.returncode == 0:
        branch = head.stdout.strip()
        detached = branch == "HEAD"
        gi = GitInfo(branch=branch, detached=detached)
        sha = _run_git(repo, "rev-parse", "--short=9", "HEAD")
        if sha is not None and sha.returncode == 0:
            gi.commit = sha.stdout.strip()
        st = _run_git(repo, "status", "--porcelain=v1", "-b", "-z",
                      "--untracked-files=normal")
        if st is not None and st.returncode == 0:
            _parse_porcelain(st.stdout, gi)
        res = gi
    return res


def _parse_porcelain(out: str, gi: GitInfo) -> None:
    entries = [e for e in out.split("\0") if e]
    i = 0
    if entries and entries[0].startswith("##"):
        header = entries[0]
        gi.has_upstream = "..." in header
        m = re.search(r"ahead (\d+)", header)
        gi.ahead = int(m.group(1)) if m else 0
        m = re.search(r"behind (\d+)", header)
        gi.behind = int(m.group(1)) if m else 0
        i = 1
    while i < len(entries):
        entry = entries[i]
        if len(entry) < 2:
            i += 1
            continue
        x, y = entry[0], entry[1]
        if x == "R" or y == "R":
            gi.renamed += 1
            i += 2  # rename consumes the original-name field
            continue
        if x == "?" and y == "?":
            gi.untracked += 1
        elif x == "A" or y == "A":
            gi.untracked += 1
        elif x == "D" or y == "D":
            gi.deleted += 1
        elif x == "M" or y == "M":
            gi.modified += 1
        i += 1


def _git_segment(repo: str, *, background: bool = False,
                 on_update: Callable[[], None] | None = None) -> list[Span] | None:
    gi = (git_info(repo, background=True, on_update=on_update) if background
          else git_info(repo))
    if gi is None or not gi.branch:
        return None
    label_role = {"drift": "alert", "pending": "warn", "clean": "safe"}[gi.state]
    # git label=state, branch, commit=gray, dirty markers +~-R, ahead=warn,
    # behind=alert, ✓=safe — each via the active theme's role.
    spans: list[Span] = [_sp("git", label_role), _sp(" ", ""), _sp(gi.branch, "branch")]
    if gi.commit:
        spans.append(_sp(f"/{gi.commit}", "commit"))
    if gi.untracked:
        spans.append(_sp(f" +{gi.untracked}", "dirty"))
    if gi.modified:
        spans.append(_sp(f" ~{gi.modified}", "dirty"))
    if gi.deleted:
        spans.append(_sp(f" -{gi.deleted}", "dirty"))
    if gi.renamed:
        spans.append(_sp(f" R{gi.renamed}", "dirty"))
    if gi.ahead:
        spans.append(_sp(f" ↑{gi.ahead}", "warn"))
    if gi.behind:
        spans.append(_sp(f" ↓{gi.behind}", "alert"))
    if gi.clean and gi.has_upstream and not gi.detached:
        spans.append(_sp(" ✓", "safe"))
    return spans


# -------------------------------------------------------------- state ------


@dataclass
class StatusState:
    """Mutable snapshot the REPL updates after each turn; toolbar reads it."""
    slot: str = "chat"
    model: str = ""
    wall_s: float = 0.0
    tok_per_s: float = 0.0
    ctx_pressure: float = 0.0
    num_ctx: int = 0        # effective context window of the last turn
    prompt_tokens: int = 0  # resident prompt size (shown as "cache")
    steps: int = 0
    has_turn: bool = False
    opened_at: float = 0.0  # session start (epoch); 0 = unknown
    # Provenance of `model` (chat/origin.py): local | network | remote |
    # unknown. Rendered as a glyph in front of the model name so a session that
    # streams weights off a NAS — or talks to another machine — never looks
    # like a local one. Set by the front-ends; never resolved during a render
    # (the lookup can do HTTP).
    model_origin: str = "unknown"
    # USD billed this session (chat/cost.py). Rendered only when the ACTIVE
    # backend is billable OR real cost data has arrived — a local session must
    # never grow a permanent "$0.00" chip.
    session_cost_usd: float = 0.0
    # The chat slot's `/ctx` ceiling as last computed OFF the render path (a
    # turn's prep, `/ctx`). The bar clamps a pending override to it; asking
    # `slots.ctx_ceiling` from a render could GET the endpoint's catalog.
    # 0 = not known yet → the override is shown unclamped.
    ctx_ceiling: int = 0
    # Server-measured rates + prefix-cache hit rate of the last turn
    # (chat/perf.py). None = the server didn't report it → no segment.
    prefill_tps: float | None = None
    decode_tps: float | None = None
    cache_hit: float | None = None
    # Cumulative prompt/completion tokens of the session's completed turns —
    # the footer's `session tok:` (zeroed by /clear with the rest).
    session_prompt_tokens: int = 0
    session_completion_tokens: int = 0
    # This session's `voice.control.VoiceControl` (None = no voice here).
    voice: object | None = None


# Model-provenance markers (chat/origin.ModelOrigin.kind). Only a WIRE CROSSING
# gets a glyph: local is the norm, so its absence means local (2026-07-30 — "if
# I see it, it is local"). "unknown" is silent too — an old oMLX that doesn't
# report model paths shouldn't add noise.
_ORIGIN_GLYPHS = {"network": "☁", "remote": "⇅"}


def _short_model(model: str) -> str:
    name = (model or "?").split("/")[-1]
    return name if len(name) <= 22 else name[:21] + "…"


#: Fraction of the spend cap at which the cost segment turns warn-coloured.
_COST_WARN_FRACTION = 0.8


def _cost_segment(session, slots, state: StatusState) -> "Segment | None":
    """`$0.0421` — session spend, or None when this session isn't billable.

    Guarded end to end: this runs on the render path (and inside a `rich.Live`
    tick), so a config luxe cannot read has to mean "no segment", never an
    exception through the status bar.
    """
    from luxe.chat import cost as cost_mod

    try:
        billable = cost_mod.is_billable(slots)
        used = cost_mod.spent(session) or float(
            getattr(state, "session_cost_usd", 0.0) or 0.0)
        if not billable and used <= 0:
            return None
        cap = cost_mod.cap_usd(session, slots)
    except Exception:
        return None
    style = _DEFAULT
    if cap and used >= cap * _COST_WARN_FRACTION:
        style = theme_mod.styles_for("warn")
    text = cost_mod.fmt(used)
    if cap:
        text += f"/{cost_mod.fmt(cap)}"
    return Segment([_S(text, style)], priority=5)


def _voice_segment(state: StatusState) -> "Segment | None":
    """`voice free` or `voice paid ~$0.02/$10.00`; None while voice is off.
    Its own segment: voice money is never part of the `$` one."""
    text = getattr(getattr(state, "voice", None), "segment", "")
    return Segment([_S(text, _DEFAULT)], priority=5) if text else None


def _path_segment(repo: str) -> Segment | None:
    """home-relative path (theme `pwd` role; elastic: ellipsised before drops)."""
    if not repo:
        return None
    return Segment([_S(textfmt.tilde(repo), theme_mod.styles_for("pwd"))],
                   priority=2, path=True)


def _git_or_project_segment(session, repo: str, *, background: bool,
                            on_update: Callable[[], None] | None) -> Segment | None:
    """git (theme-coloured) — slots in after path when inside a repo. When the
    session isn't attached to a project at all (started from `~`, say), say so
    instead: the model has no index, and that's worth seeing every turn."""
    git_seg = _git_segment(repo, background=background, on_update=on_update)
    if git_seg:
        return Segment(git_seg, priority=1)
    if getattr(session, "project_kind", "git") == "none":
        return Segment([_S("no project", _GREY)], priority=2)
    return None


def _ctx_segment(session, state: StatusState) -> Segment:
    """ctx: `ctx N% <window-size>` (label = default fg; % used; size in the K/M
    context convention). A pending `/ctx` override (clamped to the slot ceiling)
    is reflected IMMEDIATELY — before the next turn — so the bar tracks the
    command. The % appears once a turn has measured usage (live mid-turn)."""
    eff_win = state.num_ctx
    if session.num_ctx_override:
        ceiling = getattr(state, "ctx_ceiling", 0) or 0
        eff_win = (min(session.num_ctx_override, ceiling) if ceiling
                   else session.num_ctx_override)
    ctx_spans: list[Span] = [_S("ctx ", _DEFAULT)]
    if state.has_turn:
        ctx_spans.append(_S(f"{state.ctx_pressure:.0%} ", _DEFAULT))
    ctx_spans.append(_S(_ctx_size(eff_win) if eff_win else "default", _GREY))
    return Segment(ctx_spans, priority=2)


def _cache_segment(state: StatusState) -> Segment | None:
    """cache: prompt tokens processed last turn, prefixed by the share the
    server served from its prefix cache when it reported one (oMLX does)."""
    if not state.has_turn:
        return None
    cache_spans: list[Span] = [_S("cache ", _GREY)]
    if state.cache_hit is not None:
        cache_spans.append(_S(f"{state.cache_hit:.0%} ", _DEFAULT))
    cache_spans.append(_S(_human(state.prompt_tokens), _GREY
                          if state.cache_hit is not None else _DEFAULT))
    return Segment(cache_spans, priority=8)


def _rate_segment(state: StatusState) -> Segment | None:
    """pp/tg: server-measured prefill and decode tokens/s of the last turn."""
    if not (state.has_turn and (state.prefill_tps or state.decode_tps)):
        return None
    from luxe.chat.perf import rate
    rate_spans: list[Span] = []
    if state.prefill_tps:
        rate_spans += [_S("pp ", _GREY), _S(rate(state.prefill_tps), _DEFAULT)]
    if state.decode_tps:
        if rate_spans:
            rate_spans.append(_S(" ", _GREY))
        rate_spans += [_S("tg ", _GREY), _S(rate(state.decode_tps), _DEFAULT)]
    rate_spans.append(_S(" t/s", _GREY))
    return Segment(rate_spans, priority=6)


# start / last (separate segments, droppable) ------------------------


def _start_segment(state: StatusState) -> Segment | None:
    if not state.opened_at:
        return None
    started = time.strftime("%H:%M", time.localtime(state.opened_at))
    return Segment([_S("start ", _GREY), _S(started, _DEFAULT)], priority=7)


def _last_segment() -> Segment:
    now = time.strftime("%H:%M", time.localtime())
    return Segment([_S("last ", _GREY), _S(now, _DEFAULT)], priority=7)


def _gate_segments(session) -> list[Segment]:
    """write on/off · bash on/off · web on/off — ON=success, OFF=MUTED. Off is
    the safe default, not a failure: rendering it in the error role put two
    reds in every default session's bar (reported 2026-07-30). Red is for
    errors. web is the same shape, always visible (operator request
    2026-08-03: the gate state should be readable at a glance either way,
    like write/bash — "off" is information, not clutter)."""
    _on = theme_mod.styles_for("success")
    _off = theme_mod.styles_for("muted")
    gates = (("write ", session.write_enabled),
             ("bash ", session.unrestricted_bash),
             ("web ", getattr(session, "web_enabled", False)))
    return [Segment([_S(label, _DEFAULT),
                     _S("on" if on else "off", _on if on else _off)], priority=3)
            for label, on in gates]


def _mcp_segment(session) -> Segment | None:
    """mcp off/ask/all (`/mcp`): shown when a server is attached, and always
    for `all`, which also silences the bash prompt. `all` is priority 1 and in
    the warning colour: the user must see that nothing asks."""
    from luxe.chat import mcptools
    mode = getattr(session, "mcp_mode", "off")
    if mcptools.active() is None and mode != "all":
        return None
    role = {"off": "muted", "ask": "success", "all": "warning"}[mode]
    return Segment([_S("mcp ", _DEFAULT), _S(mode, theme_mod.styles_for(role))],
                   priority=1 if mode == "all" else 3)


def _ephemeral_segment() -> Segment | None:
    """ephemeral — shown ONLY when on, unlike write/bash/web. Those three are
    gates whose "off" state is the safe default worth confirming; this one is
    off in every ordinary session, so a permanent "eph off" would be pure
    noise. When it IS on the user is running without a transcript or debug
    log, which they must be able to see at a glance — hence priority 1
    (protected from the responsive drop, like git/ctx/model; `fit` drops
    HIGHEST priority numbers first) and the warning colour."""
    if not _ephemeral.is_ephemeral():
        return None
    return Segment([_S("eph ", _DEFAULT),
                    _S("on", theme_mod.styles_for("warning"))],
                   priority=1)


def _limits_segment(session) -> Segment | None:
    """loop limits (/steps, /maxtokens, /loopguard, /frontier) — shown ONLY when
    a session override is in force, like eph: the config defaults are what
    every ordinary turn runs, so a permanent chip would be noise. When the
    three match the /frontier preset, it is labelled as such."""
    from luxe.chat.session import frontier_active
    limit_bits: list[str] = []
    if getattr(session, "max_steps_override", None):
        limit_bits.append(f"steps {session.max_steps_override}")
    if getattr(session, "max_tokens_override", None):
        limit_bits.append(f"tok {_human(session.max_tokens_override)}")
    if not getattr(session, "loop_guard", True):
        limit_bits.append("loopguard off")
    if not limit_bits:
        return None
    label = "frontier " if frontier_active(session) else "limits "
    return Segment([_S(label, _DEFAULT),
                    _S(" ".join(limit_bits),
                       theme_mod.styles_for("warning"))],
                   priority=3)


def _backend_segment(slots) -> Segment | None:
    """backend name — only when the config offers >1 endpoint (multi-backend is
    the exception, not the rule; single-backend bars stay untouched). Mid
    drop-priority: nice to see, not protected like git/ctx/model."""
    try:
        multi = len(slots.cfg.backend_entries()) > 1
    except Exception:
        multi = False
    if not multi:
        return None
    return Segment([_S("backend ", _GREY),
                    _S(getattr(slots, "backend_name", "?"), _DEFAULT)],
                   priority=5)


def _mode_segment(session) -> Segment | None:
    """session mode chip — non-default observability flags (verbose / reasoning /
    compact / terse-off), in the same vein as write/bash. Omitted when all
    default so the bar stays clean. (write/bash have their own chips.)"""
    mode_bits: list[str] = []
    if getattr(session, "verbose_level", "off") not in ("", "off"):
        mode_bits.append(f"verbose:{session.verbose_level}")
    if getattr(session, "show_reasoning", False):
        mode_bits.append("reason")
    if getattr(session, "compact", False):
        mode_bits.append("compact")
    if not getattr(session, "terse", True):
        mode_bits.append("terse:off")
    if not mode_bits:
        return None
    return Segment([_S("mode ", _DEFAULT),
                    _S(" ".join(mode_bits), theme_mod.styles_for("info"))],
                   priority=4)


def _slot_segment(state: StatusState) -> Segment:
    """luxe mode (slot) — theme `slot` role (calm, not the old dominant purple)."""
    return Segment([_S(state.slot, theme_mod.styles_for("slot"))], priority=2)


def _model_segment(slots, state: StatusState) -> Segment:
    """The model name in the theme `model` role, pinned last. Origin glyph rides
    WITH the model name (same protected segment): ☁ network-backed weights ·
    ⇅ remote endpoint, warn-coloured — that's a turn crossing the wire, which
    the bar used to hide entirely. Local weights get no glyph at all."""
    model = state.model or slots.model_for("chat")
    spans: list[Span] = []
    glyph = _ORIGIN_GLYPHS.get(state.model_origin)
    if glyph:
        spans.append(_S(glyph + " ", theme_mod.styles_for("warn")))
    spans.append(_S(_short_model(model), theme_mod.styles_for("model")))
    return Segment(spans, priority=1)


def fields(session, slots, repo: str, state: StatusState, *,
           on_git_update: Callable[[], None] | None = None,
           background_git: bool | None = None) -> list[Segment]:
    """Ordered status segments. THE place to change the bar's format. Order (user
    spec): path · git · ctx · cache · [pp/tg] · [$spend] · [voice] · start · last · write · bash · model.
    The `$` segment exists only on a billable backend (chat/cost.py).
    `priority` drives responsive drop order (higher = dropped first); path/git/
    ctx/model are protected (1-2). git keeps the active theme's role colours; the
    rest use the sparing luxe palette (path blue, model yellow, grey labels,
    default-fg values).

    Render-path callers pass `on_git_update` (or `background_git=True`): git
    state then refreshes off-thread and this function does no I/O at all.

    Each segment has its own builder above (None = not shown right now); this
    list fixes their ORDER, so it reads as the bar, left to right."""
    if background_git is None:
        background_git = on_git_update is not None
    if getattr(session, "guest", False):    # where the host keeps things is not theirs
        repo = ""
    segs = [
        _path_segment(repo),
        _git_or_project_segment(session, repo, background=background_git,
                                on_update=on_git_update),
        _ctx_segment(session, state),
        _cache_segment(state),
        _rate_segment(state),
        # $ spent this session — only on a BILLABLE backend (or once real cost
        # data has arrived), mirroring the `backend` segment's gate. On every
        # local endpoint this segment does not exist, because "$0.00" would
        # assert a measurement nothing made. Warn-coloured once the cap is close.
        _cost_segment(session, slots, state),
        _voice_segment(state),
        _start_segment(state),
        _last_segment(),
        *_gate_segments(session),
        _mcp_segment(session),
        _ephemeral_segment(),
        _limits_segment(session),
        _backend_segment(slots),
        _mode_segment(session),
        _slot_segment(state),
        _model_segment(slots, state),
    ]
    return [seg for seg in segs if seg is not None]


# ------------------------------------------------------- responsive fit ----

_SEP_LEN = 3  # len(" · ")


def _middle_ellipsis(s: str, maxlen: int) -> str:
    if maxlen <= 1 or len(s) <= maxlen:
        return s if len(s) <= maxlen else s[: max(0, maxlen - 1)] + "…"
    keep = maxlen - 1
    left = keep // 2
    right = keep - left
    return s[:left] + "…" + (s[-right:] if right else "")


def fit(segments: list[Segment], width: int) -> list[Segment]:
    """Drop lowest-value segments (highest priority first) until the bar fits
    `width`; then middle-ellipsis the path. git/ctx/model (priority 1–2) survive;
    the path shrinks rather than dropping. Mirrors yet-another-statusline."""
    if width <= 0:
        return segments

    def total(segs: list[Segment]) -> int:
        if not segs:
            return 0
        return sum(len(_seg_text(s)) for s in segs) + _SEP_LEN * (len(segs) - 1)

    segs = list(segments)
    while total(segs) > width:
        droppable = [s for s in segs if s.priority >= 4 and not s.path]
        if not droppable:
            break
        segs.remove(max(droppable, key=lambda s: s.priority))

    if total(segs) > width:
        path_seg = next((s for s in segs if s.path), None)
        if path_seg and path_seg.spans:
            over = total(segs) - width
            text = _seg_text(path_seg)
            new = _middle_ellipsis(text, max(8, len(text) - over))
            t, p, r = path_seg.spans[0]
            path_seg.spans = [(new, p, r)]
    return segs


def _term_width(default: int = 100) -> int:
    import shutil
    try:
        return shutil.get_terminal_size((default, 24)).columns
    except Exception:
        return default


# ------------------------------------------------------------- render ------


def status_markup(session, slots, repo: str, state: StatusState,
                  width: int | None = None) -> str:
    """Rich-markup one-liner for the plain-input fallback (no prompt_toolkit)."""
    w = width if width is not None else _term_width()
    out_segs: list[str] = []
    for seg in fit(fields(session, slots, repo, state), w):
        chunk = "".join(f"[{rich}]{text}[/]" if rich else text
                        for (text, _ptk, rich) in seg.spans)
        out_segs.append(chunk)
    sep_rich = _sep_style()[1] or "default"
    sep = f"[{sep_rich}]·[/]"
    return f"{sep} " + f" {sep} ".join(out_segs)


def to_rich_text(segments: list[Segment]):
    """Render fitted segments as a Rich Text (for the live in-turn status bar)."""
    from rich.text import Text

    t = Text()
    sep_rich = _sep_style()[1] or None
    for i, seg in enumerate(segments):
        if i:
            t.append(" · ", style=sep_rich)
        for text, _ptk, rich in seg.spans:
            t.append(text, style=(rich or None))
    return t


_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def activity_line(started_at: float, parts=(), *, reasoning_since: float = 0.0,
                  suffix: str = "", now: float | None = None):
    """The in-turn activity line, ONE builder for both front-ends (the line
    REPL's `LiveActivity` and the TUI's `#generating` timer each built their
    own): spinner · elapsed · `parts` (each a `(text, style)`; empty text is
    skipped) · `thinking Ns` while the reasoning channel is live · `suffix`.

    Thinking is a COUNTER, never the text (chat.sdd): a reasoning model can
    be silent for minutes before its first content token — measured at 10.5
    min with nothing on screen — and this is what tells that apart from a
    dead request. Dimmed, and only while it IS thinking."""
    from rich.text import Text

    now = time.time() if now is None else now
    elapsed = max(0.0, now - started_at) if started_at else 0.0
    line = Text()
    line.append(f"{_SPINNER[int(elapsed * 10) % len(_SPINNER)]} ", style="cyan")
    line.append(f"{elapsed:4.1f}s", style="bold")
    bits = [(text, style) for text, style in parts if text]
    if reasoning_since:
        bits.append((f"thinking {max(0.0, now - reasoning_since):.0f}s",
                     "bright_black"))
    if suffix:
        bits.append((suffix, "dim"))
    for text, style in bits:
        line.append(" · ", style="bright_black")
        line.append(text, style=style)
    return line


class LiveActivity:
    """Rich renderable for the in-turn live view — THREE stacked lines so a long
    generation isn't opaque:
      1. a live preview of the text the model is currently streaming (so you can
         see it "thinking"/writing during the gaps between tool calls);
      2. the activity line (spinner · elapsed · tool count · current tool);
      3. the status bar.
    Re-renders under rich.Live auto-refresh so the clock/spinner/preview animate.
    Tool-call lines scroll above this region via `live.console.print`."""

    def __init__(self, session, slots, repo: str, state: StatusState, started_at: float):
        self.session = session
        self.slots = slots
        self.repo = repo
        self.state = state
        self.started_at = started_at
        self.tools = 0
        self.last_tool = ""
        self._stream = ""  # text streamed since the last tool dispatch
        # Reasoning channel (2026-08-17). COUNTS ONLY, never the text: the
        # reasoning of a thinking model is not the answer and must not reach
        # the screen by default, the transcript, or the history fold
        # (chat.sdd). What it buys is that a 10-minute silence stops looking
        # like a hang — measured live at 10.5 min with nothing rendered.
        self.reasoning_chars = 0
        self._reasoning_since = 0.0

    def note(self, tc) -> None:
        self.tools += 1
        self.last_tool = getattr(tc, "name", "") or ""
        self._stream = ""  # a tool call ends the current generation chunk

    def on_token(self, delta: str) -> None:
        # Keep a bounded rolling buffer of the live generation.
        self._stream = (self._stream + delta)[-2000:]
        self._reasoning_since = 0.0   # answer tokens: it stopped thinking

    def on_reasoning(self, delta: str) -> None:
        self.reasoning_chars += len(delta or "")
        if not self._reasoning_since:
            self._reasoning_since = time.time()

    def __rich__(self):
        from rich.console import Group
        from rich.text import Text

        width = _term_width()
        lines = []
        # 1. live streaming preview (last non-blank line, truncated to width)
        tail = next((ln for ln in reversed(self._stream.splitlines()) if ln.strip()), "")
        if tail:
            if len(tail) > width - 2:
                tail = "…" + tail[-(width - 3):]
            lines.append(Text(tail, style="bright_black"))
        # 2. activity line (shared with the TUI)
        lines.append(activity_line(
            self.started_at,
            [(f"{self.tools} tools", "bright_black"),
             (self.last_tool, "yellow")],
            reasoning_since=self._reasoning_since))
        # 3. status bar
        # Renders on rich.Live's refresh thread at 10 Hz: git refreshes in
        # the background so a slow `git status` can't freeze the animation.
        lines.append(to_rich_text(fit(fields(self.session, self.slots, self.repo,
                                             self.state, background_git=True),
                                      width)))
        return Group(*lines)
