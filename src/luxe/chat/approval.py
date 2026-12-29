"""Per-call approval for chat tools that can change something (chat-only).

`/write` decides which tools a session HAS; this decides whether one CALL runs.
Without it, `/write` plus an open relay lease let a model run root commands on
a host with nobody looking at them: the relay's dry-run/`exec_token` pair does
not help, because the model receives the token and can replay it itself.

Modes (`--approve`, fixed for the session):
  gated  (default) MCP tools matching the server's `gate_tools`, and
         unrestricted bash (`/bash`, `--dev`).
  all    the above plus ALLOWLISTED bash. The allowlist contains `python`,
         `git`, `make` and `find`, each of which can run anything, so a session
         that administers real machines should ask for those too.
  off    no prompts, the behaviour before 2026-12-19.

`/mcp off|ask|all` (session.mcp_mode, default off) sits on top:
  off    gated MCP tools are refusal stubs (mcptools.py); bash as above.
  ask    gated MCP tools ask, also under `--approve off`.
  all    every prompt here, bash included, counts as answered "y". Calls are
         still logged, and a cancelled turn still stops them. `--guard` rules
         are outside this module and refuse in every mode.

Fail closed: no terminal to ask on, an exception while asking, an answer that
is not exactly y/yes, or a cancelled turn all mean the call does NOT run.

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

    @property
    def choices(self) -> str:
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


class Approver:
    """One turn's approvals. `ask(request) -> str` is the front-end's prompt
    and returns the raw answer ("" = no)."""

    def __init__(self, mode: str, ask: Callable[[ApprovalRequest], str] | None,
                 cancel=None) -> None:
        if mode not in MODES:
            raise ValueError(f"unknown approval mode {mode!r}")
        self.mode = mode
        self._ask = ask
        self._cancel = cancel
        self._auto = False     # /mcp all
        self._turn_allowed: set[str] = set()
        self._lock = threading.Lock()

    def wrap(self, fns: dict[str, ToolFn], *, gated_defs: Iterable[ToolDef],
             unrestricted_bash: bool, mcp_mode: str) -> dict[str, ToolFn]:
        """`fns` with every covered tool behind a prompt (`/mcp all`: behind
        the log line and the cancel check only)."""
        if mcp_mode not in MCP_MODES:
            raise ValueError(f"unknown /mcp mode {mcp_mode!r}")
        self._auto = mcp_mode == "all"
        covered: dict[str, ToolDef | None] = {}
        if mcp_mode != "off":       # off: the names hold refusal stubs
            covered.update({d.name: d for d in gated_defs})
        if self.mode == "all" or (unrestricted_bash and self.mode == "gated"):
            covered["bash"] = None
        return {name: (self._guard(name, fn, covered[name])
                       if name in covered else fn)
                for name, fn in fns.items()}

    def _guard(self, name: str, fn: ToolFn, tool_def: ToolDef | None) -> ToolFn:
        def _fn(args: dict[str, Any]) -> tuple[str, str | None]:
            if is_preview(tool_def, args):
                return fn(args)
            why = self._refusal(name, args)
            return ("", why) if why else fn(args)
        return _fn

    def _refusal(self, name: str, args: dict[str, Any]) -> str | None:
        """None = approved; otherwise the error the model sees."""
        with self._lock:
            if self._auto:
                if getattr(self._cancel, "requested", False):
                    return self._denied(name, "the turn was cancelled")
                logger.info("approved %s (/mcp all)", name)
                return None
            if name in self._turn_allowed:
                return None
            body = render_args(args)
            if len(body) > MAX_REQUEST_CHARS:
                return (f"{name} was NOT run: the request is {len(body):,} "
                        f"characters, over the {MAX_REQUEST_CHARS:,} the user "
                        "can be asked to approve. Split it into smaller calls.")
            if self._ask is None:
                return self._denied(name, "nobody can be asked in this session")
            # "a" is only for bash in the default mode: a relay call, or any
            # call in an `all` session, is approved one at a time.
            request = ApprovalRequest(
                tool=name, body=body,
                allow_turn=(name == "bash" and self.mode == "gated"))
            try:
                answer = (self._ask(request) or "").strip().lower()
            except Exception:
                logger.exception("approval prompt failed for %s", name)
                return self._denied(name, "the approval prompt failed")
            if getattr(self._cancel, "requested", False):
                return self._denied(name, "the turn was cancelled")
            if answer in ("a", "all") and request.allow_turn:
                self._turn_allowed.add(name)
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
