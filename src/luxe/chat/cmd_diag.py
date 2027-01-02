"""Read-only diagnostics: `/status` `/tools` `/doctor` `/outage` `/net` `/planeproxy`
`/claude`.

Split out of `commands.py` 2026-08-04 (behavior unchanged). Every command here
reports state and changes none of it.
"""

from __future__ import annotations

import math
import shutil
from pathlib import Path

from rich.markup import escape

from luxe import textfmt
from luxe.chat import cost as cost_mod
from luxe.chat import modelcaps, posture
from luxe.chat import origin as origin_mod
from luxe.chat.commands import CommandContext, CommandResult, _usage


def _status(args, ctx: CommandContext) -> CommandResult:
    """One-screen session summary — the things spread across the status bar,
    the banner, and `/model`, in one place."""
    from luxe.modelstore import human_bytes

    s, sm = ctx.session, ctx.slots
    model = sm.model_for("chat")
    org = origin_mod.cached_origin_for(sm.backend, model)
    if org.kind == "unknown":
        try:
            org = origin_mod.origin_for(sm.backend, model)
        except Exception:
            pass

    kind_label = {"git": "git repo", "dir": "project", "none": "no project"}.get(
        s.project_kind, s.project_kind)
    rows = [
        ("project", f"{s.repo_path or '(none)'}  ({kind_label})"),
        ("AGENTS.md", s.load_agents_md().describe()),
        ("session", s.session_id or "(unsaved)"),
        ("backend", f"{sm.backend_name} · {getattr(sm.backend, 'base_url', '?')}"),
        ("model", f"{model}  {org.glyph} {org.label}"),
        ("weights", org.detail or "(unreported)"),
        ("resident", sm.resident or "(none loaded yet)"),
        ("slot", "chat/plan/code → " + ", ".join(
            f"{k}:{v}" for k, v in sm.slot_models().items())),
        ("context", f"{s.num_ctx_override or sm.role_for('chat').num_ctx} tokens"
                    f" (ceiling {sm.ctx_ceiling('chat')})"),
        ("mode", f"mcp-only · mcp {s.mcp_mode} · "
                 f"terse {'on' if s.terse else 'off'} · verbose {s.verbose_level}"
         if s.mcp_only else
                 f"write {'on' if s.write_enabled else 'off'} · "
                 f"bash {'unrestricted' if s.unrestricted_bash else 'allowlisted'} · "
                 f"mcp {s.mcp_mode} · "
                 f"terse {'on' if s.terse else 'off'} · "
                 f"verbose {s.verbose_level}"),
        ("limits", f"steps {s.max_steps_override or sm.role_for('chat').max_steps} · "
                   f"maxtokens {s.max_tokens_override or sm.role_for('chat').max_tokens_per_turn} · "
                   f"loopguard {'on' if s.loop_guard else 'off'}"),
        ("turns", str(len(s.turns))),
        ("swaps", f"{sm.stats.count} ({sm.stats.seconds:.0f}s)"),
    ]
    # Reasoning effort — only where the field reaches a provider that reads
    # it. Every reasoning token is billed and none of it is the answer, so on
    # a thinking model this is a cost line as much as a quality one.
    if sm.is_cloud():
        from luxe.chat.cmd_toggles import _reasoning_state
        rows.append(("reasoning", f"effort {_reasoning_state(ctx)} · live "
                     f"display {'on' if s.show_reasoning else 'off'}"))
    # Spend — only where tokens are billed (or where something was billed).
    # A local session must not carry a "$0.00" row it can never move.
    if cost_mod.is_billable(sm) or cost_mod.spent(s) > 0:
        cap = cost_mod.cap_usd(s, sm)
        line = cost_mod.fmt(cost_mod.spent(s))
        line += (f" of a {cost_mod.fmt(cap)} cap (`/usage` for detail)"
                 if cap is not None else " (no cap set — `/usage` for detail)")
        rows.append(("cost", line))
    if s.mcp_only:
        from luxe.chat.controller import mcp_only_summary
        rows.append(("tools", mcp_only_summary(s, sm)))
    if s.attachments:
        rows.append(("attached", f"{len(s.attachments)} file(s) for the next turn"))
    try:
        free = shutil.disk_usage(Path.home()).free
        rows.append(("disk free", human_bytes(free)))
    except OSError:
        pass

    width = max(len(k) for k, _ in rows)
    ctx.console.print("[bold]Session[/]")
    for key, val in rows:
        ctx.console.print(f"  [dim]{key.ljust(width)}[/]  {escape(val)}")
    return CommandResult(handled=True)


