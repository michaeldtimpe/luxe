"""Startup path for `luxe chat` / `luxe code`: resolve → index → lock → run.

Lifted verbatim out of `cli.py` 2026-08-04. `cli.chat_cmd` / `cli.code_cmd`
are thin Click shells over `_run_interactive`; the option list they share lives
here too, so the two postures cannot drift apart.

The handful of names this reaches back into `cli` for (`_chat_cfg`,
`_default_mcp_config_hint`, `_languages_from_paths`, `_select_backend`)
are imported INSIDE the functions that use them. `cli` imports this module at
module level (from `cli/chat.py`), so a top-level import back would be circular
— and the late binding reads the `luxe.cli` package attributes at call time. Since
the 2026-09-26 package split those are re-exports of `luxe.cli._common`, so
`_chat_cfg`'s own lookup of `_default_chat_config` is patched at
`luxe.cli._common`.
(Repo resolution now comes from `luxe.gitclone.resolve_repo` at module level
— moved out of `cli` 2026-08-05, deferred-list #6.)
"""

from __future__ import annotations

import math
import os
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import click
from click.core import ParameterSource
from rich.console import Console
from rich.markup import escape

from luxe import ephemeral as eph
from luxe import spec_resolver
from luxe import textfmt
from luxe.gitclone import resolve_repo

if TYPE_CHECKING:
    from luxe.chat.events import EventWriter
    from luxe.chat.headless import CancelSignals


def _served_by_textual() -> bool:
    """A `luxe webui` child: textual-serve sets TEXTUAL_DRIVER and reads
    stdout as its own protocol."""
    return os.environ.get("TEXTUAL_DRIVER") == "textual.drivers.web_driver:WebDriver"


# Own Console instance (cli has its own). Rich resolves `sys.stdout` at write
# time, so CliRunner capture works the same through either. Served to a browser,
# notices go to stderr: textual-serve fails the session unless its marker is in
# the first 10 stdout lines, and wrapped notices on a narrow screen exceed that.
console = Console(stderr=_served_by_textual())


# Chat startup index bounds. The root is user-chosen, and `luxe chat --repo ~`
# means ~1M files / 56k source candidates: 210s of tokenizing and tree-sitter
# parsing before the first prompt (measured 2026-07-30). A project directory is
# nowhere near these caps, so they only bite when you point luxe at a home
# directory — and when they do, startup SAYS so.
_INDEX_MAX_FILES = int(os.environ.get("LUXE_INDEX_MAX_FILES", "8000"))
_INDEX_MAX_MB = int(os.environ.get("LUXE_INDEX_MAX_MB", "96"))


def _build_chat_indexes(repo_path: str):
    """Build the BM25 + symbol indexes from ONE bounded scan, with progress.

    Chat-only: `luxe maintain` and the benchmarks keep calling the builders
    directly (unbounded walk, byte-identical). Returns (bm25, symbol_index, scan)
    — the scan is reused for language detection instead of walking again.
    """
    from luxe import fswalk
    from luxe import search as search_mod
    from luxe import symbols as symbols_mod

    extensions = frozenset(search_mod._DEFAULT_EXTENSIONS) | frozenset(
        ext for exts in symbols_mod._LANGUAGE_EXTENSIONS.values() for ext in exts)

    t0 = time.time()
    with console.status("[dim]· Indexing repository for search "
                        "(model loads on first turn)…[/]") as status:
        scan = fswalk.scan_source_files(
            repo_path, extensions=extensions,
            max_files=_INDEX_MAX_FILES,
            max_total_bytes=_INDEX_MAX_MB * 1024 * 1024,
            use_git=os.environ.get("LUXE_INDEX_NO_GIT") != "1",
            on_progress=lambda n: status.update(
                f"[dim]· Scanning… {n} files[/]"),
        )
        status.update(f"[dim]· Indexing {scan.count} files (bm25)…[/]")
        bm25 = search_mod.build_bm25_index(repo_path, files=scan.paths)
        sym_idx = symbols_mod.build_symbol_index(
            repo_path, files=scan.paths,
            on_progress=lambda n: status.update(
                f"[dim]· Indexing symbols… {n}/{scan.count} files[/]"),
        )

    how = "git-tracked" if scan.used_git else "walked"
    console.print(f"[dim]  indexed {len(bm25.paths)} files · "
                  f"{len(sym_idx.symbols)} symbols · {how} · "
                  f"{time.time() - t0:.1f}s[/]")
    if scan.truncated:
        # Never a silent cap: name the limit, the consequence, and both escapes.
        console.print(
            f"[yellow]· index truncated at the {scan.truncated}[/] [dim]— "
            f"`bm25_search`/`find_symbol` see the {scan.count} shallowest files "
            f"under {repo_path}, not the whole tree. Chat from a project "
            f"directory (git-tracked files only, ~1s), or raise "
            f"LUXE_INDEX_MAX_FILES / LUXE_INDEX_MAX_MB.[/]")
    return bm25, sym_idx, scan


# Home-relative display path (`~/Downloads/luxe`). Local name kept: `cli`
# re-exports `_tilde` and the startup messages below read better with it.
_tilde = textfmt.tilde


def _resolve_theme_name(flag: str | None) -> str:
    """Chat palette precedence: `--theme` → `LUXE_THEME` → persisted `/theme`
    choice (`~/.luxe/theme`) → `auto`.

    `auto` tracks the user's ACTIVE YASL/statusline theme (chat.sdd; the
    `--theme` help text says the same). The curated luxe palettes are OPT-IN —
    shipping `cool` as the default silently overrode the user's own theme
    (reported 2026-07-29). `/theme <name>` persists (2026-07-30), so a chosen
    palette survives across sessions without a flag or env var.
    """
    explicit = flag or os.environ.get("LUXE_THEME")
    if explicit:
        return explicit
    try:
        from luxe.chat import theme as theme_mod
        return theme_mod.load_preference() or "auto"
    except Exception:
        return "auto"


