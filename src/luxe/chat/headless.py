"""One `luxe chat -p` / `luxe code -p` turn with nobody at a terminal.

`HeadlessSink` is the third `TurnSink` (after the line REPL's and the TUI's):
it turns a turn into `chat/events.py` events. `run_headless` is the session
around it: build, resume, one turn, `session.result`, teardown. Design:
`docs/plans/2027-01-01-headless-event-stream.md`.

Rules that are easy to break here:

- `completed` needs a result, no interrupt, no crash and no abort. It is
  decided from `TurnOutcome` and `sink.failed`, never from printed lines.
- `session.result` is the last event on every path out of `run_headless`.
- Nobody can be asked, so a call that needs approval is refused, as in the line
  REPL without a terminal. `chat/approval.py` decides what needs one.
- No hook raises an `Exception`: in `on_token` it would pass for a dead model
  server and start self-repair.
- A tool's result body never enters an event, nor does a resumed transcript.
- `tool.completed.args` masks the value of every credential-named argument;
  `approval.requested.body` does not, because an approver needs the whole request.
- A signal handler emits nothing (the writer's lock is not reentrant): it sets
  flags, or raises `ChatCancelled` where `CancelSignals` says that is safe.

The caller owns the writer (creates and closes it) and everything launch.py
sets up around a session: config, project, index, lock, MCP, guard, ephemeral.
"""

from __future__ import annotations

import io
import logging
import signal
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any

from rich.console import Console
from rich.text import Text

from luxe import ephemeral
from luxe.backend import BackendError
from luxe.cancel import CancelToken, ChatCancelled
from luxe.chat import approval, mcptools
from luxe.chat.controller import (
    ChatController,
    StartupFlags,
    TurnHooks,
    ephemeral_notice_markup,
    fetch_execute_notice_markup,
    mcp_only_summary,
    model_origin_notice,
    profile_notice,
)
from luxe.chat.events import EventWriter
from luxe.chat.resume import resume_into
from luxe.chat.turn import TurnOutcome, TurnPrep, is_backend_abort
from luxe.memory import session as session_store
from luxe.secrets import is_secret_name, redact

logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_FAILED = 1             # backend error, abort (max steps included), crash
EXIT_USAGE = 2              # usage, config, no project, bad --resume
EXIT_LOCKED = 3             # repo locked (launch.py)
EXIT_REFUSED = 4            # refused before dispatch: spend cap, server memory
EXIT_CONSUMER_GONE = 5      # the event stream's reader closed it or stalled
EXIT_INTERRUPTED = 130      # SIGINT or a cancel message
EXIT_TERMINATED = 143       # SIGTERM

_EXIT_FOR = {"completed": EXIT_OK, "failed": EXIT_FAILED,
             "interrupted": EXIT_INTERRUPTED, "refused": EXIT_REFUSED}

NOTICE_WIDTH = 120          # columns for a table or panel; text is not wrapped
ERROR_CAP = 300             # chars of a tool's error in `tool.completed`
REASONING_EVERY_S = 1.0
MASKED = "[masked]"

CANCEL_GRACE_S = 5.0        # from the first signal to ending a silent turn
_DEFER_S = 0.05             # look again, while raising would do damage
_WRITER_WAIT_S = 1.0        # longest wait for the event writer
_RETRY_S = 1.0              # raise again, if the first one was swallowed