def _native_tools(ctx: CommandContext) -> None:
    """`/tools`: luxe's own tools, active and gated."""
    from rich.markup import escape

    from luxe.mcp.server import _MUTATION_TOOL_NAMES

    role = ctx.slots.role_for("chat")
    configured = role.tools
    if configured is None:      # no allowlist: every tool this session gets
        from luxe.agents.single import _build_full_tool_surface
        configured = [d.name for d in _build_full_tool_surface(
            ctx.session.languages, None)[0]]
    write_on = ctx.session.write_enabled
    web_owner = ctx.session.web_owner
    active = [t for t in configured if write_on or t not in _MUTATION_TOOL_NAMES]
    gated = [t for t in configured if t not in active]

    ctx.console.print(f"[bold]Tools this turn[/] [dim]({len(active)} active)[/]")
    for t in active:
        note = ""
        if t == "bash":
            note = ("  [dim](unrestricted dev shell)[/]" if ctx.session.unrestricted_bash
                    else "  [dim](allowlisted commands — /bash for unrestricted)[/]")
        ctx.console.print(f"  [green]·[/] {t}{note}")
    # Always-on extras registered on the chat seam (repl.prepare_turn) —
    # keep this list honest with what the seam actually appends.
    for extra, note in (
        ("update_ledger", "always on"),
        ("net_probe", "always on — bounded network ladder"),
        ("planeproxy_diag", "always on — read-only tunnel diagnosis"),
        ("claude_code_diag", "always on — read-only Claude Code diagnosis"),
    ):
        # escape(): a note naming an extra like "[web]" is valid Rich markup,
        # and unescaped it renders as "needs  extra" with the name swallowed.
        ctx.console.print(f"  [green]·[/] {extra}  [dim]({escape(note)})[/]")
    from luxe.media.tools import availability as _media_availability
    entry = ctx.slots.active_entry()
    vision = modelcaps.vision_for_model(
        ctx.slots.backend, ctx.slots.model_for("chat"),
        engine=entry.engine if entry else "")
    media = _media_availability("" if vision.usable else vision.reason)
    for name, why in media.items() if configured else ():
        mark, note = (("yellow", f"withheld — {why}") if why
                      else ("green", "always on — reads files only"))
        ctx.console.print(f"  [{mark}]·[/] {name}  [dim]({escape(note)})[/]")
    # The /web surface is gated, so it is listed separately from the
    # always-on extras above.
    if ctx.session.web_enabled:
        from luxe.web.answers import configured as _answers_configured
        from luxe.web.search import configured as _search_configured
        ctx.console.print("  [green]·[/] web_fetch  [dim](/web on)[/]")
        if _search_configured():
            ctx.console.print("  [green]·[/] web_search  [dim](/web on)[/]")
        else:
            ctx.console.print("  [yellow]·[/] web_search  "
                              "[dim](withheld — no provider API key)[/]")
        if _answers_configured():
            ctx.console.print("  [green]·[/] web_answer  [dim](/web on — "
                              "grounded answers, separate from search)[/]")
        else:
            ctx.console.print("  [yellow]·[/] web_answer  "
                              "[dim](withheld — no BRAVE_ANSWERS_API_KEY)[/]")
        from luxe.web.browser import availability as _browser_availability
        if _browser_availability().ok:
            look = ("with look" if vision.usable
                    else f"look withheld — {vision.reason}")
            ctx.console.print("  [green]·[/] web_page  [dim]"
                              f"({escape(f'/web on, {look}')})[/]")
        from luxe.web.capture import program as _capture_program
        if _capture_program(ctx.slots.cfg.capture):
            ctx.console.print("  [green]·[/] web_capture  [dim](/web on — your "
                              "capture command)[/]")
        if write_on:
            ctx.console.print("  [green]·[/] web_download  [dim](web + write on)[/]")
        else:
            ctx.console.print("  [yellow]·[/] web_download  "
                              f"[dim]({'off in a browser session' if web_owner else 'gated — also needs /write'})[/]")
    else:
        ctx.console.print("  [yellow]·[/] web_fetch, web_search, web_answer  "
                          "[dim](off — /web to enable)[/]")
        ctx.console.print("  [yellow]·[/] web_download  "
                          f"[dim](off{' in a browser session' if web_owner else ' — needs /web and /write'})[/]")
    if gated:
        ctx.console.print("[bold]Off in a browser session[/]" if web_owner else
                          f"[bold]Gated by read-only mode[/] [dim](/write "
                          f"enables {len(gated)})[/]")
        for t in gated:
            ctx.console.print(f"  [yellow]·[/] {t}")


