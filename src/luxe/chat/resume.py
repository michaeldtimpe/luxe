"""Session resume — replay a prior transcript and seed continuation context.

Resume is context-summarized, NOT a KV-cache restore: `run_agent` never re-sees
the raw prior `messages` (chat.sdd). On resume we (1) replay the transcript to
the console for the human, and (2) load the prior user/assistant turns into the
live `ChatSession` so the next turn's `<conversation_history>` fold carries them
forward. The fidelity ceiling is the summarizer, which is surfaced to the user.
"""

from __future__ import annotations

import logging
import time

from rich.console import Console
from rich.markup import escape

from luxe.chat.session import ChatSession, ChatTurn
from luxe.memory import session as session_store

logger = logging.getLogger(__name__)


def list_resumable(console: Console, *, limit: int = 20) -> None:
    metas = session_store.list_sessions()
    if not metas:
        console.print("[dim]No prior chat sessions.[/]")
        return
    console.print(f"[bold]Recent chat sessions[/] ({len(metas)} total)")
    for m in metas[:limit]:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(m.last_active))
        title = m.title or m.repo_path or "(no repo)"
        console.print(f"  [cyan]{escape(m.session_id)}[/]  {when}  [dim]{escape(title)}[/]")


def _pair_turns(records: list[dict]) -> list[ChatTurn]:
    """Reconstruct (user, assistant) turns from a transcript record stream."""
    turns: list[ChatTurn] = []
    pending_user: str | None = None
    pending_slot = "chat"
    for r in records:
        kind = r.get("kind")
        if kind == "clear":
            # `/clear` cut the conversation here: what came before it was
            # deliberately thrown away and must not come back on resume.
            turns = []
            pending_user = None
            continue
        if kind == "user":
            # If a previous user had no assistant reply, flush it first.
            if pending_user is not None:
                turns.append(ChatTurn(user=pending_user, slot=pending_slot))
            pending_user = r.get("text", "")
            pending_slot = r.get("slot", "chat")
        elif kind == "assistant":
            turns.append(ChatTurn(
                user=pending_user or "",
                assistant=r.get("text", ""),
                slot=pending_slot,
                run_id=r.get("run_id", ""),
            ))
            pending_user = None
    if pending_user is not None:
        turns.append(ChatTurn(user=pending_user, slot=pending_slot))
    return turns


def _continue_undo(session_id: str, session: ChatSession) -> None:
    """`/undo` here can take back the resumed session's turns for as long as
    its undo folder exists."""
    folder = session_store.session_dir(session_id) / "undo"
    if not folder.is_dir():
        return
    try:
        # Memory stores (and other roots) made earlier each need to know too.
        current = session.undo_store()
        for store in list(session.undo_stores.values()):
            store.add_parent(folder)
        logger.debug("undo history of %s linked to %s", session_id, current.root)
    except (OSError, RuntimeError):
        logger.warning("undo history of %s not linked", session_id, exc_info=True)


def resume_into(session_id: str, session: ChatSession, console: Console) -> bool:
    """Load a prior session's turns into `session` and replay them. Returns
    True on success.

    The resumed turns are also PERSISTED into the current session's
    transcript (stamped `resumed_from`), so this session's own transcript —
    `/export`, a later `/resume` of it — carries the context it actually ran
    with. Resuming the same session twice is refused: it used to append every
    prior turn a second time."""
    if session_id == session.session_id:
        console.print("[yellow]That is this session.[/]")
        return False
    if session_id in session.resumed_ids:
        console.print(f"[yellow]Session {escape(session_id)} is already "
                      "resumed into this one.[/]")
        return False
    loaded = session_store.load_session(session_id)
    if loaded is None:
        console.print(f"[yellow]No session {escape(repr(session_id))}.[/]")
        return False
    meta, records = loaded
    turns = _pair_turns(records)

    # Everything below is transcript text (user- or model-written): escaped,
    # or one `[/x]` in an old message crashed the TUI at mount (--resume).
    console.print(f"[bold]Resuming session[/] [cyan]{escape(session_id)}[/] "
                  f"[dim]({len(turns)} turns)[/]")
    for t in turns:
        if t.user:
            console.print(f"[bold]› {escape(t.user)}[/]")
        if t.assistant:
            preview = t.assistant.strip().splitlines()[0:1]
            console.print(f"[dim]  {escape(preview[0]) if preview else ''}[/]")
    console.print("[dim]· resumed context is summarized, not a verbatim restore[/]")

    if session.session_id:
        for t in turns:
            session_store.append_turn(session.session_id, "user", text=t.user,
                                      slot=t.slot, resumed_from=session_id)
            if t.assistant:
                session_store.append_turn(session.session_id, "assistant",
                                          text=t.assistant, run_id=t.run_id,
                                          resumed_from=session_id)
    session.turns.extend(turns)
    session.resumed_ids.add(session_id)
    _continue_undo(session_id, session)
    return True
