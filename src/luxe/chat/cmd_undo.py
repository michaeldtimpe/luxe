"""`/undo` and `/redo` (chat.sdd "Undo"), over `chat/undostore.py`.

Always plan, show, apply. No confirmation is asked: an undo can be redone, and
`--force` saves what it overwrites first (it says so before it does). Neither
command needs `/write`: it is the user's own action on their files, taking back
what an earlier write-enabled turn did, not a tool the model is offered.

Every message the user reads is a constant here.
"""

from __future__ import annotations

import logging
from pathlib import Path

from rich.markup import escape

from luxe.agents import prompts
from luxe.chat.commands import CommandContext, CommandResult, _usage
from luxe.chat.session import TurnUndo
from luxe.chat.undostore import NONE, Plan, TurnRow, UndoStore

logger = logging.getLogger(__name__)

_SHOWN = 20         # files named per line before "and N more"
_NOTE_FILES = 50    # the same, in the note to the model

NOTHING = "there is nothing to undo"
NOT_REDONE = "there is nothing to redo"
BASH_RAN = ("Ran {n} command(s). Changes outside {root}, to ignored files, over "
            "the network or by processes still running are not undone.")
BASH_RAN_UNCOVERED = "Ran {n} command(s). Nothing they changed is undone."
NO_PROJECT = "Only write_file/edit_file changes are covered (no project)."
EPHEMERAL = ("Only write_file/edit_file changes are covered (ephemeral "
             "session).")
UNCOVERED = "Not covered by undo: {what}{size}: {reason}"
COMMITTED = ("The agent committed. The files are restored; the commit stays. "
             "To drop the commit too: git reset {old}")
SWITCHED = "The agent switched branch. To go back: git switch {old}"
LATER_IDLE = ('a later turn has no file changes to undo ("{label}": ran {what}); '
              "its effects stay")
IDLE_BASH = "{n} bash command(s)"
IDLE_MCP = "MCP tools: {names}"
IDLE_MARK = " (nothing to undo)"
STAGING = "Staging is not restored."
MCP_RAN = "MCP tools ran ({names}). Their effects are not covered."
MCP_UNKNOWN = ("MCP calls of a resumed session's turns are not recorded. Any "
               "effects they had are not covered.")
CHOICES = ("{cmd} --skip leaves these files as they are. {cmd} --force "
           "overwrites them and saves their current content for {back}.")
FORCING = ("--force overwrites changes made after the agent's edits in these "
           "files. Their current content is saved first; {back} returns it:")


def _say(ctx: CommandContext, text: str, style: str = "") -> None:
    text = escape(text)
    ctx.console.print(f"[{style}]{text}[/]" if style else text)


def _names(files: list[str], limit: int = _SHOWN) -> str:
    more = f" and {len(files) - limit} more" if len(files) > limit else ""
    return ", ".join(files[:limit]) + more


def _size(n: int | None) -> str:
    if n is None:
        return ""
    return f" ({n / (1024 * 1024):.1f} MB)" if n >= 1024 * 1024 else f" ({n} bytes)"


def _store(ctx: CommandContext) -> UndoStore | None:
    try:
        return ctx.session.undo_store()
    except RuntimeError:        # no folder at all
        return None


def _bash_runs(ctx: CommandContext, row: TurnRow) -> int:
    facts = ctx.session.undo_turns.get(row.run_id)
    # An ephemeral store does not count bash as the turn does.
    return max(row.bash_runs, facts.bash_runs if facts else 0)


def _parse(args: list[str]) -> tuple[list[str], bool, bool] | None:
    flags = {a for a in args if a.startswith("--")}
    if flags - {"--skip", "--force"}:
        return None
    return [a for a in args if a not in flags], "--skip" in flags, "--force" in flags


def _idle(ctx: CommandContext, store: UndoStore, rows: list[TurnRow],
          after: str = "") -> list[tuple[int, TurnUndo, str]]:
    """This session's turns in this project that ran bash or MCP tools and have
    no row, live or undone: (position, facts, what ran), oldest first. `after`
    keeps those newer than that run; a run not of this session (a resumed
    one's) is older than all of them."""
    have = {r.run_id for r in rows}
    have |= {r.run_id for r in ctx.session.undone_rows.get(str(store.root), [])}
    turns = list(ctx.session.undo_turns.values())
    start = next((i + 1 for i, f in enumerate(turns) if f.run_id == after), 0)
    idle = []
    for i, facts in enumerate(turns[start:], start):
        if facts.run_id in have or Path(facts.root).resolve() != store.root:
            continue
        what = []
        if facts.bash_runs:
            what.append(IDLE_BASH.format(n=facts.bash_runs))
        if facts.mcp_tools:
            what.append(IDLE_MCP.format(names=_names(sorted(set(facts.mcp_tools)))))
        if what:
            idle.append((i, facts, ", ".join(what)))
    return idle