def _check_ctx(_ctx, _param, value: str | None) -> str | None:
    from luxe.chat.session import resolve_ctx
    if value is not None and resolve_ctx(value) is None:
        raise click.BadParameter(f"{value!r} is not a size like 256K or 1M")
    return value


def _check_usd(_ctx, _param, value: float | None) -> float | None:
    if value is not None and not (math.isfinite(value) and value >= 0):
        raise click.BadParameter("must be a dollar amount, 0 or more")
    return value


def _shared_chat_options(f):
    """Click options shared by `luxe chat` and `luxe code`. One list, two
    commands: the postures differ (project requirement, write default), the
    option surface must not drift."""
    opts = [
        click.option("--repo", "repo", default=".",
                     help="Where to work (default: cwd). Resolves UP to the "
                          "enclosing git root / project; a directory that is "
                          "neither starts an unindexed chat session."),
        click.option("-p", "--print", "print_prompt", default=None,
                     metavar="TEXT",
                     help="Answer this one message and exit: no screen, nobody "
                          "is asked anything. `-p -` reads it from stdin. Only "
                          "the answer goes to stdout, all else to stderr. Exit "
                          "codes: 0 answered, 1 failed, 2 usage or setup, 3 "
                          "repo busy, 4 spend cap, 5 reader gone, 130 "
                          "interrupted (SIGINT), 143 terminated (SIGTERM)."),
        click.option("--output", "output_mode", default=None,
                     type=click.Choice(["text", "json", "stream-json"]),
                     help="What -p writes to stdout: `text` (default) = the "
                          "answer, `json` = one result object, `stream-json` = "
                          "one JSON event per line as the turn runs."),
        click.option("--config", "config_path", default=None,
                     help="Path to config YAML (default: configs/chat.yaml)"),
        click.option("--resume", "resume_session_id", default=None,
                     help="Resume a prior chat session by id"),
        click.option("--backend", "backend_name", default=None,
                     help="Start on this configured backend (a `backends:` "
                          "entry name, e.g. openrouter). Chat-only; default = the "
                          "entry marked default. Includes `openrouter`, a "
                          "cloud, metered, opt-in backend with a hard "
                          "session budget; its `default_model:` "
                          "applies only when you don't "
                          "set one."),
        click.option("--chat-model", default=None,
                     help="Override the chat-slot model"),
        click.option("--plan-model", default=None,
                     help="Override the plan-slot model"),
        click.option("--code-model", default=None,
                     help="Override the code-slot model"),
        click.option("--keep-loaded", is_flag=True, default=False,
                     help="Skip the post-session model unload."),
        click.option("--dev", "dev_mode", is_flag=True, default=False,
                     help="Start in dev mode: write tools + unrestricted shell "
                          "ON (equivalent to /write + /bash)."),
        click.option("--write", "write", is_flag=True, default=False,
                     help="Start with write tools ON (equivalent to /write); "
                          "`luxe code` always does."),
        click.option("--bash", "bash", is_flag=True, default=False,
                     help="Start with the shell unrestricted (equivalent to "
                          "/bash). Needs write tools on. Each call still asks "
                          "first, so with -p it is refused unless you add "
                          "--approve off, or --mcp-approve all with --mcp."),
        click.option("--web", "start_web", is_flag=True, default=False,
                     help="Start with web tools ON (equivalent to /web): "
                          "web_fetch, plus web_search / web_answer when "
                          "their provider keys are configured, and "
                          "web_page (interactive open/click/type) when "
                          "Chromium is installed."),
        click.option("--verbose", "startup_verbose", default=None,
                     type=click.Choice(["off", "diff", "full"]),
                     help="Set tool-output verbosity at startup."),
        click.option("--show-reasoning", "startup_show_reasoning",
                     is_flag=True, default=False,
                     help="Stream the model's reasoning live from startup."),
        click.option("--no-terse", "startup_no_terse", is_flag=True,
                     default=False,
                     help="Disable terse model output (terse is ON by default)."),
        click.option("--debug", "startup_debug", is_flag=True, default=False,
                     help="Show everything: verbose full + reasoning."),
        click.option("--compact", "startup_compact", is_flag=True,
                     default=False,
                     help="Compact display: tighter on-screen output ceiling."),
        click.option("--theme", "theme_name", default=None,
                     help="Curated luxe color palette: auto|cool|warm|mono|monokai "
                          "(default: auto)."),
        click.option("--ctx", "ctx_tier", default=None,
                     callback=_check_ctx, metavar="SIZE",
                     help="Start with this context window: 32K, 64K, 128K, "
                          "256K and on in 128K steps to 1M, or a token count "
                          "(clamped per-turn to the box/model ceiling, same "
                          "as /ctx)."),
        click.option("--frontier", "frontier", is_flag=True, default=False,
                     help="Start with /frontier on: 500 steps, 16k output "
                          "tokens per call, loop guard off."),
        click.option("--voice", "voice", default=None,
                     type=click.Choice(["female", "male"]),
                     help="Start with /voice on: speak each reply with your own "
                          "speak program (site file `voice:`). Free voice only; "
                          "paid is `/voice on paid`, which asks first. Not with -p."),
        click.option("--voice-budget", "voice_budget_usd", default=None,
                     type=float, callback=_check_usd, metavar="USD",
                     help="This session's budget for PAID voice (default: the "
                          "site file's, else 10.00). Same as /budget voice. "
                          "Not with -p."),
        click.option("--budget", "budget_usd", default=None,
                     type=float, callback=_check_usd, metavar="USD",
                     help="This session's budget for a metered model backend "
                          "(default: its `budget_usd`, 20.00 as shipped). Same "
                          "as /budget model. Voice money is counted apart."),
        click.option("--mcp", "mcp_servers", multiple=True,
                     help="Connect this MCP server from the MCP config at "
                          "startup (repeatable). Chat-only; tools matching the "
                          "server's `gate_tools` need /mcp ask|all."),
        click.option("--mcp-config", "mcp_config_path", default=None,
                     help="Path to the MCP config YAML for --mcp "
                          "(default: configs/mcp.yaml)."),
        click.option("--mcp-read-only", is_flag=True, default=False,
                     help="Drop `gate_tools`-matching MCP tools entirely — "
                          "inspection surface only, whatever /mcp says."),
        click.option("--mcp-only", "mcp_only", is_flag=True, default=False,
                     help="Offer the model ONLY the attached MCP tools (and "
                          "--ref tools): no file, search, git, shell, web or "
                          "diagnostic tool, in every mode, for the whole "
                          "session. Needs --mcp; `luxe chat` only."),
        click.option("--mcp-approve", "mcp_approve", default=None,
                     type=click.Choice(["off", "ask", "all"]),
                     help="Start with /mcp in this mode: `off` (default) "
                          "refuses `gate_tools`-matching MCP tools, `ask` asks "
                          "before each call, `all` answers every approval "
                          "prompt yes, bash included, except for tools in "
                          "the server's `always_ask`. Needs --mcp."),
        click.option("--approve", "approve", default="gated",
                     type=click.Choice(["gated", "all", "off"]),
                     help="Ask before each mutating call: `gated` (default) = "
                          "gated MCP tools and unrestricted bash; `all` "
                          "= every bash call too; `off` = never ask. With no "
                          "terminal to ask on, the call is refused. `/mcp all` "
                          "answers every prompt yes for the session, except "
                          "for `always_ask` tools."),
        click.option("--ref", "refs", multiple=True,
                     help="Attach this folder read-only as reference material "
                          "(repeatable): ref_list / ref_read / ref_grep."),
        click.option("--guard", "guard_path", default=None,
                     help="JSON file of calls to refuse outright, without "
                          "asking (chat/guard.py). Unreadable or empty = the "
                          "session does not start."),
        click.option("--guest", "guest", is_flag=True, default=False,
                     help="A chat to serve to somebody else: no file, shell, git, "
                          "web or MCP tools, a short list of commands, an empty "
                          "private folder as its root, and none of this "
                          "machine's notes or settings in the prompt. Nothing "
                          "typed in the session changes that. Recorded like any "
                          "session, and says so. `luxe chat` only."),
        click.option("--web-owner", "web_owner", is_flag=True, default=False,
                     help="Your own chat, served to your browser: an ordinary "
                          "session in which write tools, the shell and gated "
                          "MCP tools cannot be turned on, and commands that act "
                          "on this machine are refused. Nothing typed in the "
                          "session changes that. `luxe chat` only."),
        click.option("--guest-ref", "guest_ref", default=None, metavar="ID",
                     help="With --guest or --web-owner: an opaque id stored with the recorded "
                          "session (at most 64 of A-Z a-z 0-9 _ -). Not a "
                          "secret: never pass a token."),
        click.option("--ephemeral", "ephemeral", is_flag=True, default=False,
                     help="Leave nothing behind: no ~/.luxe/sessions/<id>/ "
                          "(transcript, debug.log), no run events, no writes "
                          "to the repo's .luxe/memory.md. Cannot be resumed "
                          "and has no post-hoc diagnostics. Does NOT affect "
                          "the write tools — /write still gates those."),
    ]
    for opt in reversed(opts):
        f = opt(f)
    return f


