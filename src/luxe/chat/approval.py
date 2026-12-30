"""Per-call approval for chat tools that can change something (chat-only).

`/write` and `/mcp` decide which tools a session HAS; this decides whether one
CALL runs. Without it, an open relay lease let a model run root commands on
a host with nobody looking at them: the relay's dry-run/`exec_token` pair does
not help, because the model receives the token and can replay it itself.

Modes (`--approve`, fixed for the session):
  gated  (default) MCP tools matching the server's `gate_tools`, and
         unrestricted bash (`/bash`, `--dev`).
  all    the above plus ALLOWLISTED bash. The allowlist contains `python`,
         `git`, `make` and `find`, each of which can run anything, so a session
         that administers real machines should ask for those too.
  off    no prompts, the behaviour before 2026-12-19.

`/mcp off|ask|all` (session.mcp_mode, default off; `--mcp-approve` at launch)
sits on top, and is the ONLY gate for gated MCP tools (`/write` is not needed):
  off    gated MCP tools are refusal stubs (mcptools.py); bash as above.
  ask    gated MCP tools ask, also under `--approve off`.
  all    every prompt here, bash included, counts as answered "y". Calls are
         still logged, and a cancelled turn still stops them. `--guard` rules
         are outside this module and refuse in every mode. With `/write` off
         there is no bash or file tool, so only gated MCP calls are left.

At a gated MCP tool's prompt, `s` runs the call and allows THAT tool for the rest
of the session (session.mcp_allowed: memory only). No other tool offers it.

A gated tool in its server's `always_ask` takes arbitrary arguments (a remote
shell), so one answer never covers a later call: every call asks, previews and
`/mcp all` included, and `s` is not offered.

An MCP server can demand approval in a result's metadata (mcptools.py): `all`
becomes `ask` and every remembered answer is dropped, for the next call of the
SAME turn already, so the mode is read on each call. Only the user loosens again.

Fail closed: no terminal to ask on, an exception while asking, an answer the
prompt did not offer, or a cancelled turn all mean the call does NOT run, and
nothing is remembered.

Not covered: write_file/edit_file (confined to the repo, visible in git) and
MCP tools the server config does not gate. `prepare_turn` wraps the turn's
extra-tool fns here, so the benchmark/maintain path is untouched.
"""

from __future__ import annotations

import json
import logging
import threading
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from luxe.tools.base import ToolDef, ToolFn

logger = logging.getLogger("luxe.chat.approval")

MODES = ("gated", "all", "off")
DEFAULT_MODE = "gated"

#: `/mcp` modes.
MCP_MODES = ("off", "ask", "all")
DEFAULT_MCP_MODE = "off"

#: A request longer than this is refused, not shortened: approving text with a
#: hidden middle is approving something nobody read.
MAX_REQUEST_CHARS = 8_000


@dataclass(frozen=True)
class ApprovalRequest:
    tool: str
    body: str             # everything that will be sent, safe to print
    allow_turn: bool      # offer "a" (this tool, for the rest of the turn)
    allow_session: bool = False   # offer "s" (gated MCP tools only)
    always_asks: bool = False     # no mode or earlier answer skips this prompt

    @property
    def choices(self) -> str:
        if self.allow_session:
            return (f"y = run once · s = allow {visible(self.tool)} for this "
                    "session · anything else = no")
        return ("y = run once · a = allow bash for this turn · anything else = no"
                if self.allow_turn else "y = run once · anything else = no")


def visible(text: str) -> str:
    """`text` with control and format characters spelled out. A carriage
    return, an escape sequence or a bidi override can make the terminal show a
    different command from the one that runs. Newline and tab stay."""
    return "".join(
        c if c in "\n\t" or unicodedata.category(c) not in
        ("Cc", "Cf", "Cs", "Co", "Zl", "Zp")
        else f"\\u{ord(c):04x}" for c in text)