# -- /undo list ---------------------------------------------------------------

def _list(ctx: CommandContext, store: UndoStore) -> None:
    rows = store.turns()
    left = {r.run_id for r in rows}
    undone = [r for r in ctx.session.undone_rows.get(str(store.root), [])
              if r.run_id not in left]
    idle = _idle(ctx, store, rows)
    if not rows and not undone and not idle:
        _say(ctx, NOTHING, "dim")
        return

    def line(mark: str, row: TurnRow, tail: str = "") -> None:
        bash = _bash_runs(ctx, row)
        bits = [f"{len(row.files)} file(s) +{row.added} -{row.deleted}"]
        if bash:
            bits.append(f"bash ran ({bash})")
        if row.incomplete:
            bits.append("a call has no recorded end")
        _say(ctx, f"{mark:>3}  {row.turn}  [{', '.join(bits)}]{tail}")
        _say(ctx, f"     {_names(row.files, 8)}", "dim")

    order = {run: i for i, run in enumerate(ctx.session.undo_turns)}

    def idle_newer_than(position: int) -> None:
        while idle and idle[-1][0] > position:
            _, facts, what = idle.pop()
            _say(ctx, f"  -  {facts.turn}  [ran {what}]{IDLE_MARK}")

    for row in rows:
        idle_newer_than(order.get(row.run_id, -1))
        line(str(row.n), row)
    idle_newer_than(-1)
    for row in undone:
        line("-", row, " (undone)")


# -- /undo, /redo -------------------------------------------------------------

def _uncovered(ctx: CommandContext, plan: Plan, rows: list[TurnRow],
               covers_less: bool) -> None:
    gaps = list(plan.uncovered)
    for row in rows:
        if facts := ctx.session.undo_turns.get(row.run_id):
            gaps += facts.uncovered
    seen = set()
    for gap in gaps:
        # The coverage line already says why whole bash calls are missing.
        if (covers_less and gap.path is None) or (gap.path, gap.reason) in seen:
            continue
        seen.add((gap.path, gap.reason))
        _say(ctx, UNCOVERED.format(what=gap.path or "a whole call",
                                   size=_size(gap.size), reason=gap.reason), "yellow")


def _report(ctx: CommandContext, store: UndoStore, plan: Plan,
            rows: list[TurnRow]) -> None:
    """What the restore did not take back (the design's table)."""
    facts = [ctx.session.undo_turns.get(r.run_id) for r in rows]
    known = [f for f in facts if f is not None]
    ephemeral = any(f.ephemeral for f in known)
    no_project = (any(f.kind == NONE for f in known)
                  or ctx.session.project_kind == NONE)
    if bash := sum(_bash_runs(ctx, r) for r in rows):
        text = BASH_RAN_UNCOVERED if ephemeral or no_project else BASH_RAN
        _say(ctx, text.format(n=bash, root=store.root), "yellow")
    if no_project:
        _say(ctx, NO_PROJECT, "yellow")
    elif ephemeral:
        _say(ctx, EPHEMERAL, "yellow")
    _uncovered(ctx, plan, rows, ephemeral or no_project)
    if plan.committed_from:
        _say(ctx, COMMITTED.format(old=plan.committed_from), "yellow")
    if plan.switched_from:
        _switched(ctx, plan.switched_from)
    if plan.index_changed:
        _say(ctx, STAGING, "yellow")
    if names := sorted({n for f in known for n in f.mcp_tools}):
        _say(ctx, MCP_RAN.format(names=_names(names)), "yellow")
    if len(known) < len(rows):
        _say(ctx, MCP_UNKNOWN, "yellow")


def _switched(ctx: CommandContext, old: str) -> None:
    # A detached HEAD is recorded as its commit id, which `switch` needs told.
    if len(old) in (40, 64) and all(c in "0123456789abcdef" for c in old):
        old = f"--detach {old}"
    _say(ctx, SWITCHED.format(old=old), "yellow")


def _refused(ctx: CommandContext, plan: Plan, line: str, back: str) -> None:
    _say(ctx, f"{plan.op} refused, nothing was changed: {plan.refusal}"
         if plan.conflicts or plan.switched_from else plan.refusal or "", "yellow")
    for c in plan.conflicts:
        _say(ctx, f"  {c.path}: {c.reason}"
                  + ("" if c.forceable else " (--force cannot overwrite this)"))
    if plan.switched_from:
        _switched(ctx, plan.switched_from)
        _say(ctx, f"Or run {line} --force to restore the files on this branch.")
    if plan.conflicts:
        _say(ctx, CHOICES.format(cmd=line, back=back))
    if not plan.conflicts and not plan.switched_from:
        _uncovered(ctx, plan, plan.rows, False)


