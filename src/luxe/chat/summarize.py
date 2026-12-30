"""Deterministic, non-model conversation summarizer for the chat REPL.

This is a *first-class, versioned* component (chat.sdd): the moment older
turns are folded into a summary, a second prompting system exists that shapes
all future agent behavior. To keep regressions explainable we deliberately do
NOT spend a model call here in v1 — `fold_history` is pure truncation:

  - the most recent `keep_recent` turns are kept verbatim up to `recent_cap`
    characters per message; past that, head + tail with an elision marker
    (trunc-v2: one 200 KB paste must not ride the next three turns whole)
  - older USER messages keep that same form inside their own `user_budget`
    (trunc-v3). When they do not fit, the longest are shortened first, so a
    pasted log pays before a one-line instruction does; only when every one
    is already down to `older_cap` are the oldest dropped. An older message
    repeated word for word later (`/goal` rounds) is kept once
  - older ASSISTANT replies are hard-truncated to `older_cap` characters and
    dropped (eldest first) once the rest exceeds `budget_chars`
  - whatever was left out is counted in one marker at the top

Why the two budgets (acceptance/long_session_2026_12): v2 cut and dropped both
sides under one 4,000-character budget, which the recent turns alone usually
fill. "Leave X for the end, I'll come back to it" vanished at the first
re-fold, and the model then guessed what X was. A reply can be re-derived from
the repo; what the user said exists nowhere else.

The output is deterministic for a fixed input + version, and the produced fold
is persisted alongside the transcript (see memory/session.py `fold.jsonl`) so a
later summarizer change (which bumps `SUMMARIZER_VERSION`) is attributable.
"""

from __future__ import annotations

# Bump this when the folding algorithm changes; transcripts record which
# version produced their context.
SUMMARIZER_VERSION = "trunc-v3"

#: Default room for older user messages (chars); `user_budget_for` scales it.
USER_BUDGET_CHARS = 4000

_TRUNC_MARK = " …[truncated]"


def _truncate(text: str, cap: int) -> str:
    text = text.strip()
    if cap <= 0 or len(text) <= cap:
        return text
    return text[: max(0, cap - len(_TRUNC_MARK))].rstrip() + _TRUNC_MARK


def head_tail(text: str, cap: int, *,
              marker: str = "[… {n} chars elided …]") -> str:
    """`text` whole when it fits in `cap`, else its head (3/4) and tail
    (1/4) around `marker` (`{n}` = chars dropped). The tail survives because
    the end of a long message — the actual question after a pasted log, the
    conclusion of a long answer — is usually the part the next turn needs."""
    if cap <= 0 or len(text) <= cap:
        return text
    keep = max(0, cap - len(marker.format(n=len(text))) - 2)
    head_n = (keep * 3) // 4
    tail_n = keep - head_n
    dropped = len(text) - head_n - tail_n
    tail = text[-tail_n:] if tail_n else ""
    return (text[:head_n].rstrip() + "\n" + marker.format(n=dropped)
            + "\n" + tail.lstrip())


def user_budget_for(num_ctx: int) -> int:
    """Room for older user messages in a `num_ctx`-token window: about 1/16 of
    it at 3 chars per token (6K chars at 32K, 24K at 128K), never less than
    the fixed default."""
    return max(USER_BUDGET_CHARS, (num_ctx or 0) * 3 // 16)


def _fit_cap(lengths: list[int], budget: int, floor: int) -> int:
    """The largest per-message cap that brings `lengths` under `budget` (the
    longest pay first), but never below `floor`. 0 = everything fits whole."""
    if sum(lengths) <= budget:
        return 0
    left = budget
    for i, n in enumerate(sorted(lengths)):
        share = left // (len(lengths) - i)
        if n > share:
            return max(floor, share)
        left -= n
    return 0


def _fit_user_texts(texts: list[str], budget: int, floor: int) -> list[str | None]:
    """Older user messages, whole where they fit; None = dropped (oldest first)."""
    cap = _fit_cap([len(t) for t in texts], budget, floor)
    out: list[str | None] = [head_tail(t, cap) for t in texts]
    total = sum(len(t) for t in out if t)
    for i, t in enumerate(out):
        if total <= budget:
            break
        total -= len(t or "")
        out[i] = None
    return out


def _marker(users: int, replies: int) -> str:
    what = []
    if users:
        what.append(f"{users} older user message{'s' * (users != 1)}")
    if replies:
        what.append(f"{replies} older assistant repl{'y' if replies == 1 else 'ies'}")
    return f"[… elided: {' and '.join(what)} …]" if what else ""


def fold_history(
    turns: list[tuple[str, str]],
    *,
    budget_chars: int = 4000,
    user_budget: int = USER_BUDGET_CHARS,
    keep_recent: int = 3,
    older_cap: int = 400,
    recent_cap: int = 6000,
    version: str = SUMMARIZER_VERSION,
) -> str:
    """Fold prior `(user, assistant)` turns into a compact history string.

    `user_budget` holds the older user messages; `budget_chars` covers the
    recent turns plus the older replies. Returns the formatted body (no
    surrounding tags — the caller wraps it in `<conversation_history>`). Empty
    string when there are no prior turns.

    Deterministic: same input + version → same output.
    """
    if version != SUMMARIZER_VERSION:
        raise ValueError(
            f"Unknown summarizer version {version!r}; this build is "
            f"{SUMMARIZER_VERSION!r}."
        )
    if not turns:
        return ""

    split = max(0, len(turns) - max(0, keep_recent))
    pairs = [(u.strip(), a.strip()) for u, a in turns]
    older, recent = pairs[:split], pairs[split:]
    recent_blocks = [
        _block(head_tail(u, recent_cap), head_tail(a, recent_cap))
        for u, a in recent
    ]

    # A message said again later word for word is kept at its last place only.
    last_at = {u: i for i, (u, _) in enumerate(pairs)}
    said = [head_tail(u, recent_cap) if last_at[u] == i else ""
            for i, (u, _) in enumerate(older)]
    users = _fit_user_texts(said, user_budget, older_cap)

    # Replies: newest first into what the recent turns leave, so the oldest go.
    room = budget_chars - sum(len(b) + 2 for b in recent_blocks)
    replies = [""] * len(older)
    for i in range(len(older) - 1, -1, -1):
        reply = _truncate(older[i][1], older_cap)
        room -= len(reply)
        if room < 0:
            break
        replies[i] = reply

    marker = _marker(
        sum(u is None for u in users),
        sum(1 for kept, (_, a) in zip(replies, older) if a and not kept))
    blocks = [_block(u or "", a) for u, a in zip(users, replies)] + recent_blocks
    return "\n\n".join(b for b in [marker, *blocks] if b)


def _block(user: str, assistant: str) -> str:
    lines = [f"[user] {user}"] if user else []
    if assistant:
        lines.append(f"[assistant] {assistant}")
    return "\n".join(lines)