def _tools(args, ctx: CommandContext) -> CommandResult:
    """List the tool surface the model will actually get on the next turn.

    Read-only mode STRIPS write tools rather than hiding a missing capability
    (lessons.md 2026-06-01) — so the gated ones are listed too, with the toggle
    that restores them. What the model sees is what this prints.
    """
    cap = modelcaps.for_model(ctx.slots.backend, ctx.slots.model_for("chat"))
    if not cap.usable:
        ctx.console.print("[bold]Tools this turn[/] [yellow](none)[/]")
        ctx.console.print(f"  [yellow]⚠ {ctx.slots.model_for('chat')} cannot "
                          f"call tools[/] [dim]— {cap.reason}[/]")
        ctx.console.print("  [dim]switch with `/model chat <id>` to get the tool "
                          "surface back[/]")
        return CommandResult(handled=True)

    if ctx.session.mcp_only:
        ctx.console.print("[bold]Tools this turn[/] [dim](MCP-only session: the "
                          "tools below and nothing else)[/]")
    else:
        _native_tools(ctx)

    from luxe.chat import refs
    for d in refs.tools()[0]:
        ctx.console.print(f"  [green]·[/] {d.name}  [dim](read-only --ref folder)[/]")
    # MCP tools (cli --mcp): the inspection surface is always on; tools the
    # server config marks mutating (`gate_tools`) need /mcp ask|all.
    from luxe.chat import mcptools
    surf = mcptools.active()
    if ctx.session.web_owner:
        surf = posture.drop_gated_mcp(surf)
    if surf is not None:
        gate_open = ctx.session.mcp_mode != "off"
        mcp_active = list(surf.always_defs) + (list(surf.gated_defs) if gate_open else [])
        mcp_gated = [] if gate_open else list(surf.gated_defs)
        ctx.console.print(f"[bold]MCP tools[/] [dim]({len(mcp_active)} active)[/]")
        for d in mcp_active:
            ctx.console.print(f"  [green]·[/] {d.name}")
        if mcp_gated:
            ctx.console.print(f"[bold]MCP tools switched off[/] [dim](/mcp ask "
                              f"enables {len(mcp_gated)})[/]")
            for d in mcp_gated:
                ctx.console.print(f"  [yellow]·[/] {d.name}")
        if surf.status_fn is not None:
            for s in surf.status_fn():
                if s.get("down"):
                    ctx.console.print(f"  [yellow]⚠ server {s['name']} DOWN[/] "
                                      f"[dim]— {s['down_reason']}[/]")
    else:
        # Say it out loud. There is NO way to attach a server mid-session, so
        # a user telling the model "use the NAS relay" in a plain session
        # would otherwise get an unexplained "I have no such tool".
        ctx.console.print("[bold]MCP tools[/] [dim](none)[/]")
        ctx.console.print("  [dim]MCP servers attach at STARTUP only — restart "
                          "with `luxe chat --mcp <name>` (servers come from "
                          "`--mcp-config`, default configs/mcp.yaml)[/]")
    return CommandResult(handled=True)


def _doctor(args, ctx: CommandContext) -> CommandResult:
    """Preflight the session: endpoint, key, model + weight origin, disk, index
    freshness, git state, mode, TUI. Every WARN/FAIL carries the fix."""
    from luxe.chat import inspection

    doc = inspection.run_doctor(ctx.session, ctx.slots, ctx.session.repo_path)
    # Rendering is shared with `luxe ready` (inspection.render_doctor) so the
    # in-session and host-level tables can never drift apart.
    inspection.render_doctor(doc, ctx.console)
    verdict = {inspection.OK: "[green]all clear[/]",
               inspection.WARN: "[yellow]usable, with caveats above[/]",
               inspection.FAIL: "[red]something is broken — fix the ✗ first[/]"}
    ctx.console.print(f"  {verdict[doc.worst]}")
    return CommandResult(handled=True)