#: Characters that print as nothing or as a blank although `isprintable`.
_BLANK = frozenset(map(chr, (0x34f, 0x115f, 0x1160, 0x17b4, 0x17b5, 0x2800, 0x3164,
                             0xffa0, *range(0x180b, 0x1810), *range(0xfe00, 0xfe10),
                             *range(0xe0100, 0xe01f0))))


def one_line(text: str, limit: int = 200) -> str:
    """Untrusted `text` for a notice: one line, control and invisible characters
    removed, at most `limit` characters."""
    kept = "".join(c for c in " ".join(text.split())
                   if c.isprintable() and c not in _BLANK)
    return " ".join(kept.split())[:limit]


def render_args(args: dict[str, Any]) -> str:
    """Every argument. `command` first and verbatim, the rest as JSON."""
    rest = dict(args)
    lines = []
    if isinstance(rest.get("command"), str):
        lines.append(rest.pop("command"))
    rest.pop("exec_token", None)     # opaque one-time value, nothing to read
    if rest:
        lines.append(json.dumps(rest, indent=2, ensure_ascii=False, default=str))
    return visible("\n".join(lines)) or "(no arguments)"


def is_preview(tool_def: ToolDef | None, args: dict[str, Any]) -> bool:
    """A two-step tool's FIRST call (it takes an `exec_token` and none was
    given) only returns a preview, so it is not asked about; the call that
    executes always is."""
    if tool_def is None:
        return False
    props = (tool_def.parameters or {}).get("properties") or {}
    return "exec_token" in props and args.get("exec_token") is None


class CannotAsk(Exception):
    """Raised by `ask` when the front-end has nobody to put the question to,
    which is not the user answering no."""