def _note(ctx: CommandContext, store: UndoStore, op: str,
          restored: list[str], deleted: list[str]) -> None:
    changes = [text.format(files=_names(files, _NOTE_FILES))
               for text, files in ((prompts.UNDO_NOTE_RESTORED, restored),
                                   (prompts.UNDO_NOTE_DELETED, deleted)) if files]
    if not changes:
        return
    text = prompts.UNDO_NOTE if op == "undo" else prompts.REDO_NOTE
    ctx.session.undo_notes.append(
        text.format(root=store.root, changes=" ".join(changes)))


def _run(ctx: CommandContext, store: UndoStore, op: str, n: int,
         skip: bool, force: bool) -> None:
    def planned(force: bool) -> Plan:
        return (store.plan(n, skip=skip, force=force) if op == "undo"
                else store.plan_redo(skip=skip, force=force))

    back = "/redo" if op == "undo" else "/undo"
    line = f"/{op}" + (f" {n}" if n > 1 else "")
    before = store.turns()
    plan = planned(force)
    if plan.resuming:
        for text in plan.notes:
            _say(ctx, text, "yellow")
    if not plan.ok:
        _refused(ctx, plan, line, back)
        return
    if not plan.resuming:
        for text in plan.notes:
            _say(ctx, text, "yellow")

    for row in plan.rows:
        _say(ctx, f"{plan.op}: {row.turn}", "bold")
    if plan.op == "undo" and plan.rows:
        for _, facts, what in _idle(ctx, store, before, after=plan.rows[0].run_id):
            _say(ctx, LATER_IDLE.format(label=facts.turn, what=what), "yellow")
    if force:
        # What a plain run would refuse over is what is about to be replaced.
        over = [c for c in planned(False).conflicts if c.forceable]
        if over:
            _say(ctx, FORCING.format(back="/redo" if plan.op == "undo" else "/undo"),
                 "yellow")
            for c in over:
                _say(ctx, f"  {c.path}: {c.reason}", "yellow")
    if plan.restore:
        _say(ctx, f"  will restore: {_names(plan.restore)}", "dim")
    if plan.delete:
        _say(ctx, f"  will delete: {_names(plan.delete)}", "dim")
    if plan.already:
        _say(ctx, f"  already as wanted: {_names(plan.already)}", "dim")
    for c in plan.conflicts:
        if c.path in plan.skipped:
            _say(ctx, f"  left as it is: {c.path}: {c.reason}", "yellow")

    result = store.apply(plan)
    done = result.plan or plan
    if result.restored or result.deleted:
        # The carried conversation still holds the agent's edits as they were.
        ctx.session.carry = None
        _note(ctx, store, done.op, result.restored, result.deleted)
    if not result.ok:
        _say(ctx, result.message, "red")
        if not (result.restored or result.deleted):
            return
    else:
        _say(ctx, f"{done.op}: {result.message}", "green")

    left = {r.run_id for r in store.turns()}
    gone = [r for r in before if r.run_id not in left]
    if gone:
        marked = ctx.session.undone_rows.setdefault(str(store.root), [])
        new = {r.run_id for r in gone}
        marked[:0] = gone
        marked[len(gone):] = [r for r in marked[len(gone):] if r.run_id not in new]
    if done.op == "undo":
        _report(ctx, store, done, done.rows or gone)


def _undo(args: list[str], ctx: CommandContext) -> CommandResult:
    """/undo [n|list] [--skip] [--force]"""
    parsed = _parse(args)
    if parsed is None or len(parsed[0]) > 1:
        return _usage(ctx, "/undo")
    words, skip, force = parsed
    word = words[0].lower() if words else "1"
    if word == "list":
        if skip or force:
            return _usage(ctx, "/undo")
    elif not word.isdecimal() or int(word) < 1:
        return _usage(ctx, "/undo")
    if (store := _store(ctx)) is None:
        _say(ctx, NOTHING, "dim")
    elif word == "list":
        _list(ctx, store)
    else:
        _run(ctx, store, "undo", int(word), skip, force)
    return CommandResult(handled=True)


def _redo(args: list[str], ctx: CommandContext) -> CommandResult:
    """/redo [--skip] [--force]"""
    parsed = _parse(args)
    if parsed is None or parsed[0]:
        return _usage(ctx, "/redo")
    if (store := _store(ctx)) is None:
        _say(ctx, NOT_REDONE, "dim")
    else:
        _run(ctx, store, "redo", 1, parsed[1], parsed[2])
    return CommandResult(handled=True)