def _repair(args, ctx: CommandContext) -> CommandResult:
    """`/repair` — restart a stale local oMLX and wait for it (luxe.repair).

    The in-session form of `luxe repair`. Acts only on the stale-oMLX
    signature (process table, or `--force`); every other failure keeps its
    own fix line in `/doctor`. The turn path calls the same repair
    automatically when a turn fails with the signature — this is for when
    `/doctor` shows the warning before a turn has failed.
    """
    from luxe.repair import repair_omlx

    force = "--force" in list(args or [])
    slots = ctx.slots
    try:
        engine = slots.cfg.backend_entry(slots.backend_name).engine
    except Exception:
        engine = "omlx"
    ctx.console.print("[dim]· checking the local oMLX build…[/]")
    res = repair_omlx(base_url=slots.backend.base_url,
                      health=slots.backend.health, engine=engine, force=force)
    if not res.attempted:
        ctx.console.print(f"[yellow]· no restart: {escape(str(res.reason))}[/]")
        if not force:
            ctx.console.print("[dim]  /repair --force restarts it anyway "
                              "(local, brew-installed oMLX only)[/]")
        return CommandResult(handled=True)
    slots.stats.repairs += 1
    for step in res.steps:
        ctx.console.print(f"  [dim]·[/] {escape(str(step))}")
    if res.ok:
        ctx.console.print(f"[green]✓ {escape(str(res.detail))}[/]")
    else:
        ctx.console.print(f"[red]✗ {escape(str(res.detail))}[/] — `brew services info omlx`, "
                          "`tail ~/.omlx/omlx.log`")
    return CommandResult(handled=True)


def _outage(args, ctx: CommandContext) -> CommandResult:
    """Print the offline emergency card (OUTAGE.md) into the session.

    Same bytes as `luxe outage` — one reader (`luxe.outage.load_card`), zero
    network, zero model. The point is that the card is reachable from INSIDE
    a session too, when the operator is already in the tool and can't
    remember the flag they need."""
    from rich.markdown import Markdown

    from luxe.outage import load_card

    text = load_card()
    try:
        ctx.console.print(Markdown(text))
    except Exception:            # never let rendering hide the card
        ctx.console.print(text)
    return CommandResult(handled=True)


