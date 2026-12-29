"""Operator-supplied hard refusals for chat tool calls (`--guard FILE`).

Approval (chat/approval.py) asks a person; this never asks. It is for the few
calls that must not happen by ACCIDENT in an environment, such as touching a
decoy credential or a honeypot port: a person skimming prompts would approve
some of them, and read-only tools are not prompted at all.

FILE is JSON: {"rules": [{"pattern": <regex>, "why": <label>}, ...]}. It is read
once at startup and may be a pipe, so the caller can generate it without leaving
a copy on disk. A file that does not parse, or has no rules, stops the session
from starting: a guard that silently loaded nothing is worse than none.

A rule may add `"in_file_text": false`: it then skips the text `write_file` and
`edit_file` put in a file (never the path), for rules about RUNNING something,
which notes must be able to mention. Every other tool's arguments, a bash heredoc
included, are always matched in full. The default is true.

A match is refused before the approval prompt, in read-only mode too. The model
is told the label only, never the pattern: the patterns can be the secret.
Matching is on text, so this stops accidents, not a model that hides its intent.
It covers every chat extra tool (bash, MCP, net_probe, web, refs, file writes);
the native read tools are confined to the repo and are not covered.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from luxe.tools.base import ToolFn

logger = logging.getLogger("luxe.chat.guard")


@dataclass(frozen=True)
class Rule:
    pattern: re.Pattern[str]
    why: str
    in_file_text: bool = True


#: The arguments that are file text rather than an action, per native write tool.
_FILE_TEXT_ARGS = {"write_file": {"content"},
                   "edit_file": {"old_string", "new_string"}}


_active: tuple[Rule, ...] = ()


def load(path: str) -> int:
    """Read and activate FILE; returns the number of rules. ValueError on
    anything that would leave the session less guarded than asked for."""
    global _active
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        rules = tuple(Rule(re.compile(r["pattern"], re.IGNORECASE), str(r["why"]),
                           r.get("in_file_text", True))
                      for r in raw["rules"])
        if not all(isinstance(r.in_file_text, bool) for r in rules):
            raise TypeError("in_file_text")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, re.error) as e:
        # Type only: the message could quote a pattern.
        raise ValueError(f"--guard: cannot load rules ({type(e).__name__})") from e
    if not rules or any(r.pattern.search("") for r in rules):
        raise ValueError("--guard: no rules, or a rule that matches everything")
    _active = rules
    return len(rules)


def clear() -> None:
    global _active
    _active = ()


def _texts(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [t for v in value.values() for t in _texts(v)]
    if isinstance(value, (list, tuple)):
        return [t for v in value for t in _texts(v)]
    return [str(value)]


def _forms(args: dict[str, Any]) -> tuple[str, str]:
    texts = _texts(args)
    text = "\n".join([*texts, " ".join(texts)])
    return text, re.sub(r"[\"'\\]", "", text)   # 'a'b and a\ b read as ab


def check(name: str, args: dict[str, Any]) -> str | None:
    """None = fine, else the refusal the model sees."""
    everything = _forms(args)
    file_text = _FILE_TEXT_ARGS.get(name, set())
    action = _forms({k: v for k, v in args.items() if k not in file_text})
    for rule in _active:
        forms = everything if rule.in_file_text else action
        if any(rule.pattern.search(f) for f in forms):
            logger.warning("guard refused %s: %s", name, rule.why)
            return (f"{name} was NOT run: blocked by the operator's guard "
                    f"({rule.why}). Nothing was executed. This is not a "
                    "permission the user can grant in this session. Do not try "
                    "another way; tell the user what you were trying to learn.")
    return None


def wrap(fns: dict[str, ToolFn]) -> dict[str, ToolFn]:
    if not _active:
        return fns

    def _guard(name: str, fn: ToolFn) -> ToolFn:
        def _fn(args: dict[str, Any]) -> tuple[str, str | None]:
            why = check(name, args or {})
            return ("", why) if why else fn(args)
        return _fn
    return {name: _guard(name, fn) for name, fn in fns.items()}