class CancelSignals:
    """SIGINT and SIGTERM for a `-p` run. Nothing is installed until `install`,
    so an uninstalled one is inert. The handlers run on the main thread, where
    the turn runs too, and a raise from one also ends a blocked read.

    What a signal does depends on the phase the run is in:

    - STARTUP: raises at once; there is no turn to save.
    - TURN: the first sets the cancel token, which lands at the next token or
      tool boundary. A second, or `grace_s` of silence, raises.
    - SETTLING (the model is done, the transcript is being written): only the
      grace raises. By then the transcript is saved, and what still runs is the
      recovery of a failed turn, which can take minutes.
    - HELD: never raises. Writing the outcome, taking the lock, teardown.
    - UNLOAD: raises at once, and after an interrupted turn `grace_s` raises
      too: the server that went silent may not answer the unload either."""

    STARTUP, TURN, SETTLING, HELD, UNLOAD = range(5)

    def __init__(self, writer: EventWriter | None = None,
                 grace_s: float | None = None) -> None:
        self.exit_code: int | None = None       # the first signal's
        self.grace_s = CANCEL_GRACE_S if grace_s is None else grace_s
        self._writer = writer
        self._token: CancelToken | None = None
        self._phase = self.STARTUP
        self._due = False           # raise as soon as that is safe
        self._raised = False        # in this phase
        self._in_bash = False
        self._writer_since: float | None = None

    def install(self) -> None:
        """Never undone: the process is one-shot."""
        signal.signal(signal.SIGALRM, self._on_alarm)
        signal.signal(signal.SIGINT, self._on_signal)
        signal.signal(signal.SIGTERM, self._on_signal)

    # -- normal control flow -------------------------------------------------
    def begin_turn(self, token: CancelToken) -> None:
        self._token = token
        self.enter(self.TURN)

    def enter(self, phase: int) -> None:
        """Change phase. Raises when a signal is waiting for the new one."""
        self._phase, self._raised, self._in_bash = phase, False, False
        if self.exit_code is None:
            return
        self._arm(0)
        if phase in (self.SETTLING, self.UNLOAD):
            self._due = False       # that signal has done its work
        if phase == self.STARTUP or (phase == self.TURN and self._due):
            self._due = True
            self._raise_if_safe()
        elif phase != self.HELD:
            self._arm(self.grace_s)

    def hold(self) -> None:
        self.enter(self.HELD)

    @contextmanager
    def held(self):
        """Startup work that must not be cut in half. Raises afterwards."""
        self.hold()
        yield
        self.enter(self.STARTUP)

    def bash(self, running: bool) -> None:
        """Around a bash call. Its runner polls the token and kills the process
        group; a raise inside it would skip that and orphan the command."""
        self._in_bash = running

    # -- handlers ------------------------------------------------------------
    def _arm(self, seconds: float) -> None:
        signal.setitimer(signal.ITIMER_REAL, seconds)

    def _on_signal(self, signum: int, _frame: Any) -> None:
        first = self.exit_code is None
        if first:
            self.exit_code = (EXIT_TERMINATED if signum == signal.SIGTERM
                              else EXIT_INTERRUPTED)
        if self._token is not None:
            self._token.requested = True
        if self._phase == self.SETTLING:
            if first:
                self._arm(self.grace_s)
            return
        if first and self._phase == self.TURN:
            self._arm(self.grace_s)
            return
        self._due = self._due or not first or self._phase != self.HELD
        if not self._raised:
            self._raise_if_safe()

    def _on_alarm(self, _signum: int, _frame: Any) -> None:
        self._due = True
        self._raise_if_safe()

    def _raise_if_safe(self) -> None:
        if not self._due or self._phase == self.HELD:
            return
        if self._in_bash:
            self._arm(_DEFER_S)
            return
        # A raise between the writer's write and its bookkeeping would repeat
        # part of a line. Waiting for a slow reader is where it can be cut.
        if self._writer is not None and self._writer._lock.locked():
            now = time.monotonic()
            self._writer_since = self._writer_since or now
            if now - self._writer_since < _WRITER_WAIT_S:
                self._arm(_DEFER_S)
                return
        self._writer_since = None
        # Python drops an exception raised inside a `__del__`, hence the retry.
        self._raised = True
        self._arm(_RETRY_S)
        raise ChatCancelled()


def plain_text(renderable: Any) -> str:
    """`renderable` as the plain text a colourless terminal would show. Never
    raises: `contain` prints from inside its `except` blocks."""
    out = io.StringIO()
    try:
        console = Console(file=out, width=NOTICE_WIDTH, color_system=None,
                          force_terminal=False, highlight=False, emoji=False,
                          legacy_windows=False)
        # Unwrapped: a line break inside a secret would hide it from `redact`.
        console.print(renderable, soft_wrap=isinstance(renderable, (str, Text)))
        text = out.getvalue()
    except Exception:       # e.g. a string that is not valid markup
        text = (renderable if isinstance(renderable, str)
                else f"[{type(renderable).__name__} not shown]")
    return "\n".join(ln.rstrip() for ln in text.splitlines()).strip("\n")