def _usage_cmd(args, ctx: CommandContext) -> CommandResult:
    """`/usage` — what this session has spent, and what's left.

    `/usage`               per-turn costs, session total, cap headroom, credits
    `/usage budget <usd>`  the same as `/budget model <usd>`

    Lives here beside `/net` rather than in `/doctor`: the account-credits
    lookup is a network call, and `/doctor` keeps its offline contract to
    exactly one line (luxe.sdd). That call happens ONLY when this command is
    invoked, and a failure degrades to "unreachable" — a cost report has to
    work in an outage, which is when someone reaches for a cloud fallback.
    """
    s, sm = ctx.session, ctx.slots

    if args and args[0].lower() == "budget":
        if len(args) < 2:
            ctx.console.print("[yellow]Usage: /usage budget <usd>[/]")
            return CommandResult(handled=True)
        _set_budget(ctx, "model", args[1])
        return CommandResult(handled=True)

    billable = cost_mod.is_billable(sm)
    spent = cost_mod.spent(s)
    ctx.console.print(f"[bold]Usage[/] [dim]— backend {sm.backend_name} "
                      f"({sm.engine_label()})[/]")
    # Before the return below: paid voice costs money on a local backend too.
    if ctx.voice is not None and (ctx.voice.on or ctx.voice.paid_chars):
        ctx.console.print(f"  [bold]voice[/] {escape(ctx.voice.status_line())}")
    if not billable and spent <= 0:
        # Say it plainly rather than printing a table of zeros: the honest
        # answer for a local endpoint is that nothing is metered here.
        ctx.console.print("  [dim]this endpoint is not billed — no per-token "
                          "cost is reported for it[/]")
        return CommandResult(handled=True)

    if s.turn_costs:
        ctx.console.print("[dim]per turn:[/]")
        for i, c in enumerate(s.turn_costs, 1):
            ctx.console.print(f"  [cyan]{i:2d}[/] {cost_mod.fmt(c)}")
    else:
        ctx.console.print("[dim]· no billed turns yet this session[/]")

    ctx.console.print(f"  [bold]session total[/] {cost_mod.fmt(spent)}")
    cap = cost_mod.cap_usd(s, sm)
    if cap is None:
        ctx.console.print("  [yellow]no spend cap set[/] [dim]— set one with "
                          "`/usage budget <usd>`, or `budget_usd:` on the "
                          "backend entry[/]")
    else:
        left = cost_mod.remaining_usd(s, sm) or 0.0
        style = "yellow" if left <= 0 else "dim"
        ctx.console.print(f"  [bold]cap[/] {cost_mod.fmt(cap)} "
                          f"[{style}]({cost_mod.fmt(left)} left)[/]")
        if left <= 0:
            ctx.console.print("  [yellow]· turns are refused until you raise "
                              "it: `/usage budget <usd>`[/]")

    limit, used = cost_mod.credits(sm)
    if limit is None and used is None:
        ctx.console.print("  [dim]key: unreachable "
                          "(offline, or this engine has no key-usage API)[/]")
    else:
        bits = []
        if limit is not None:
            bits.append(f"limit {cost_mod.fmt(limit)}")
        if used is not None:
            bits.append(f"used {cost_mod.fmt(used)}")
        if limit is not None and used is not None:
            bits.append(f"[bold]remaining {cost_mod.fmt(max(0.0, limit - used))}[/]")
        ctx.console.print("  [dim]key:[/] " + " · ".join(bits))
    return CommandResult(handled=True)


def _budget_cmd(args, ctx: CommandContext) -> CommandResult:
    """`/budget`: both session budgets. `/budget model|voice <usd>` sets one.

    Two budgets that never mix: the metered model backend's (`cost.py`, which
    refuses a turn before dispatch) and paid voice's (`voice/control.py`)."""
    if not args:
        _show_budgets(ctx)
    elif len(args) == 2 and args[0].lower() in ("model", "voice"):
        _set_budget(ctx, args[0].lower(), args[1])
    else:
        ctx.console.print("[yellow]Usage: /budget model <usd>  ·  /budget voice <usd>[/]")
    return CommandResult(handled=True)


def _set_budget(ctx: CommandContext, which: str, raw: str) -> None:
    """The session override of one budget."""
    s, voice = ctx.session, ctx.voice
    try:
        new = float(raw.lstrip("$"))
    except ValueError:
        new = math.nan
    if not math.isfinite(new):
        ctx.console.print(f"[yellow]Not a dollar amount: {escape(repr(raw))}[/]")
    elif new < 0:
        ctx.console.print("[yellow]A cap can't be negative.[/]")
    elif voice is not None and not voice.paid_allowed:
        ctx.console.print("[yellow]The budgets cannot be changed in this session.[/]")
    elif which == "voice" and voice is None:
        ctx.console.print("[yellow]voice is unavailable here.[/]")
    else:
        if which == "voice":
            old, label = voice.budget_usd, "voice budget"
            voice.set_budget(new)
        else:
            old, label = cost_mod.metered_cap_usd(s, ctx.slots), "spend cap"
            s.budget_override_usd = new
        old_txt = cost_mod.fmt(old) if old is not None else "no cap"
        ctx.console.print(f"[green]✓[/] {label} {old_txt} → "
                          f"[cyan]{cost_mod.fmt(new)}[/] "
                          "[dim](this session only; not written to config)[/]")