class _StartupExit(SystemExit):
    """A startup failure already printed for a person, carrying what a one-shot
    run's `session.result` says about it."""

    def __init__(self, code: int, kind: str, message: str,
                 hint: str | None = None) -> None:
        super().__init__(code)
        self.kind, self.message, self.hint = kind, message, hint


class _OneShot(NamedTuple):
    """`-p`: the prompt, the writer that owns the real stdout, and the SIGINT
    and SIGTERM handling."""
    prompt: str
    writer: EventWriter
    signals: CancelSignals


#: The startup flag that does what a slash command does, for the `-p` refusal.
_FLAG_FOR = {
    "/write": "--write", "/bash": "--bash", "/web": "--web",
    "/ctx": "--ctx SIZE", "/frontier": "--frontier",
    "/mcp": "--mcp-approve MODE", "/backend": "--backend NAME",
    "/model": "--chat-model, --plan-model or --code-model",
    "/project": "--repo PATH", "/resume": "--resume ID",
    "/ephemeral": "--ephemeral", "/verbose": "--verbose LEVEL",
    "/reasoning": "--show-reasoning", "/terse": "--no-terse",
    "/budget": "--budget USD", "/debug": "--debug", "/compact": "--compact", "/theme": "--theme NAME",
}


def _run_interactive(*, print_prompt: str | None = None,
                     output_mode: str | None = None, **options) -> None:
    """Body of `luxe chat` / `luxe code`: a session for a person, or with `-p`
    one turn for a script (exits with its code)."""
    _check_posture(options, print_prompt)
    if print_prompt is not None:
        sys.exit(_run_one_shot(print_prompt, output_mode or "text", options))
    if output_mode is not None:
        raise click.UsageError("--output needs -p: it is the format of a one-shot answer")
    _run_session(**options)