class Approver:
    """One turn's approvals. `ask(request) -> str` is the front-end's prompt
    and returns the raw answer ("" = no), or raises CannotAsk. `mcp_allowed` is the session's set of
    gated MCP tools that no longer ask (updated here); `notify(text)` prints the
    notice when one is added."""

    def __init__(self, mode: str, ask: Callable[[ApprovalRequest], str] | None,
                 cancel=None, *, mcp_allowed: set[str] | None = None,
                 notify: Callable[[str], None] | None = None) -> None:
        if mode not in MODES:
            raise ValueError(f"unknown approval mode {mode!r}")
        self.mode = mode
        self._ask = ask
        self._cancel = cancel
        self._mcp_mode: Callable[[], str] = lambda: DEFAULT_MCP_MODE
        self._turn_allowed: set[str] = set()
        self._mcp_allowed = mcp_allowed if mcp_allowed is not None else set()
        self._notify = notify
        self._mcp_gated: frozenset[str] = frozenset()
        self._always_ask: frozenset[str] = frozenset()
        self._lock = threading.Lock()

    def wrap(self, fns: dict[str, ToolFn], *, gated_defs: Iterable[ToolDef],
             unrestricted_bash: bool, mcp_mode: str,
             write_on: bool = True, always_ask: Iterable[str] = (),
             live_mode: Callable[[], str] | None = None) -> dict[str, ToolFn]:
        """`fns` with every covered tool behind a prompt (`/mcp all`: behind
        the log line and the cancel check only, except `always_ask`). Without
        `write_on` the name `bash` holds a refusal stub, so it is not covered.
        `mcp_mode` decides what is covered; `live_mode` is read on every call, so
        a mode tightened during the turn holds for the turn's next call."""
        if mcp_mode not in MCP_MODES:
            raise ValueError(f"unknown /mcp mode {mcp_mode!r}")
        self._mcp_mode = live_mode or (lambda: mcp_mode)
        covered: dict[str, ToolDef | None] = {}
        if mcp_mode != "off":       # off: the names hold refusal stubs
            covered.update({d.name: d for d in gated_defs})
        self._mcp_gated = frozenset(covered)
        self._always_ask = frozenset(always_ask)
        if write_on and (self.mode == "all"
                         or (unrestricted_bash and self.mode == "gated")):
            covered["bash"] = None
        return {name: (self._guard(name, fn, covered[name])
                       if name in covered else fn)
                for name, fn in fns.items()}

    def tighten(self, notice: str) -> None:
        """A server demanded approval: forget this turn's `a` answers and say so.
        The session has dropped the rest; a failed notice restores nothing."""
        self._turn_allowed.clear()
        try:
            if self._notify is not None:
                self._notify(notice)
        except Exception:
            logger.exception("approval-demand notice failed")

    def _guard(self, name: str, fn: ToolFn, tool_def: ToolDef | None) -> ToolFn:
        def _fn(args: dict[str, Any]) -> tuple[str, str | None]:
            if name not in self._always_ask and is_preview(tool_def, args):
                return fn(args)
            why = self._refusal(name, args)
            return ("", why) if why else fn(args)
        return _fn

    def _refusal(self, name: str, args: dict[str, Any]) -> str | None:
        """None = approved; otherwise the error the model sees."""
        with self._lock:
            always = name in self._always_ask
            if self._mcp_mode() == "all" and not always:
                if getattr(self._cancel, "requested", False):
                    return self._denied(name, "the turn was cancelled")
                logger.info("approved %s (/mcp all)", name)
                return None
            if name in self._turn_allowed:
                return None
            if name in self._mcp_gated and name in self._mcp_allowed and not always:
                if getattr(self._cancel, "requested", False):
                    return self._denied(name, "the turn was cancelled")
                logger.info("approved %s (allowed for this session)", name)
                return None
            body = render_args(args)
            if len(body) > MAX_REQUEST_CHARS:
                return (f"{name} was NOT run: the request is {len(body):,} "
                        f"characters, over the {MAX_REQUEST_CHARS:,} the user "
                        "can be asked to approve. Split it into smaller calls.")
            if self._ask is None:
                return self._denied(name, "nobody can be asked in this session")
            # "a" is only for bash in the default mode, "s" only for a gated
            # MCP tool; every other call is approved one at a time.
            request = ApprovalRequest(
                tool=name, body=body,
                allow_turn=(name == "bash" and self.mode == "gated"),
                allow_session=name in self._mcp_gated and not always,
                always_asks=always)
            try:
                answer = (self._ask(request) or "").strip().lower()
            except CannotAsk:
                answer = None
            except Exception:
                logger.exception("approval prompt failed for %s", name)
                return self._denied(name, "the approval prompt failed")
            if getattr(self._cancel, "requested", False):
                return self._denied(name, "the turn was cancelled")
            if answer is None:
                # No mode lifts an `always_ask` tool, so none is suggested.
                fix = "" if always else " or change the approval mode"
                return self._denied(
                    name, "nobody could be asked (no terminal); the user must "
                    f"approve it in an interactive session{fix}")
            if answer in ("a", "all") and request.allow_turn:
                self._turn_allowed.add(name)
            elif answer in ("s", "session") and request.allow_session:
                # Notice first: an allowance the user cannot see is not kept.
                try:
                    if self._notify is not None:
                        self._notify(f"{visible(name)} now runs without asking "
                                     "for this session (/mcp forget to undo)")
                except Exception:
                    logger.exception("session-allow notice failed for %s", name)
                    return self._denied(name, "the approval prompt failed")
                self._mcp_allowed.add(name)
                logger.info("remembered %s: allowed for this session", name)
            elif answer not in ("y", "yes"):
                return self._denied(name, "the user said no")
            logger.info("approved %s (%s)", name, answer)
            return None

    @staticmethod
    def _denied(name: str, reason: str) -> str:
        logger.info("denied %s: %s", name, reason)
        return (f"{name} was NOT run: {reason}. Nothing was executed. Do not "
                "retry it or look for another way to do the same thing; say "
                "what you wanted to run and why, and let the user decide.")
