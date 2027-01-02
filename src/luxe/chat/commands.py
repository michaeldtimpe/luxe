"""Slash-command parsing + dispatch for the chat REPL.

Commands are decoupled from the loop via a `CommandContext` carrying the
session, the slot manager, the console, and injected hooks for the heavier
features (compare, resume) that the REPL wires in.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from rich.console import Console
from rich.markup import escape

from luxe.chat import posture
from luxe.chat.session import ChatSession
from luxe.chat.slots import SlotManager

_SLOTS = ("chat", "plan", "code")


@dataclass
class CommandResult:
    handled: bool
    exit: bool = False
    # A message the front-end should run as a turn once the command returns
    # (`/retry`). Kept as data rather than a callback so both front-ends —
    # line REPL and TUI — act on it in their own turn machinery.
    submit: str = ""


@dataclass
class CommandContext:
    console: Console
    session: ChatSession
    slots: SlotManager
    on_compare: Callable[[str], None] | None = None
    on_compare_review: Callable[[str], None] | None = None
    on_resume: Callable[[str], None] | None = None
    on_git_analysis: Callable[[str, "bool | None"], None] | None = None  # (kind, deep) -> run gitkit report
    # (path|None) -> summary dict. Re-resolves the project, rebuilds the index,
    # and moves the repo lock; provided by cli.chat_cmd (it owns the lock).
    on_project: Callable[["str | None"], dict] | None = None
    # The live status-bar snapshot, so commands that invalidate it can say so
    # (`/clear` must clear ctx%/cache — they describe a conversation that's gone).
    status: object | None = None
    # This session's debug-log handle (chat/debuglog.SessionLog). `/ephemeral`
    # needs it: the handler holds debug.log open inside the directory the
    # command is about to remove, so it must be detached first.
    session_log: object | None = None
    # Run an interactive terminal program (argv) and return its exit code.
    # The TUI supplies one that suspends the app around it — a bare
    # subprocess fights the alternate screen for the tty. None = plain
    # `subprocess.call` (the line REPL owns a normal terminal).
    run_external: Callable[[list[str]], int] | None = None
    # `/ctx` with no size: (active window, ceiling) -> chosen label, "" = keep.
    # The TUI's slider; None (line REPL) = print the sizes instead.
    pick_ctx: Callable[[int, int], str] | None = None
    # This session's spoken replies (voice/control.VoiceControl).
    voice: object | None = None
    # Ask the person one question and return what was typed; None = there is
    # no terminal to ask on. Plain text, not markup.
    ask: Callable[[str], str | None] | None = None


# (command, args, description) — rendered into an auto-aligned table by _help()
# so every description starts at the same column regardless of command width.
_HELP_ROWS: list[tuple[str, str, str]] = [
    ("/help", "", "show this help"),
    ("/model", "[slot|all] [model_id]", "show slots, or repoint chat|plan|code (all = every slot)"),
    ("/backend", "[name|n]", "list configured backends (local oMLX, remote Macs, OpenRouter cloud), or switch to one"),
    ("/pull", "[repo|name] [--search q] [--yes]", "fetch model weights (mount → HF)"),
    ("/use", "<slot>", "pin the next turn to chat|plan|code"),
    ("/unload", "[--force]", "free oMLX RAM (unload resident weights) without quitting"),
    ("/idle", "[on|off|min]", "show or set the server's idle unload (server-wide, persists; oMLX)"),
    ("/drafter", "[on|off]", "show or switch the model's drafter (faster writing, more RAM; oMLX)"),
    ("/status", "", "session summary: repo, backend, model origin, usage"),
    ("/usage", "[budget <usd>]", "session spend + cap + account credits (billable backends)"),
    ("/budget", "[model|voice <usd>]", "both session budgets (metered model, paid voice), or set one"),
    ("/tools", "", "list the tools the model has THIS turn (and what's gated)"),
    ("/theme", "[preview|auto|cool|warm|mono|monokai]", "preview or switch the colour palette"),
    ("/retry", "", "re-run your last message (e.g. after /write or /ctx)"),
    ("/project", "[path]", "show, attach, or switch the project (re-indexes)"),
    ("/index", "[path]", "build the code-search index for here (or <path>)"),
    ("/doctor", "", "preflight this session: endpoint, model, index, disk, git"),
    ("/repair", "[--force]", "restart a stale local oMLX (brew replaced its tree) and wait for it"),
    ("/outage", "", "print the offline emergency card (OUTAGE.md)"),
    ("/net", "[host]", "layered network report: DNS/TCP/TLS/HTTP + backends"),
    ("/planeproxy", "[status|doctor]", "diagnose the planeproxy SSH tunnel (read-only)"),
    ("/claude", "[status|net|all]", "diagnose Claude Code: billing path, config, sessions"),
    ("/diff", "[--full] [--all]", "what this session changed (git-backed)"),
    ("/export", "[path]", "write the conversation to markdown"),
    ("/full", "", "re-show the last answer without the display cap"),
    ("/copy", "", "copy the last answer to the system clipboard"),
    ("/undo", "[n|list] [--skip] [--force]", "take back the agent's file changes, newest turn first"),
    ("/redo", "[--skip] [--force]", "put back what the last /undo took"),
    ("/ctx", "[32K…1M]", "context window: a ←/→ slider, or set a size directly"),
    ("/steps", "[n|default]", "max agent steps per turn (config default 30)"),
    ("/maxtokens", "[n|default]", "output-token cap per model call (incl. reasoning)"),
    ("/loopguard", "[on|off]", "abort a turn that repeats the same tool calls (default on)"),
    ("/frontier", "[on|off]", "hosted-model limits in one go: /steps 500, /maxtokens 16k, "
                              "/loopguard off (off = config defaults)"),
    ("/write", "", "toggle write tools (default: read-only)"),
    ("/bash", "", "toggle unrestricted shell (default: allowlisted)"),
    ("/web", "", "toggle web tools: web_fetch (+render), web_search/web_answer, and the "
                 "interactive browser web_page (needs Chromium) — default off; `--web` at startup. "
                 "web_download (save a video or file) also needs /write"),
    ("/mcp", "[off|ask|all|forget [tool]]",
     "MCP tools that change something: refused (default), ask each call, or run "
     "everything without asking, bash included; `forget` drops tools allowed for "
     "the session at a prompt. A server can demand `ask` again, never loosen it. "
     "`--mcp-approve` at startup"),
    ("/voice", "[on [female|male] [free|paid]|off|stop]",
     "speak each reply with your own speak program (site file `voice:`); free unless you "
     "say paid, which asks first. `--voice female|male` at startup"),
    ("/ephemeral", "[on|off]", "write nothing to disk: no transcript/log/notes (purges this session's)"),
    ("/verbose", "[diff|full|off]", "show full tool I/O (diffs, file contents, results)"),
    ("/reasoning", "[low|medium|high|off|default|show|hide]",
     "reasoning effort (billed per token) + live display of the model's thinking"),
    ("/debug", "", 'toggle "show everything" (verbose full + reasoning)'),
    ("/terse", "", "toggle terse model output (default ON; saves tokens)"),
    ("/compact", "", "toggle compact display (tighter on-screen output ceiling)"),
    ("/goal", "<objective> | stop",
     "autonomously run rounds until the objective is met (esc/Ctrl-C halts a "
     "running goal; `/goal stop` typed in the TUI ends it after the round)"),
    ("/plan", "<objective>", "draft a plan, then choose: save / execute / both"),
    ("/research", "<question>", "answer from the web with sources (needs /web; changes no files)"),
    ("/attach", "<path> [...]", "attach file contents to the NEXT turn (one-shot)"),
    ("/sys", "[add <rule>|list|remove <n>|clear]", "manage session-scoped system constraints"),
    ("/memory", "list|add|promote|forget|edit", "manage project memory"),
    ("/init", "[--dry-run]", "draft this repo's brief into .luxe/memory.md"),
    ("/note", "", "bank session working notes into .luxe/memory.md now"),
    ("/gitaudit", "", "audit this repo: orientation + bugs/security + structural advice"),
    ("/gitchange", "", "produce an apply-ready structural change plan for this repo"),
    ("/compare", "<task>", "run two configs side-by-side"),
    ("/compare review", "[id]", "replay a stored comparison"),
    ("/resume", "[id]", "resume a prior session (or list them)"),
    ("/clear", "", "start a fresh conversation"),
    ("/quit", "", "exit (Ctrl-D also works)"),
]

# Handlers deliberately absent from `/help`: short aliases and back-compat
# names. DECLARED, not accidental — `tests/test_chat_commands.py` asserts
# `_build_handlers()` keys ≡ the `_HELP_ROWS` names ∪ this set, so a new
# command that never made it into the help table fails the suite instead of
# shipping invisible. Add a name here only when hiding it is the intent.
_HIDDEN_COMMANDS: frozenset[str] = frozenset({
    "/exit", "/q",                                    # quit aliases
    "/pp",                                            # /planeproxy
    "/cc", "/claude-code",                            # /claude spellings
    "/git-audit", "/gaudit",                          # /gitaudit spellings
    "/git-change", "/gchange",                        # /gitchange spellings
    "/max-tokens",                                    # /maxtokens spelling
    # pre-2026-06-07 gitkit names, kept working
    "/gitsummary", "/gsum", "/gitreview", "/grev",
    "/gitrefactor", "/gref", "/gitplan", "/gplan",
})


def _degrease(line: str) -> str:
    """Strip a stray leading/trailing backtick-or-two (inline-code paste,
    e.g. `` `/ctx xlarge` `` copied from docs) plus surrounding whitespace.

    A REAL fenced code block opens with three-or-more backticks
    (```` ```python ```` or a bare ```` ``` ````) — that is prose the model
    should see verbatim, not a mis-pasted command, so 3+ leading backticks are
    left completely untouched (2026-08-24: a leading backtick ate `/ctx
    xlarge` mid-failure and the turn re-ran at the old window)."""
    s = line.strip()
    lead = len(s) - len(s.lstrip("`"))
    if lead == 0 or lead >= 3:
        return s
    s = s[lead:].lstrip()
    trail = len(s) - len(s.rstrip("`"))
    if 1 <= trail <= 2:
        s = s[: len(s) - trail].rstrip()
    return s


def is_command(line: str, *, guest: bool = False) -> bool:
    """A leading `/` is a command UNLESS the first token is not a known
    command AND looks like a filesystem path (a second `/`, or it exists on
    disk) — pasting `/Users/me/Downloads` used to error as an unknown
    command with no way to send it (2026-07-31). A path-free unknown token
    (`/writ`) still routes to dispatch so typos get the error, not the model.

    For a `guest` the disk is never looked at, because the answer would tell
    them whether a path exists: one word is always a command."""
    s = _degrease(line)
    if not s.startswith("/"):
        return False
    head = s.split()[0].lower()
    if head in _handlers():
        return True
    if guest:
        return len(s.split()) == 1 or "/" not in head[1:]
    import os
    if "/" in head[1:] or os.path.exists(os.path.expanduser(s.split()[0])):
        return False
    return True


_HANDLERS: "dict | None" = None


#: Refused in an `--mcp-only` session, aliases included: each one gives a model
#: native or web tools, or runs one that has them.
_NOT_MCP_ONLY = ("/write", "/bash", "/web", "/goal", "/init", "/gitaudit",
                 "/gitchange", "/compare", "/research")


def _handlers() -> dict:
    """Command registry, built lazily (the handler fns are defined below)."""
    global _HANDLERS
    if _HANDLERS is None:
        _HANDLERS = _build_handlers()
    return _HANDLERS


def dispatch(line: str, ctx: CommandContext) -> CommandResult:
    parts = _degrease(line).split()
    cmd = parts[0].lower()
    args = parts[1:]
    guest = ctx.session.guest
    fn = _handlers().get(cmd)
    if guest and fn is not None and not posture.command_allowed(cmd):
        ctx.console.print(f"[yellow]· {escape(posture.refusal(cmd))}[/]")
        return CommandResult(handled=True)
    if ctx.session.web_owner and (refused := posture.web_owner_refusal(cmd, args)):
        ctx.console.print(f"[yellow]· {escape(refused)}[/]")
        return CommandResult(handled=True)
    if fn is None:
        # Under pressure a typo costs a round trip through /help. Name the
        # nearest command instead (difflib, stdlib) before falling back.
        import difflib

        known = posture.GUEST_COMMANDS if guest else _handlers()
        near = difflib.get_close_matches(cmd, list(known), n=2, cutoff=0.6)
        hint = f" Did you mean {' or '.join(near)}?" if near else ""
        ctx.console.print(f"[yellow]Unknown command {escape(cmd)}.{hint} "
                          "Try /help.[/]")
        return CommandResult(handled=True)
    if ctx.session.mcp_only and any(fn is _handlers()[c] for c in _NOT_MCP_ONLY):
        ctx.console.print(
            f"[yellow]· {escape(cmd)} is refused: this session was started with "
            "--mcp-only, so the model has only the attached MCP and --ref tools. "
            "That is fixed; start a session without the flag instead.[/]")
        return CommandResult(handled=True)
    if guest:
        fn = {"/tools": _guest_tools, "/theme": _guest_theme}.get(cmd, fn)
    return fn(args, ctx)


def _build_handlers() -> dict:
    # Group modules imported HERE, not at module scope: each one imports
    # CommandContext/CommandResult/_usage back from this module, and the
    # registry is built lazily anyway (`_handlers()`), so the function-local
    # import keeps the dependency one-directional at import time.
    from luxe.chat import (
        cmd_agentic,
        cmd_diag,
        cmd_idle,
        cmd_models,
        cmd_project,
        cmd_toggles,
        cmd_transcript,
        cmd_undo,
        cmd_voice,
    )

    return {
        "/help": _help,
        "/model": cmd_models._model,
        "/backend": cmd_models._backend,
        "/pull": cmd_models._pull,
        "/unload": cmd_models._unload,
        "/idle": cmd_idle._idle,
        "/drafter": cmd_models._drafter,
        "/status": cmd_diag._status,
        "/usage": cmd_diag._usage_cmd,
        "/budget": cmd_diag._budget_cmd,
        "/voice": cmd_voice._voice,
        "/tools": cmd_diag._tools,
        "/theme": cmd_toggles._theme,
        "/retry": _retry,
        "/project": cmd_project._project,
        "/index": cmd_project._index_cmd,
        "/doctor": cmd_diag._doctor,
        "/repair": cmd_diag._repair,
        "/outage": cmd_diag._outage,
        "/init": cmd_project._init,
        "/note": cmd_project._note,
        "/diff": cmd_transcript._diff,
        "/export": cmd_transcript._export,
        "/full": cmd_transcript._full,
        "/use": cmd_toggles._use,
        "/ctx": cmd_toggles._ctx,
        "/steps": cmd_toggles._steps,
        "/maxtokens": cmd_toggles._maxtokens,
        "/max-tokens": cmd_toggles._maxtokens,
        "/loopguard": cmd_toggles._loopguard,
        "/frontier": cmd_toggles._frontier,
        "/write": cmd_toggles._write,
        "/bash": cmd_toggles._bash_mode,
        "/web": cmd_toggles._web_mode,
        "/mcp": cmd_toggles._mcp,
        "/ephemeral": cmd_toggles._ephemeral,
        "/verbose": cmd_toggles._verbose,
        "/reasoning": cmd_toggles._reasoning,
        "/debug": cmd_toggles._debug,
        "/terse": cmd_toggles._terse,
        "/compact": cmd_toggles._compact_mode,
        "/goal": cmd_agentic._goal,
        "/plan": cmd_agentic._plan,
        "/research": cmd_agentic._research,
        "/attach": cmd_agentic._attach,
        "/sys": cmd_agentic._sys,
        "/memory": cmd_project._memory,
        "/gitaudit": cmd_project._gitaudit,
        "/git-audit": cmd_project._gitaudit,
        "/gaudit": cmd_project._gitaudit,
        "/gitchange": cmd_project._gitchange,
        "/git-change": cmd_project._gitchange,
        "/gchange": cmd_project._gitchange,
        # back-compat aliases → the two merged commands
        "/gitsummary": cmd_project._gitaudit, "/gsum": cmd_project._gitaudit,
        "/gitreview": cmd_project._gitaudit, "/grev": cmd_project._gitaudit,
        "/gitrefactor": cmd_project._gitaudit, "/gref": cmd_project._gitaudit,
        "/gitplan": cmd_project._gitchange, "/gplan": cmd_project._gitchange,
        "/compare": cmd_project._compare,
        "/resume": _resume,
        "/clear": _clear,
        "/copy": cmd_transcript._copy,
        "/undo": cmd_undo._undo,
        "/redo": cmd_undo._redo,
        "/net": cmd_diag._net,
        "/planeproxy": cmd_diag._planeproxy,
        # short alias (listed under /planeproxy in /help)
        "/pp": cmd_diag._planeproxy,
        "/claude": cmd_diag._claude,
        # short + long aliases (listed under /claude in /help)
        "/cc": cmd_diag._claude,
        "/claude-code": cmd_diag._claude,
        "/quit": _quit,
        "/exit": _quit,   # hidden alias (not listed in /help)
        "/q": _quit,      # hidden quick-exit alias
    }


def _usage(ctx: CommandContext, name: str) -> CommandResult:
    """Print a command's usage line straight out of `_HELP_ROWS`.

    The help table's `args` cell IS the usage string, so a handler that spells
    its own can drift from `/help` without anything noticing. Only for commands
    whose entire usage is that cell — the subcommand-specific lines
    (`/sys add <rule>`, `/memory promote <id>`, `/goal <objective>  ·  /goal
    stop`, …) say something the table cannot express and stay hand-written.
    """
    args = next((a for cmd, a, _ in _HELP_ROWS if cmd == name), "")
    ctx.console.print(f"[yellow]Usage: {name} {escape(args)}[/]" if args
                      else f"[yellow]Usage: {name}[/]")
    return CommandResult(handled=True)


def _help(args, ctx: CommandContext) -> CommandResult:
    from rich.markup import escape
    from rich.table import Table

    guest = ctx.session.guest
    if guest:
        ctx.console.print(f"[yellow]· {posture.RECORDED_NOTICE}[/]")
    ctx.console.print("[bold]luxe chat commands[/]")
    # box=None + a sized command column → descriptions line up in one column.
    table = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2, 0, 0))
    table.add_column("command", no_wrap=True)
    table.add_column("description", overflow="fold")
    for name, cmd_args, desc in _HELP_ROWS:
        if guest:
            if not posture.command_allowed(name):
                continue
            desc = posture.GUEST_HELP.get(name, desc)
        elif ctx.session.web_owner:
            if posture.web_owner_refusal(name.split()[0], []):
                continue
            cmd_args, desc = posture.WEB_OWNER_HELP.get(name, (cmd_args, desc))
        sig = f"[cyan]{name}[/]"
        if cmd_args:
            # escape literal []-placeholders so Rich doesn't eat them as markup
            sig += f" [dim]{escape(cmd_args)}[/]"
        table.add_row(sig, escape(desc))
    ctx.console.print(table)
    if not guest:
        ctx.console.print(_HELP_OPENROUTER)
    return CommandResult(handled=True)


def _guest_tools(args, ctx: CommandContext) -> CommandResult:
    """`/tools` in a guest session. The ordinary one lists the native tools and
    names the switches and MCP servers of the host."""
    from luxe.chat import refs

    attached = {d.name for d in refs.tools()[0]}
    for name, why in posture.GUEST_TOOLS.items():
        if name in attached or name == "update_ledger":
            ctx.console.print(f"  [cyan]{name}[/] [dim]{escape(why)}[/]")
    ctx.console.print("[dim]This session is chat only: the model has no file, "
                      "shell, git, web or MCP tool.[/]")
    return CommandResult(handled=True)


def _guest_theme(args, ctx: CommandContext) -> CommandResult:
    """`/theme [name]` in a guest session. The ordinary one saves the choice as
    the operator's default."""
    from luxe.chat import theme as theme_mod

    choices = theme_mod.list_palettes()
    name = args[0].lower() if args else ""
    if name not in choices:
        ctx.console.print(f"Palettes: {', '.join(choices)} "
                          f"[dim](now {theme_mod.active_palette()}; /theme <name>)[/]")
        return CommandResult(handled=True)
    theme_mod.set_palette(name)
    ctx.console.print(f"[green]✓[/] palette → [cyan]{name}[/] [dim](this session only)[/]")
    return CommandResult(handled=True)