def _short_error(error: str | None) -> str | None:
    """A tool's error on one short line. An MCP tool that reports an error puts
    its whole result body there. Redacted BEFORE the cut, as in events.py."""
    if not error:
        return None
    line = " ".join(redact(str(error)).split())
    return line if len(line) <= ERROR_CAP else line[:ERROR_CAP] + "…"


def _mask_credentials(value: Any) -> Any:
    """A copy of a tool's arguments with the value of every credential-named key
    masked, at any depth. The name rule is the one that keeps environment
    variables from tools; it covers `exec_token`, which `redact` cannot know."""
    if isinstance(value, dict):
        return {k: MASKED if is_secret_name(str(k)) else _mask_credentials(v)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask_credentials(v) for v in value]
    return value


def _abort_kind(outcome: TurnOutcome) -> str:
    if is_backend_abort(outcome.result):
        return "backend_error"
    reason = getattr(outcome.result, "abort_reason", "") or ""
    return "max_steps" if reason.startswith("Max steps reached") else "aborted"


class HeadlessSink:
    """Writes one session's turns to an `EventWriter`.

    `bind` gives it the controller, which needs the sink's `slots_notice` to be
    built. Notices that arrive before `session.started` wait for it. `last` is
    the latest `turn.completed` payload, which `session.result` repeats.

    `echo` gets each notice, refusal and failure as one redacted plain string:
    stderr for the output modes whose writer drops those events."""

    crash_hint = ("· the traceback is in the session's debug.log "
                  "(an ephemeral session has none)")
    closing = False

    def __init__(self, writer: EventWriter, *,
                 echo: Callable[[str], None] | None = None,
                 signals: CancelSignals | None = None) -> None:
        self.writer = writer
        self.signals = signals or CancelSignals()
        self.last: dict | None = None
        self.ctl: ChatController | None = None
        self._echo_fn = echo
        self._held: list[tuple[str, str]] | None = []
        self._turn = 0
        self._in_turn = False
        self._reset_turn()

    def bind(self, ctl: ChatController) -> None:
        self.ctl = ctl

    # -- output --------------------------------------------------------------
    def _emit(self, type: str, /, **fields: Any) -> None:
        self.writer.emit(type, **fields)
        if self.writer.broken and self.ctl is not None:
            # Nobody reads the answer any more: stop at the next boundary.
            self.ctl.cancel.requested = True

    def _echo(self, text: str) -> None:
        if self._echo_fn is None or not text:
            return
        try:
            self._echo_fn(redact(text))
        except Exception:
            logger.debug("headless echo raised", exc_info=True)

    def notice(self, source: str, text: str) -> None:
        if not text:
            return
        self._echo(text)
        if self._held is not None:
            self._held.append((source, text))
            return
        self._emit("notice", source=source, text=text,
                   turn=self._turn if self._in_turn else None)

    def slots_notice(self, text: str) -> None:
        """`SlotManager.on_status`: plain text, so no markup is parsed."""
        self.notice("slots", str(text))

    def release_held(self) -> None:
        """Startup's notices, once `session.started` is out (or never will be)."""
        held, self._held = self._held or [], None
        for source, text in held:
            self._emit("notice", source=source, text=text)

    # -- TurnSink ------------------------------------------------------------
    def print(self, renderable: Any) -> None:
        self.notice("session", plain_text(renderable))

    def choose(self, choices: tuple[str, ...], default: str) -> str:
        """`d` discards. The default is `s`, which would save a plan file."""
        return "d"

    def _reset_turn(self) -> None:
        self._started = time.monotonic()
        self._prep: TurnPrep | None = None
        self._step = 0
        self._calls = 0
        self._open_call: int | None = None
        self._approvals_refused = 0
        self._reasoning_chars = 0
        self._reasoning_at: float | None = None
        self._cost_before = 0.0

    def turn_starting(self) -> None:
        self._reset_turn()
        self._turn += 1
        self._in_turn = True
        self.last = None
        if self.ctl is not None:
            self._cost_before = self.ctl.session.session_cost_usd

    def turn_prepared(self, prep: TurnPrep) -> None:
        # No `cancel.reset()` here (the line REPL has one): it would lose a
        # cancel that arrived during setup.
        # Held until `running`: only there does a raise save the partial turn.
        self.signals.hold()
        self._prep = prep
        if self.ctl is not None and self.ctl.status is not None:
            self.ctl.status.ctx_ceiling = prep.ctx_ceiling
        self._emit("turn.started", turn=self._turn, run_id=prep.run_id,
                   slot=prep.slot, model=prep.model,
                   num_ctx=prep.role_cfg.num_ctx, carried=int(bool(prep.carried)))

    @contextmanager
    def running(self, prep: TurnPrep, started_at: float):
        try:
            self.signals.enter(CancelSignals.TURN)
            yield TurnHooks(on_tool=self._on_tool, on_token=self._on_token,
                            on_progress=self._on_progress, on_notice=self._on_notice,
                            on_reasoning=self._on_reasoning)
        finally:
            self.signals.enter(CancelSignals.SETTLING)

    def _on_progress(self, pressure: float) -> None:
        """Called once per step, before its model call."""
        self.signals.bash(False)
        self._step += 1
        self._emit("step.started", turn=self._turn, step=self._step,
                   ctx_pressure=round(pressure, 4))

    def _on_token(self, delta: str) -> None:
        self._emit("text.delta", turn=self._turn, step=self._step, text=delta)

    def _on_reasoning(self, text: str) -> None:
        """Counted, never shown. The first fragment reports at once."""
        self._reasoning_chars += len(text or "")
        now = time.monotonic()
        if (self._reasoning_at is None
                or now - self._reasoning_at >= REASONING_EVERY_S):
            self._reasoning_at = now
            self._emit("reasoning.progress", turn=self._turn,
                       chars=self._reasoning_chars)

    def _on_notice(self, text: str) -> None:
        self.notice("loop", str(text))

    # A call is numbered by the first event that mentions it (approval, start
    # or completion) and closed by its completion. Calls run one at a time.
    def _call(self) -> int:
        if self._open_call is None:
            self._calls += 1
            self._open_call = self._calls
        return self._open_call

    def on_tool_start(self, command: str) -> None:
        """Only bash announces its start."""
        self.signals.bash(True)
        self._emit("tool.started", turn=self._turn, call=self._call(),
                   name="bash", command=command)

    def _on_tool(self, tc: Any) -> None:
        self.signals.bash(False)
        call, self._open_call = self._call(), None
        self._emit("tool.completed", turn=self._turn, call=call, name=tc.name,
                   args=_mask_credentials(tc.arguments), ok=not tc.error,
                   error=_short_error(tc.error),
                   duplicate=bool(tc.duplicate), bytes_out=tc.bytes_out,
                   wall_s=round(tc.wall_s, 3))

    def approve(self, request: approval.ApprovalRequest) -> str:
        """Nobody to ask: both events, then the refusal `Approver` words."""
        request_id = uuid.uuid4().hex
        choices = ["once"]
        if request.allow_turn:
            choices.append("turn")
        if request.allow_session:
            choices.append("session")
        self._emit("approval.requested", turn=self._turn, request_id=request_id,
                   call=self._call(), tool=request.tool, body=request.body,
                   choices=[*choices, "no"], always_asks=request.always_asks)
        self._approvals_refused += 1
        self._emit("approval.resolved", turn=self._turn, request_id=request_id,
                   decision="refused", reason="no_channel")
        self._echo(f"· {request.tool} refused: nobody to ask for approval")
        raise approval.CannotAsk

    # -- how the turn ended --------------------------------------------------
    def refused(self, text: str, kind: str = "spend_cap") -> None:
        self._complete("refused", error=(kind, text, None))

    def failed(self, kind: str, text: str, hint: str | None) -> None:
        """The turn raised (`ChatController.contain`)."""
        if kind == "interrupted":
            self._complete("interrupted")
        else:
            self._complete("failed", error=(kind, text, hint))

    def render_outcome(self, outcome: TurnOutcome, prep: TurnPrep) -> None:
        try:
            # The other front ends get this from `outcome_lines`.
            self.ctl.apply_turn_status(outcome)
        except Exception:       # a status figure must not fail a good turn
            logger.warning("turn status update failed", exc_info=True)
        if outcome.interrupted:
            self._complete("interrupted", outcome)
            return
        if outcome.result is None:
            self._complete("failed", outcome,
                           error=("crash", "the turn returned no result", None))
            return
        report = outcome.abort
        if report is not None or outcome.result.aborted:
            if report is not None and report.ctx_line:
                self.notice("session", report.ctx_line)
            self._complete("failed", outcome, error=(
                _abort_kind(outcome),
                report.reason if report is not None else outcome.result.abort_reason,
                report.hint if report is not None else None))
            return
        self._complete("completed", outcome)

    def _complete(self, status: str, outcome: TurnOutcome | None = None, *,
                  error: tuple[str, str, str | None] | None = None) -> None:
        """Emit `turn.completed`, once per turn."""
        if self.last is not None:
            return
        self.signals.hold()
        prep = self._prep
        result = outcome.result if outcome is not None else None
        payload: dict[str, Any] = {
            "turn": self._turn, "status": status,
            "text": outcome.final_text if outcome is not None else "",
            "error": dict(zip(("kind", "message", "hint"), error)) if error else None,
            # An interrupt or a crash loses the result: what was seen counts.
            "steps": result.steps if result is not None else self._step,
            "tool_calls": (outcome.tool_calls if outcome is not None
                           else len(prep.observed_calls) if prep is not None else 0),
            "files_changed": (outcome.files_changed if outcome is not None
                              else len(set(prep.changed_files)) if prep is not None
                              else 0),
            "approvals_refused": self._approvals_refused,
            "wall_s": round(outcome.ended_at - outcome.started_at if outcome is not None
                            else time.monotonic() - self._started, 3)}
        if self.ctl is not None:
            payload["cost_usd"] = round(
                self.ctl.session.session_cost_usd - self._cost_before, 6)
        if result is not None:
            payload["schema_rejects"] = result.schema_rejects
            payload["tokens"] = {"prompt": result.prompt_tokens,
                                 "completion": result.completion_tokens,
                                 "cached": result.cached_tokens}
            payload["context"] = {
                "used": (result.last_prompt_tokens
                         or round(result.final_context_pressure * outcome.num_ctx)),
                "limit": outcome.num_ctx}
        if error:
            # A raised failure was printed by the controller already.
            if outcome is not None or status == "refused":
                self._echo(f"✗ {error[1]}" + (f"\n· {error[2]}" if error[2] else ""))
        elif status == "interrupted" and outcome is not None:
            self._echo("· interrupted — partial turn saved")
        self._emit("turn.completed", **payload)
        self.last = payload
        self._in_turn = False