def _show_budgets(ctx: CommandContext) -> None:
    s, sm, voice = ctx.session, ctx.slots, ctx.voice
    ctx.console.print("[bold]Budgets[/] [dim]— this session only[/]")

    cap, used = cost_mod.metered_cap_usd(s, sm), cost_mod.spent(s)
    limit = "no limit" if cap is None else f"{cost_mod.fmt(cap)} limit"
    left = "" if cap is None else f" · {cost_mod.fmt(max(0.0, cap - used))} left"
    why = (f"applies now: backend {sm.backend_name} is billed"
           if cost_mod.is_billable(sm) else
           f"does not apply now: backend {sm.backend_name} is unbilled")
    ctx.console.print(f"  [bold]model[/] {limit} · {cost_mod.fmt(used)} spent{left} "
                      f"[dim]— {escape(why)}[/]")

    if voice is None:
        return
    cap, used = voice.budget_usd, voice.spent_usd
    why = ("applies now: paid voice is on" if voice.on and voice.paid else
           "does not apply now: voice is free" if voice.on else
           "does not apply now: voice is off")
    ctx.console.print(f"  [bold]voice[/] {cost_mod.fmt(cap)} limit · "
                      f"~{cost_mod.fmt(used)} spent (an estimate) · "
                      f"{cost_mod.fmt(max(0.0, cap - used))} left [dim]— {why}[/]")
    if not voice.paid_allowed:
        ctx.console.print("  [dim]paid voice and budget changes are not available "
                          "in this session[/]")


def _net(args, ctx: CommandContext) -> CommandResult:
    """Deterministic layered network report (no model in the loop): the
    public DNS→TCP→TLS→HTTP ladder + captive-portal check + every configured
    `backends:` endpoint. Lives here, NOT in /doctor — doctor's offline-purity
    contract allows exactly one networked line (chat.sdd). Bounded: every
    probe carries a hard deadline; worst case is a few seconds."""
    from luxe import netdiag

    host = args[0] if args else netdiag.ANCHOR_HOST
    ctx.console.print(f"[dim]probing {host} + configured backends "
                      "(bounded, a few seconds)…[/]")
    try:
        report = netdiag.full_report(ctx.slots.cfg, host=host)
    except Exception as e:
        ctx.console.print(f"[red]✗ net report failed: {escape(str(e))}[/]")
        return CommandResult(handled=True)
    textfmt.render_ok_lines(ctx.console, netdiag.render_lines(report))
    style = "green" if report.ladder.verdict == netdiag.V_OK else "yellow"
    ctx.console.print(f"[{style}]verdict: {report.ladder.verdict}[/] — "
                      f"{report.ladder.advice}")
    return CommandResult(handled=True)


def _planeproxy(args, ctx: CommandContext) -> CommandResult:
    """Deterministic planeproxy diagnosis (no model in the loop): runs the
    tool's own read-only `status --json` / `doctor --json` under a hard
    deadline and prints the doctor checks, tunnel + isolation state, and a
    classified verdict with the fix. READ-ONLY by contract (chat.sdd): this
    command never runs `up`/`down` — starting or stopping the tunnel stays
    with the user."""
    from luxe import planeproxy

    check = (args[0].lower() if args else "both")
    if check not in ("status", "doctor", "both"):
        return _usage(ctx, "/planeproxy")
    ctx.console.print("[dim]probing planeproxy (read-only, bounded — a few "
                      "seconds)…[/]")
    try:
        report = planeproxy.full_report(check=check)
    except Exception as e:
        ctx.console.print(f"[red]✗ planeproxy report failed: {escape(str(e))}[/]")
        return CommandResult(handled=True)
    textfmt.render_ok_lines(ctx.console, planeproxy.render_lines(report))
    return CommandResult(handled=True)


def _claude(args, ctx: CommandContext) -> CommandResult:
    """Deterministic Claude Code diagnosis (no model in the loop): which
    billing path each running session is actually on, what would override the
    next launch, whether the settings files parse, and metadata for the recent
    sessions. READ-ONLY by contract (chat.sdd): it never launches, kills, or
    reconfigures Claude Code, reports environment variables by NAME only, and
    reads no conversation content."""
    from luxe import claudecode

    check = (args[0].lower() if args else "all")
    if check not in ("status", "net", "all"):
        return _usage(ctx, "/claude")
    ctx.console.print("[dim]probing Claude Code (read-only, bounded)"
                      + (" — includes a network ladder"
                         if check in ("net", "all") else "") + "…[/]")
    try:
        report = claudecode.full_report(check=check,
                                        repo_path=ctx.session.repo_path)
    except Exception as e:
        ctx.console.print(f"[red]✗ claude report failed: {escape(str(e))}[/]")
        return CommandResult(handled=True)
    textfmt.render_ok_lines(ctx.console, claudecode.render_lines(report))
    return CommandResult(handled=True)