# The cloud backend is opt-in and billable, so /help says how to reach it and
# what bounds it — the commands above don't name it on their own.
_HELP_OPENROUTER = (
    "\n[bold]OpenRouter (cloud, billable)[/]\n"
    "  [cyan]luxe chat --backend openrouter[/] [dim]or[/] [cyan]/backend openrouter[/]"
    " [dim]— opt in per session; key from OPENROUTER_API_KEY[/]\n"
    "  [cyan]/model[/] [dim]lists the shortlist ·[/] [cyan]/model find <text>[/]"
    " [dim]searches the live catalog ·[/] [cyan]/model all <id>[/] [dim]pins one[/]\n"
    "  [cyan]/usage[/] [dim]spend vs the hard cap (budget_usd) ·[/]"
    " [cyan]/budget model <usd>[/] [dim]sets it for this session[/]\n"
    "  [cyan]/reasoning low|medium|high[/] [dim]— reasoning tokens are billed;"
    " the backend defaults to low[/]\n"
    "  [cyan]/frontier[/] [dim]— long autonomous turns for a strong hosted model[/]"
)


def _retry(args, ctx: CommandContext) -> CommandResult:
    """Re-run the last user message — the natural follow-up to `/write`,
    `/ctx`, `/model`, or a turn that failed."""
    last = next((t.user for t in reversed(ctx.session.turns) if t.user), "")
    if not last:
        ctx.console.print("[yellow]Nothing to retry yet.[/]")
        return CommandResult(handled=True)
    preview = last if len(last) <= 60 else last[:59] + "…"
    ctx.console.print(f"[dim]· retrying:[/] {escape(preview)}")
    return CommandResult(handled=True, submit=last)