# -- the session around the turn ----------------------------------------------

class _BadResume(Exception):
    """`--resume` named a session that could not be loaded."""


def _mcp_servers() -> list[dict]:
    surface = mcptools.active()
    if surface is None or surface.status_fn is None:
        return []
    try:
        return [{"name": s["name"], "up": not s["down"],
                 "reason": s.get("down_reason") or None}
                for s in surface.status_fn()]
    except Exception:
        logger.debug("MCP server status failed", exc_info=True)
        return []


def _resume(ctl: ChatController, session_id: str) -> None:
    """Load a session or raise. The other front ends drop the False."""
    out = io.StringIO()
    ok = resume_into(session_id, ctl.session, Console(
        file=out, width=NOTICE_WIDTH, color_system=None, force_terminal=False))
    if not ok:
        raise _BadResume(" ".join(out.getvalue().split())
                         or f"could not resume session {session_id!r}")
    # On success `out` is a replay of old messages: history, so it is dropped.


def _session_started(sink: HeadlessSink, ctl: ChatController,
                     resumed_from: str | None) -> None:
    from luxe.buildinfo import version_string

    session, slots = ctl.session, ctl.slots
    bash = ("off" if not session.write_enabled
            else "unrestricted" if session.unrestricted_bash else "allowlisted")
    sink._emit("session.started", session_id=session.session_id,
               build=version_string(), resumed_from=resumed_from,
               ephemeral=ephemeral.is_ephemeral(), repo=session.repo_path or None,
               project_kind=session.project_kind, backend=slots.backend_name,
               model=slots.model_for("chat"),
               modes={"write": session.write_enabled, "bash": bash,
                      "web": session.web_enabled, "approve": ctl.approve,
                      "mcp": session.mcp_mode},
               mcp_servers=_mcp_servers())
    sink.release_held()


