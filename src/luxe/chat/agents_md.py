"""`<project root>/AGENTS.md` for chat and code turns (chat.sdd).

The ONE project file besides `.luxe/memory.md` that luxe puts into a prompt.
Only that exact path: nothing nested, nothing above the root, never CLAUDE.md
and never anything under `~/.claude`. Benchmark/maintain never import this.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from luxe import quoteguard
from luxe.agents.flags import RunFlags
from luxe.agents.prompts import AGENTS_MD_HEADER, AGENTS_MD_TRUNCATED

FILE_NAME = "AGENTS.md"
CAP_CHARS = 8000


@dataclass(frozen=True)
class AgentsMd:
    """One read of the file. `state`: loaded | truncated | absent | empty |
    refused | unreadable | off | no project."""
    state: str
    text: str = ""
    chars: int = 0      # the whole file, before the cap
    reason: str = ""    # why it was refused or unreadable

    def describe(self) -> str:
        """The status wording, without the file name."""
        if self.state == "loaded":
            return f"loaded ({self.chars} chars)"
        if self.state == "truncated":
            return f"truncated (first {CAP_CHARS} of {self.chars} chars loaded)"
        if self.state in ("refused", "unreadable"):
            return f"{self.state} ({self.reason})"
        if self.state == "empty":
            return "empty (not loaded)"
        if self.state == "off":
            return "off (agents_md: false)"
        return self.state

    def render(self) -> str:
        """The `<agents_md>` block, "" when there is nothing to inject."""
        if not self.text:
            return ""
        text = self.text
        if RunFlags.from_env().toolcall_quote_guard:
            text, _ = quoteguard.neutralise(text)
        return f"<agents_md>\n{AGENTS_MD_HEADER}\n\n{text}\n</agents_md>"


def _read_capped(target: str) -> tuple[str, int]:
    """(first CAP_CHARS characters, total characters). Counted in chunks so a
    huge file is never held in memory."""
    with open(target, encoding="utf-8", errors="replace") as fh:
        head = fh.read(CAP_CHARS)
        total = len(head)
        while chunk := fh.read(65536):
            total += len(chunk)
    return head, total


def _refusal(root: str, target: str) -> str:
    """Why the resolved `target` may not be read, or ""."""
    real = Path(target)
    if not real.is_relative_to(os.path.realpath(root)):
        return "symlink leaves the project root"
    if real.is_relative_to(os.path.realpath(Path.home() / ".claude")):
        return "resolves into ~/.claude"
    if real.name.casefold() == "claude.md":
        return ("symlink to CLAUDE.md, which luxe never reads; make AGENTS.md "
                "a file of its own")
    return ""


def load(root: str | Path) -> AgentsMd:
    """Read `<root>/AGENTS.md`. Never raises on a filesystem error."""
    try:
        entry = os.path.join(root, FILE_NAME)
        os.lstat(entry)
        target = os.path.realpath(entry)
        if why := _refusal(str(root), target):
            return AgentsMd("refused", reason=why)
        # Checked before opening: opening a FIFO would block the turn.
        if not stat.S_ISREG(os.stat(target).st_mode):
            return AgentsMd("refused", reason="not a regular file")
        head, total = _read_capped(target)
    except FileNotFoundError:
        return AgentsMd("absent")
    except OSError as e:
        return AgentsMd("unreadable", reason=type(e).__name__)
    if total <= CAP_CHARS:
        if not head.strip():
            return AgentsMd("empty", chars=total)
        return AgentsMd("loaded", head, total)
    note = AGENTS_MD_TRUNCATED.format(cap=CAP_CHARS, total=total)
    return AgentsMd("truncated", f"{head}\n{note}", total)