def _resume(args, ctx: CommandContext) -> CommandResult:
    if ctx.on_resume is None:
        ctx.console.print("[yellow]resume unavailable.[/]")
        return CommandResult(handled=True)
    ctx.on_resume(args[0] if args else "")
    return CommandResult(handled=True)


def _clear(args, ctx: CommandContext) -> CommandResult:
    """Start a fresh conversation: drop the turns AND the per-turn status.

    The status bar's `ctx N%` / `cache` describe the conversation that just went
    away; leaving them up made a cleared session look full (reported 2026-07-30).
    The window size and mode flags survive — those are settings, not history.

    Everything else that carries the old conversation into the next prompt
    goes too: the working-state ledger (injected as `<working_state>` every
    turn), the drafted `/plan`, and any pending plan/goal. A kind="clear"
    transcript record marks the cut so `/resume` of this session restores
    only what came after it — before, `/clear` wrote nothing and a resume
    brought the "cleared" conversation straight back.
    """
    from luxe.memory import session as session_store
    from luxe.state import ledger as ledger_mod

    s = ctx.session
    s.turn_offset += len(s.turns)
    s.turns.clear()
    s.pinned_slot = None
    s.attachments.clear()
    s.consumed_attachments = []
    # The history a pending /undo note corrects is gone with the clear.
    s.undo_notes = []
    s.consumed_undo_notes = []
    s.plan_text = ""
    s.plan_pending = None
    s.research_pending = None
    s.goal = ""
    s.goal_active = False
    s.goal_round = 0
    if s.session_id:
        ledger_mod.reset(s.session_id)
        session_store.append_turn(s.session_id, "clear")
    reset_turn_status(ctx.status)
    ctx.console.print("[dim]· conversation cleared[/]")
    return CommandResult(handled=True)