def _startup_notices(sink: HeadlessSink, ctl: ChatController) -> None:
    """What the other front ends print before the first prompt, without the
    banner and the build hint."""
    sink.print(ephemeral_notice_markup())
    sink.notice("session", profile_notice(ctl.slots))
    sink.notice("session", mcp_only_summary(ctl.session, ctl.slots))
    # Also records the origin on the status, which the turn reads.
    sink.print(model_origin_notice(ctl.slots, ctl.status))
    sink.print(fetch_execute_notice_markup(ctl.session))


def _resumable(session_id: str) -> bool:
    """Whether `--resume <session_id>` would find a conversation on disk."""
    if not session_id or ephemeral.is_ephemeral():
        return False
    try:
        loaded = session_store.load_session(session_id)
    except Exception:
        return False
    return loaded is not None and any(r.get("kind") == "user" for r in loaded[1])


def _start(sink: HeadlessSink, cfg, repo: str, languages: frozenset,
           flags: StartupFlags) -> None:
    ctl = ChatController.build(cfg, repo, languages, on_status=sink.slots_notice,
                               flags=flags, log=logger)
    sink.bind(ctl)
    ctl.start()
    wanted = flags.resume_session_id or None
    try:
        if wanted:
            _resume(ctl, wanted)
    except _BadResume:
        _session_started(sink, ctl, None)
        raise
    _session_started(sink, ctl, wanted)
    _startup_notices(sink, ctl)