#: Option -> how its flag is spelled, for everything `--guest` refuses.
_NOT_GUEST = {
    "start_write": "luxe code", "write": "--write", "bash": "--bash",
    "dev_mode": "--dev", "start_web": "--web", "mcp_servers": "--mcp",
    "mcp_only": "--mcp-only", "mcp_approve": "--mcp-approve",
    "resume_session_id": "--resume", "refs": "--ref", "ephemeral": "--ephemeral",
}


#: The same for `--web-owner`.
_NOT_WEB_OWNER = {
    "start_write": "luxe code", "guest": "--guest", "write": "--write",
    "bash": "--bash", "dev_mode": "--dev",
}


def _check_posture(options: dict, print_prompt: str | None) -> None:
    """`--guest` and `--web-owner` against flags that contradict them, and
    `--guest-ref` (exit 2)."""
    from luxe.chat import posture

    if options.get("web_owner"):
        _check_web_owner(options, print_prompt)
    elif options.get("guest"):
        _check_guest(options, print_prompt)
    elif options.get("guest_ref") is not None:
        raise click.UsageError("--guest-ref needs --guest or --web-owner")
    ref = options.get("guest_ref")
    if ref is not None and not posture.valid_ref(ref):
        raise click.UsageError(
            "--guest-ref takes 1 to 64 characters of A-Z a-z 0-9 _ -")


def _check_web_owner(options: dict, print_prompt: str | None) -> None:
    clash = [flag for name, flag in _NOT_WEB_OWNER.items() if options.get(name)]
    if print_prompt is not None:
        clash.append("-p")
    if options.get("mcp_approve") == "all":
        clash.append("--mcp-approve all")
    if clash:
        raise click.UsageError(
            f"--web-owner cannot be combined with {', '.join(clash)}")
    if options.get("mcp_servers") and not options.get("mcp_read_only"):
        raise click.UsageError("--web-owner takes --mcp only with --mcp-read-only: "
                               "gated MCP tools change other systems")


def _check_guest(options: dict, print_prompt: str | None) -> None:
    clash = [flag for name, flag in _NOT_GUEST.items()
             if options.get(name) not in (None, False, ())]
    ctx = click.get_current_context(silent=True)
    source = ctx.get_parameter_source("repo") if ctx is not None else None
    if options.get("repo", ".") != "." or source is ParameterSource.COMMANDLINE:
        clash.append("--repo")
    if print_prompt is not None:
        clash.append("-p")
    if clash:
        raise click.UsageError(f"--guest cannot be combined with {', '.join(clash)}")


def _claim_stdout() -> int:
    """Keep the real stdout for the event writer and send everything else that
    prints (this console, cli's, the loop's bare `print`, child processes) to
    stderr. Returns the private descriptor, which children do not inherit.

    Never undone: the process is one-shot, and anything printed during its
    exit would land after `session.result`."""
    from luxe.chat.headless import EXIT_CONSUMER_GONE

    try:
        if sys.stdout is not None:
            sys.stdout.flush()
        private = os.dup(1)
    except OSError:
        click.echo("✗ stdout is closed, so -p has nowhere to answer", err=True)
        sys.exit(EXIT_CONSUMER_GONE)
    if sys.stderr is None:      # started with stderr closed
        sys.stderr = open(os.devnull, "w")
    os.dup2(sys.stderr.fileno(), 1)
    sys.stdout = sys.stderr
    return private


def _one_shot_prompt(text: str) -> str:
    """The `-p` message. Stdin is read for `-p -` ONLY: an inherited pipe that
    nobody writes to would hang every other run."""
    from luxe.chat import commands as cmd

    if text == "-":
        text = (sys.stdin.buffer.read().decode("utf-8", "replace").rstrip()
                if sys.stdin is not None else "")
    if not text.strip():
        raise click.UsageError("-p needs a message, and this one is empty")
    if cmd.is_command(text):
        name = cmd._degrease(text).split()[0].lower()
        flag = _FLAG_FOR.get(name)
        raise click.UsageError(
            f"-p takes a message, not a slash command: {name} "
            + (f"is the flag {flag} here" if flag else "has no flag for -p"))
    return text


def _run_one_shot(prompt: str, output: str, options: dict) -> int:
    """Claim stdout, run the session, and end the stream with `session.result`
    even when startup fails. (The writer ignores anything after the first
    `session.result`, so the runner's own one always stands.)"""
    from luxe.chat.events import EventWriter
    from luxe.chat.headless import EXIT_FAILED, EXIT_INTERRUPTED, CancelSignals

    if _served_by_textual():
        raise click.UsageError("-p has no screen to show in a browser")
    writer = EventWriter(_claim_stdout(), output)
    signals = CancelSignals(writer)

    def _failed(code: int, kind: str, message: str, hint: str | None = None) -> None:
        signals.hold()
        writer.emit("session.result", session_id=None, resumable=False,
                    exit_code=code, status="failed",
                    error={"kind": kind, "message": message, "hint": hint})

    try:
        signals.install()
        return _run_session(
            one_shot=_OneShot(_one_shot_prompt(prompt), writer, signals), **options)
    except KeyboardInterrupt:       # a signal before there was a session
        signals.hold()
        code = signals.exit_code or EXIT_INTERRUPTED
        click.echo("· interrupted", err=True)
        writer.emit("session.result", session_id=None, resumable=False,
                    exit_code=code, status="interrupted")
        return code
    except click.ClickException as e:
        _failed(e.exit_code, "usage", e.format_message())
        raise
    except _StartupExit as e:
        _failed(e.code, e.kind, e.message, e.hint)
        raise
    except SystemExit as e:
        # Printed by a helper outside this file; its cause, if any, is the text.
        _failed(e.code if isinstance(e.code, int) else EXIT_FAILED, "startup",
                str(e.__context__ or "startup stopped; the reason is on stderr"))
        raise
    except Exception as e:
        _failed(EXIT_FAILED, "crash", f"{type(e).__name__}: {e}")
        raise
    finally:
        writer.close()