def reset_turn_status(status) -> None:
    """Zero the turn-derived status fields (context pressure, resident prompt
    size, timings, step count). Keeps slot/model/num_ctx: they still apply."""
    if status is None:
        return
    for field, value in (("ctx_pressure", 0.0), ("prompt_tokens", 0),
                         ("steps", 0), ("wall_s", 0.0), ("tok_per_s", 0.0),
                         ("has_turn", False), ("session_prompt_tokens", 0),
                         ("session_completion_tokens", 0)):
        if hasattr(status, field):
            setattr(status, field, value)


def _quit(args, ctx: CommandContext) -> CommandResult:
    return CommandResult(handled=True, exit=True)


# The /attach caps moved to cmd_agentic.py with their handler; they are still
# reachable as `commands.ATTACH_MAX_*` (the tests read them there). Lazy, via
# module __getattr__, because cmd_agentic imports THIS module — a top-level
# import back would make the direction circular.
_REEXPORTED_FROM = {
    "ATTACH_MAX_FILE_BYTES": "cmd_agentic",
    "ATTACH_MAX_TOTAL_BYTES": "cmd_agentic",
}


def __getattr__(name: str):
    mod = _REEXPORTED_FROM.get(name)
    if mod is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    return getattr(importlib.import_module(f"luxe.chat.{mod}"), name)
