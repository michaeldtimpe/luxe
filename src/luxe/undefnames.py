"""Undefined-name check: names a change uses but never imports or defines.

Found 2026-12-22 by hand-reading SWE-bench misses: right fix, missing import
(`pathlib`, `posixpath`), NameError on the first call. 12 of 859 stored
patches have one, and no gate looked. ruff's F821 finds them without a model.

Opt-in (`LUXE_UNDEFINED_NAMES=1`, exact string; unbenched). `maintain` runs
the check after the agent passes; only a finding costs a model call, one pass
of at most FIX_MAX_STEPS. Findings the base version already had are ignored.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from luxe.agents.prompts import UNDEFINED_NAMES_TEMPLATE
from luxe.secrets import scrubbed_env

FIX_MAX_STEPS = 8
MAX_SHOWN = 20
_NAME = re.compile(r"`([^`]+)`")


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    name: str

    def as_text(self) -> str:
        return f"{self.path}:{self.line}: `{self.name}`"


@dataclass
class CheckResult:
    files: int = 0
    found: list[Finding] = field(default_factory=list)
    error: str | None = None   # set = the check did not (fully) run


class CheckError(Exception):
    pass


def enabled() -> bool:
    """Opt-in; only the exact string "1" enables."""
    return os.environ.get("LUXE_UNDEFINED_NAMES") == "1"


def _ruff() -> str:
    beside = Path(sys.executable).parent / "ruff"
    exe = str(beside) if beside.exists() else shutil.which("ruff")
    if not exe:
        raise CheckError("ruff is not installed")
    return exe


def _run(cmd: list[str], repo: Path, stdin: bytes = b"") -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, cwd=repo, input=stdin, capture_output=True,
                              timeout=60, env=scrubbed_env())
    except (OSError, subprocess.TimeoutExpired) as e:
        raise CheckError(f"{Path(cmd[0]).name}: {e}") from e


def _git(repo: Path, *args: str) -> bytes:
    p = _run(["git", *args], repo)
    if p.returncode != 0:
        raise CheckError(f"git {args[0]}: {p.stderr.decode(errors='replace').strip()[:200]}")
    return p.stdout


def _changed(repo: Path, base: str) -> dict[str, bool]:
    """Changed .py files -> did the file exist at base."""
    out: dict[str, bool] = {}
    fields = _git(repo, "diff", "--name-status", "--no-renames", "-z",
                  base).decode(errors="surrogateescape").split("\0")
    for status, path in zip(fields[::2], fields[1::2]):
        if status != "D":
            out[path] = status != "A"
    for path in _git(repo, "ls-files", "--others", "--exclude-standard",
                     "-z").decode(errors="surrogateescape").split("\0"):
        if path:
            out.setdefault(path, False)
    return {p: b for p, b in out.items()
            if p.endswith(".py") and (repo / p).is_file()}


def _f821(repo: Path, path: str, source: bytes) -> list[Finding]:
    # --isolated: the repo's own ruff config must not switch the rule off.
    p = _run([_ruff(), "check", "--isolated", "--no-cache", "--select", "F821",
              "--output-format", "json", "--stdin-filename", path, "-"],
             repo, source)
    try:
        items = json.loads(p.stdout)
    except ValueError:
        items = None
    if p.returncode not in (0, 1) or not isinstance(items, list):
        raise CheckError(f"ruff on {path}: "
                         f"{p.stderr.decode(errors='replace').strip()[:200]}")
    if any(i.get("code") != "F821" for i in items):
        raise CheckError(f"ruff could not parse {path}")
    out = []
    for i in items:
        m = _NAME.search(i["message"])
        out.append(Finding(path, i["location"]["row"],
                           m.group(1) if m else i["message"]))
    return out


def check(repo: str | Path, base: str) -> CheckResult:
    """New undefined names in the changed Python files. Never raises: one
    unreadable file sets `error` and the others are still checked."""
    repo = Path(repo)
    res = CheckResult()
    try:
        changed = _changed(repo, base)
    except CheckError as e:
        res.error = str(e)
        return res
    for path, existed in sorted(changed.items()):
        try:
            now = _f821(repo, path, (repo / path).read_bytes())
            res.files += 1
            if not now:
                continue
            before = Counter(
                f.name for f in _f821(repo, path, _git(repo, "show", f"{base}:{path}"))
            ) if existed else Counter()
        except (CheckError, OSError) as e:
            res.error = res.error or str(e)
            continue
        # By count, not line: an edit above an old finding moves it.
        count = Counter(f.name for f in now)
        res.found += [f for f in now if count[f.name] > before[f.name]]
    return res


def fix_goal(goal: str, found: list[Finding], steps: int = FIX_MAX_STEPS) -> str:
    lines = [f"- {f.as_text()}" for f in found[:MAX_SHOWN]]
    if len(found) > MAX_SHOWN:
        lines.append(f"- and {len(found) - MAX_SHOWN} more")
    return UNDEFINED_NAMES_TEMPLATE.format(goal=goal, findings="\n".join(lines),
                                           steps=steps)


def label_report(report: str, left: list[Finding]) -> str:
    note = ("> **Undefined names:** this change uses names that are never "
            "imported or defined, so the code may fail when it runs: "
            + ", ".join(f.as_text() for f in left[:MAX_SHOWN]) + ".")
    return f"{note}\n\n{report}" if report else note