def _load_cfg(config_path: str | None, *, one_shot: bool):
    """The chat config. An unreadable one is exit 2 for a script, which cannot
    tell a traceback's exit 1 from a failed turn."""
    # Late, and from `cli` on purpose: see the module docstring.
    from luxe.cli import _chat_cfg

    try:
        return _chat_cfg(config_path)
    except Exception as e:
        if not one_shot:
            raise
        message = f"cannot load the chat config: {type(e).__name__}: {e}"
        console.print(f"[red]✗ {escape(message)}[/]")
        raise _StartupExit(2, "config", message) from e


def _start_on_backend(cfg, name: str | None) -> None:
    """`--backend <name>` picks the startup endpoint by re-flagging the config's
    default entry (chat-only; SlotManager reads default_backend_name())."""
    from luxe.cli import _select_backend

    try:
        _select_backend(cfg, name)
    except SystemExit as e:
        raise _StartupExit(e.code, "config", f"unknown backend {name!r}",
                           "configured: " + ", ".join(cfg.backend_entries())) from None


def _run_session(
    *, require_project: bool, start_write: bool,
    repo: str, config_path: str | None, resume_session_id: str | None,
    backend_name: str | None,
    chat_model: str | None, plan_model: str | None, code_model: str | None,
    keep_loaded: bool, dev_mode: bool, start_web: bool = False,
    startup_verbose: str | None, startup_show_reasoning: bool,
    startup_no_terse: bool, startup_debug: bool, startup_compact: bool,
    theme_name: str | None,
    ctx_tier: str | None = None,
    frontier: bool = False,
    mcp_servers: tuple[str, ...] = (),
    mcp_config_path: str | None = None,
    mcp_read_only: bool = False,
    mcp_approve: str | None = None,
    mcp_only: bool = False,
    ephemeral: bool = False,
    approve: str = "gated",
    refs: tuple[str, ...] = (),
    guard_path: str | None = None,
    write: bool = False, bash: bool = False,
    voice: str | None = None, voice_budget_usd: float | None = None,
    budget_usd: float | None = None,
    one_shot: _OneShot | None = None,
    guest: bool = False, guest_ref: str | None = None,
    web_owner: bool = False,
) -> int:
    """Startup, the session and teardown, whichever front end draws it. The
    process exit code: 0, or a one-shot's own."""
    from luxe.chat import run_chat_repl
    from luxe.chat.controller import StartupFlags
    from luxe.tools.fs import set_repo_root

    if one_shot is not None and (voice is not None or voice_budget_usd is not None):
        raise click.UsageError(
            "-p does not speak: " + ("--voice" if voice is not None else "--voice-budget")
            + " is for a session with a person in it")
    if bash and not (start_write or write or dev_mode):
        raise click.UsageError("--bash needs write tools on: add --write")
    if mcp_approve is not None and not mcp_servers:
        raise click.UsageError(
            "--mcp-approve needs at least one MCP server: add --mcp <name>")
    if mcp_only:
        _check_mcp_only(mcp_servers, start_write=start_write, dev_mode=dev_mode,
                        start_web=start_web, write=write)
    _enable_ephemeral(ephemeral, resume_session_id)
    if guest:
        from luxe.chat import posture
        from luxe.chat.controller import recorded_notice_markup
        console.print(recorded_notice_markup())     # before anything else
        for name in posture.IGNORED_ENV:
            os.environ.pop(name, None)
        keep_loaded = True
    theme_name = _resolve_theme_name(theme_name)

    _load_guard(guard_path)
    _attach_refs(refs)
    repo_path = resolve_repo(repo) if not guest else ""
    cfg = _load_cfg(config_path, one_shot=one_shot is not None)

    # CLI per-slot overrides become an ad-hoc model + slots block so the user
    # can point a slot at any oMLX-loadable model without editing YAML.
    _apply_slot_overrides(cfg, chat_model, plan_model, code_model)

    # `luxe code` runs under the host's code pair (HostManifest.code_main),
    # set before anything resolves a model.
    if require_project:
        cfg.apply_code_posture()

    _start_on_backend(cfg, backend_name)

    # A guest session has no project: the controller makes its root folder.
    project = None
    if not guest:
        project = _resolve_project(repo_path, require_project=require_project)
        repo_path = project.root
        set_repo_root(repo_path)

    # Cache the `.sdd` contract scan per repo root for this session (chat-only;
    # see spec_resolver). `run_single` rebuilds the contract block every turn
    # and the scan walks the whole root — ~19s per turn with `--repo ~`.
    # `finalize_turn` drops the entry when a turn writes a `.sdd`.
    spec_resolver.enable_scan_cache()

    attached = _AttachedProject(repo_path)
    languages: frozenset[str] = frozenset()
    mcp_mgr = None
    signals = one_shot.signals if one_shot is not None else None
    try:
        if project is None:
            pass
        elif project.is_project:
            languages, _stats = _index_project(repo_path)
            with signals.held() if signals is not None else nullcontext():
                attached.lock()
        else:
            # No project here: skip indexing entirely (it cost 210s from `$HOME` for
            # coverage the model can't rely on). Read tools still work against cwd;
            # `/index` or `/project <path>` turns code search on later. No repo
            # lock either (see `_AttachedProject.lock`).
            console.print(
                f"[dim]· no project at {escape(_tilde(repo_path))} — chat mode"
                + ("" if mcp_only else
                   " (read tools on; `/project <path>` or `/index` to add code "
                   "search)") + "[/]")

        if mcp_servers:
            mcp_mgr = _start_mcp(mcp_servers, mcp_config_path,
                                 read_only=mcp_read_only or web_owner, signals=signals)
        if mcp_approve is not None:
            from luxe.chat.cmd_toggles import mcp_mode_line
            console.print(mcp_mode_line(mcp_approve))
        run_app = _pick_front_end() if one_shot is None else None
        flags = StartupFlags(
            keep_loaded=keep_loaded,
            unload_policy="server" if _served_by_textual() else "owner",
            resume_session_id=resume_session_id,
            project_kind=project.kind if project is not None else "none", theme_name=theme_name, dev_mode=dev_mode,
            start_web=start_web, start_write=start_write or write,
            start_bash=bash, verbose=startup_verbose,
            show_reasoning=startup_show_reasoning, no_terse=startup_no_terse,
            debug=startup_debug, compact=startup_compact, ctx_tier=ctx_tier,
            frontier=frontier, approve=approve, mcp_only=mcp_only,
            mcp_approve=mcp_approve or "off",
            mcp_unattached=(() if guest else
                            _unattached_mcp(mcp_servers, mcp_config_path)),
            mcp_config_flag=_mcp_config_flag(mcp_config_path),
            voice=voice, voice_budget_usd=voice_budget_usd, budget_usd=budget_usd,
            in_browser=_served_by_textual(),
            guest=guest, guest_ref=guest_ref or "", web_owner=web_owner)
        on_project = attached.attach if not guest else None
        if one_shot is not None:
            from luxe.chat.headless import run_headless
            return run_headless(
                cfg, repo_path, languages, flags=flags, prompt=one_shot.prompt,
                writer=one_shot.writer, echo=lambda text: click.echo(text, err=True),
                signals=signals)
        if run_app is not None:
            run_app(cfg, repo_path, languages, flags=flags,
                    on_project=on_project)
        else:
            run_chat_repl(cfg, repo_path, languages, console=console,
                          flags=flags, on_project=on_project)
    finally:
        if signals is not None:
            signals.hold()
        _teardown(mcp_mgr, attached)
    return 0