def _run_turn(sink: HeadlessSink, prompt: str) -> tuple[dict, int]:
    """The one turn: its `turn.completed` payload and the exit code."""
    ctl = sink.ctl
    # The token is not reset: no earlier turn can have left it set, so one set
    # by now is a cancel, or a dead reader, from startup.
    if ctl.cancel.requested:
        return {"status": "interrupted"}, EXIT_INTERRUPTED
    sink.signals.begin_turn(ctl.cancel)
    ctl.contain("turn", ctl.run_turn, prompt, sink, sink=sink)
    sink.signals.hold()
    if sink.last is None:
        sink.failed("crash", "the turn ended without an outcome", None)
    return sink.last, _EXIT_FOR[sink.last["status"]]


def run_headless(cfg, repo: str, languages: frozenset, *, flags: StartupFlags,
                 prompt: str, writer: EventWriter,
                 echo: Callable[[str], None] | None = None,
                 signals: CancelSignals | None = None) -> int:
    """Run one turn and write its events; returns the process exit code.
    `signals`, when given, is installed already and still in its startup phase.

    Does not close `writer`. `session.result` goes out BEFORE the model is
    unloaded, which can take seconds the reader need not wait for."""
    signals = signals or CancelSignals(writer)
    sink = HeadlessSink(writer, echo=echo, signals=signals)

    def _not_started(kind: str, message: str) -> dict:
        signals.hold()
        sink.notice("session", f"✗ {message}")
        return {"status": "failed",
                "error": {"kind": kind, "message": message, "hint": None}}

    try:
        try:
            _start(sink, cfg, repo, languages, flags)
            last, code = _run_turn(sink, prompt)
        except _BadResume as e:
            last, code = _not_started("bad_resume", str(e)), EXIT_USAGE
        except KeyboardInterrupt:       # ChatCancelled is one
            signals.hold()
            last = sink.last or {"status": "interrupted"}
            code = _EXIT_FOR[last["status"]]
        except Exception as e:
            logger.exception("headless session failed outside a turn")
            kind = "backend_error" if isinstance(e, BackendError) else "crash"
            last = _not_started(kind, f"{type(e).__name__}: {e}")
            code = EXIT_FAILED
        if last["status"] == "interrupted" and signals.exit_code is not None:
            code = signals.exit_code
        sink.release_held()
        session_id = sink.ctl.session.session_id if sink.ctl is not None else ""
        sink._emit("session.result", session_id=session_id or None,
                   resumable=_resumable(session_id), exit_code=code, **last)
        if writer.dropped:
            logger.warning("headless: %d event(s) dropped, last: %s",
                           writer.dropped, writer.last_error)
        return EXIT_CONSUMER_GONE if writer.broken else code
    finally:
        if sink.ctl is not None:
            # No session notes: they cost a model call and write memory.md.
            try:
                signals.enter(CancelSignals.UNLOAD)
                sink.ctl.shutdown(None, quiet=True, notes=False)
            except KeyboardInterrupt:
                logger.debug("headless: a signal ended the wait for the unload")
            finally:
                signals.hold()