def _check_mcp_only(mcp_servers: tuple[str, ...], *, start_write: bool,
                    dev_mode: bool, start_web: bool, write: bool) -> None:
    """`--mcp-only` against flags that contradict it (exit 2)."""
    if start_write:
        raise click.UsageError(
            "--mcp-only is for `luxe chat`: `luxe code` exists to edit files, "
            "and an MCP-only session has no file tools")
    if not mcp_servers:
        raise click.UsageError(
            "--mcp-only needs at least one MCP server: add --mcp <name>")
    if dev_mode or start_web or write:
        raise click.UsageError(
            "--mcp-only cannot be combined with "
            + ("--dev" if dev_mode else "--web" if start_web else "--write"))


def _load_guard(path: str | None) -> None:
    from luxe.chat import guard
    guard.clear()
    if path is None:
        return
    try:
        n = guard.load(path)
    except ValueError as e:
        raise click.UsageError(str(e)) from e
    console.print(f"[dim]· guard: {n} rules[/]")


def _attach_refs(paths: tuple[str, ...]) -> None:
    from luxe.chat import refs as refs_mod
    try:
        attached = refs_mod.set_refs(paths)
    except ValueError as e:
        raise click.UsageError(str(e)) from e
    if attached:
        console.print(f"[dim]· read-only refs: {escape(', '.join(attached))}[/]")


def _enable_ephemeral(ephemeral: bool, resume_session_id: str | None) -> None:
    """Ephemeral is switched on BEFORE anything can persist — the session
    directory is created during startup, so a later flip would already be
    too late. `--resume` needs a transcript on disk, which is precisely what
    this mode refuses to produce, so the combination is rejected rather than
    silently starting a fresh session under a resumed-looking id."""
    if not ephemeral:
        return
    if resume_session_id:
        raise click.UsageError(
            "--ephemeral cannot be combined with --resume: an ephemeral "
            "session writes no transcript, so there is nothing to resume "
            "and nothing this session could be resumed from.")
    eph.enable()


def _resolve_project(repo_path: str, *, require_project: bool):
    """What is this session about? A git root above cwd, a marker-bearing
    directory, or nothing at all (chat from anywhere).

    ALWAYS resolves upward, flag or not: the `luxe-chat` wrapper passes
    `--repo "$PWD"` on every invocation, so treating an explicit --repo as
    "pin exactly here" would silently defeat walk-up for the primary entry
    point (caught by tests/test_chat_project.py). `luxe code`
    (`require_project`) outside a project exits 2 with the fix."""
    from luxe import project as project_mod

    project = project_mod.resolve(repo_path)
    if require_project and not project.is_project:
        # `luxe code` is dead simple on purpose: inside a project it just
        # works; outside one it says so and stops rather than degrading.
        console.print(f"[red]✗ no project at {escape(_tilde(repo_path))} — "
                      "`luxe code` needs a git repo or a marker-bearing "
                      "directory.[/]")
        console.print("[dim]  cd into your project (or pass --repo <path>), "
                      "or use `luxe chat` for a no-project session.[/]")
        raise _StartupExit(
            2, "no_project", f"no project at {_tilde(repo_path)}: `luxe code` needs "
            "a git repo or a marker-bearing directory",
            "pass --repo <path>, or use `luxe chat`")
    if project.root != repo_path and project.is_project:
        console.print(f"[dim]· {escape(_tilde(repo_path))} is inside "
                      f"{escape(_tilde(project.root))} — using the project root[/]")
    return project


class _AttachedProject:
    """The session's project root and the repo lock that goes with it.

    The repo lock serialises luxe runs against ONE codebase; a no-project
    session has no codebase to protect, and locking `$HOME` would stop you
    opening a second chat window — so only a real project is ever locked.
    `attach` is the front-ends' `on_project` hook (`/project`, `/index`)."""

    def __init__(self, root: str) -> None:
        self.root = root
        self._lock = None

    def lock(self) -> None:
        """Take the lock on `root` at startup; a busy repo exits 3."""
        from luxe.locks import LockHeld

        try:
            self._lock = _enter_lock(self.root)
        except LockHeld as e:
            console.print(f"[red]✗ {e}[/]")
            raise _StartupExit(3, "locked", str(e)) from e

    def attach(self, target: str | None) -> dict:
        """`/project [path]` and `/index [path]`: re-resolve, re-index, and move
        the repo lock. Returns a summary dict for the command to render; raises
        LockHeld when the new project is busy (the session stays where it is)."""
        from luxe import project as project_mod
        from luxe import search as search_mod
        from luxe import symbols as symbols_mod
        from luxe.tools.fs import set_repo_root

        new = project_mod.resolve(target if target else self.root)
        if new.is_project and new.root != self.root:
            # Acquire the new lock BEFORE releasing the old one, so a failure
            # leaves the session exactly as it was.
            new_lock = _enter_lock(new.root)
            self.release()
            self._lock = new_lock
        self.root = new.root
        set_repo_root(self.root)
        spec_resolver.invalidate_scan_cache()
        search_mod.reset_index()
        symbols_mod.reset_index()
        summary = {"root": new.root, "kind": new.kind, "label": new.label,
                   "files": 0, "symbols": 0, "truncated": "", "used_git": False}
        languages: frozenset = frozenset()
        if new.is_project:
            languages, stats = _index_project(new.root)
            summary.update(stats)
        # The front-ends' session follows this (controller.apply_project_summary):
        # turn setup reads `session.languages`, so lint/typecheck target the
        # project actually attached rather than the one the session started in.
        summary["languages"] = languages
        return summary

    def release(self) -> None:
        if self._lock is not None:
            try:
                self._lock.__exit__(None, None, None)
            except Exception:
                pass
            self._lock = None


def _enter_lock(root: str):
    from luxe.locks import acquire_repo_lock

    lock = acquire_repo_lock(root, f"chat-{int(time.time())}")
    lock.__enter__()
    return lock


def _pick_front_end():
    """The full-screen Textual TUI's entry point when stdout is a real
    terminal AND textual is installed; otherwise None = the line REPL (CI /
    pipes / textual-absent). --resume rides either front-end (the TUI
    replays the transcript on mount). chat.sdd.

    Under `luxe webui` stdout is a pipe, but the browser is a full-screen
    terminal too."""
    if not _served_by_textual() and not sys.stdout.isatty():
        return None
    try:
        from luxe.chat.tui import run_chat_app
    except Exception:
        console.print("[dim]· textual not installed — using the line REPL. "
                      "Run `uv sync --extra chat` (repo root) to restore "
                      "the full-screen UI.[/]")
        return None
    return run_chat_app


def _teardown(mcp_mgr, attached: _AttachedProject) -> None:
    """Session over (or startup failed after the lock): drop the published
    indexes and the scan cache, close MCP, release the repo lock."""
    from luxe import search as search_mod
    from luxe import symbols as symbols_mod

    search_mod.reset_index()
    symbols_mod.reset_index()
    spec_resolver.enable_scan_cache(False)  # also clears it
    if mcp_mgr is not None:
        from luxe.chat import mcptools
        mcptools.clear()
        try:
            mcp_mgr.close()
        except Exception:
            pass
    attached.release()


def _index_project(root: str) -> tuple[frozenset, dict]:
    """Index `root` for this session (`_build_chat_indexes`), publish both
    indexes, and return `(languages, stats)` — the languages from the SAME
    scan (no third walk of the tree), the stats in `/project`'s summary
    shape. One copy for startup and `/project`/`/index`."""
    from luxe import search as search_mod
    from luxe import symbols as symbols_mod
    # Late, and from `cli` on purpose: see the module docstring.
    from luxe.cli import _languages_from_paths

    bm25, sym_idx, scan = _build_chat_indexes(root)
    search_mod.set_index(bm25)
    symbols_mod.set_index(sym_idx)
    return _languages_from_paths(scan.paths), {
        "files": len(bm25.paths), "symbols": len(sym_idx.symbols),
        "truncated": scan.truncated, "used_git": scan.used_git}


def _unattached_mcp(attached: tuple[str, ...],
                    config_path: str | None) -> tuple[tuple[str, str], ...]:
    """(name, description) of each configured server not named by `--mcp`, for
    the session guide. Parses the config and connects to nothing; a config that
    cannot be read means an empty list."""
    from luxe.mcp.client import load_mcp_config

    try:
        servers = load_mcp_config(config_path).servers
    except Exception:
        return ()
    return tuple((s.name, s.description) for s in servers
                 if s.name and s.name not in attached)


def _mcp_config_flag(config_path: str | None) -> str:
    """The `--mcp-config` value the user would have to repeat, "" for the
    default file."""
    from luxe.mcp.client import default_mcp_config_path

    if not config_path:
        return ""
    default = default_mcp_config_path().resolve()
    return "" if Path(config_path).resolve() == default else config_path


def _check_always_ask(server, ungated: list[str]) -> None:
    """An `always_ask` tool that is not gated would run without any prompt."""
    if ungated:
        console.print(f"[red]✗ MCP server {escape(server.name)}: always_ask names "
                      f"{escape(', '.join(ungated))}, which gate_tools does not "
                      "match. Add it to gate_tools too.[/]")
        raise _StartupExit(
            2, "config", f"MCP server {server.name}: always_ask names "
            f"{', '.join(ungated)}, which gate_tools does not match")


def _start_mcp(names: tuple[str, ...], config_path: str | None, *,
               read_only: bool, signals: CancelSignals | None = None):
    """`--mcp <name>` (chat-only): connect the named servers from the MCP
    config and publish their tool surface via chat.mcptools; prepare_turn
    injects it through the extra-tool seam. Returns the started manager (the
    caller closes it). An unknown name exits 2 with the configured list; a
    server that fails to connect is reported and skipped — an unreachable
    relay must not stop a chat session from starting (this is the fallback
    tool). `read_only` drops the `gate_tools`-matching tools entirely. Given
    `signals` (`-p`), an interrupt closes the servers started so far."""
    # Late, and from `cli` on purpose: see the module docstring.
    from luxe.cli import _default_mcp_config_hint
    from luxe.mcp.client import (
        MCPClientConfig,
        MCPClientManager,
        load_mcp_config,
    )
    mcp_cfg = load_mcp_config(config_path)
    known = {s.name: s for s in mcp_cfg.servers}
    unknown = [n for n in names if n not in known]
    if unknown:
        console.print(
            f"[red]✗ unknown MCP server(s): {', '.join(unknown)}. "
            f"Configured: {', '.join(known) or '(none)'} "
            f"[dim]({config_path or _default_mcp_config_hint()})[/][/]")
        raise _StartupExit(2, "config", f"unknown MCP server(s): {', '.join(unknown)}",
                           f"configured: {', '.join(known) or '(none)'}")
    selected = MCPClientConfig(
        servers=[known[n] for n in dict.fromkeys(names)],
        circuit_breaker=mcp_cfg.circuit_breaker,
    )
    for s in selected.servers:
        _check_always_ask(s, s.ungated_always_ask())
    mgr = MCPClientManager(selected)
    try:
        return _publish_mcp(mgr, selected, read_only=read_only)
    except SystemExit:
        mgr.close()
        raise
    except KeyboardInterrupt:
        if signals is not None:
            signals.hold()
            # A server still connecting does not hear the shutdown request, and
            # whoever sent the signal may not wait the usual 10 s for it.
            mgr._CLOSE_DRAIN_S = 1.0
            mgr.close()
        raise


def _publish_mcp(mgr, selected, *, read_only: bool):
    """Connect `mgr`, check and publish its tools; the connected manager."""
    from luxe.chat import mcptools

    mgr = mgr.start()
    mgr.on_approval_demand = mcptools.demand_approval
    defs, fns = mgr.discover_tools()
    for s in selected.servers:      # again with the real tool names, for wildcards
        prefix = f"mcp__{s.name}__"
        _check_always_ask(s, s.ungated_always_ask(
            d.name[len(prefix):] for d in defs if d.name.startswith(prefix)))
    always_defs = [d for d in defs if not mgr.is_write_gated(d.name)]
    gated_defs = [d for d in defs if mgr.is_write_gated(d.name)]
    if read_only and gated_defs:
        console.print(f"[dim]· MCP: {len(gated_defs)} mutating tool(s) "
                      "dropped (--mcp-read-only)[/]")
        fns = {k: v for k, v in fns.items()
               if k not in {d.name for d in gated_defs}}
        gated_defs = []
    up = [s for s in mgr.server_status() if not s["down"]]
    console.print(f"[dim]· MCP: {len(always_defs)} tool(s)"
                  + (f" + {len(gated_defs)} gated (/mcp ask|all)" if gated_defs else "")
                  + f" from {len(up)} server(s): "
                  + ", ".join(s['name'] for s in up) + "[/]")
    for s in mgr.server_status():
        if s["down"]:
            console.print(f"[yellow]· MCP server {s['name']} DOWN: "
                          f"{s['down_reason']}[/]")
    mcptools.set_surface(mcptools.MCPSurface(
        always_defs=always_defs, gated_defs=gated_defs, fns=fns,
        always_ask=frozenset(d.name for d in gated_defs
                             if mgr.is_always_ask(d.name)),
        status_fn=mgr.server_status,
    ))
    return mgr


def _apply_slot_overrides(cfg, chat_model, plan_model, code_model) -> None:
    """Fold --chat/plan/code-model CLI flags into cfg.models + cfg.slots."""
    from luxe.config import ChatSlots, SlotConfig

    overrides = {"chat": chat_model, "plan": plan_model, "code": code_model}
    if not any(overrides.values()):
        return
    if cfg.slots is None:
        cfg.slots = ChatSlots()
    for slot, model_id in overrides.items():
        if not model_id:
            continue
        # Register the model under a synthetic key and point the slot at it.
        key = f"_slot_{slot}"
        cfg.models[key] = model_id
        setattr(cfg.slots, slot, SlotConfig(model_key=key))
