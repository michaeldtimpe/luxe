"""Read-only reference folders for a chat session (`--ref PATH`, chat-only).

The native read tools are confined to ONE repo root. `--ref` gives a session
read access to other folders without widening that root, through three tools of their own:
`ref_list`, `ref_read`, `ref_grep`. There is no write counterpart.

A path is resolved and must stay inside its folder, symlinks included, and any
dot-component (`.git`, `.env`) is refused. Published module-level like
`chat/mcptools.py`; the benchmark/maintain path never reads it.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

from luxe.tools.base import ToolDef, ToolFn

MAX_LINES = 400
MAX_CHARS = 48_000
MAX_LINE_CHARS = 2_000
MAX_MATCHES = 100
MAX_FILES = 2_000
MAX_FILE_BYTES = 8 * 1024 * 1024

_active: dict[str, Path] = {}


def set_refs(paths: Iterable[str]) -> dict[str, Path]:
    """Publish the folders, keyed by basename. Raises ValueError on a path
    that is not a folder or a duplicate name."""
    refs: dict[str, Path] = {}
    for raw in paths:
        root = Path(raw).expanduser().resolve()
        if not root.is_dir():
            raise ValueError(f"--ref {raw}: not a folder")
        if root.name in refs:
            raise ValueError(f"--ref {raw}: a folder named {root.name!r} is "
                             "already attached")
        refs[root.name] = root
    global _active
    _active = refs
    return dict(refs)


def clear() -> None:
    global _active
    _active = {}


def _root(args: dict[str, Any]) -> Path:
    name = str(args.get("ref", ""))
    if name not in _active:
        raise ValueError(f"unknown ref {name!r}; attached: {', '.join(_active)}")
    return _active[name]


def _resolve(root: Path, rel: str) -> Path:
    path = (root / rel).resolve()
    if path != root and root not in path.parents:
        raise ValueError(f"path escapes the reference folder: {rel}")
    if any(p.startswith(".") for p in path.relative_to(root).parts):
        raise ValueError(f"hidden files are not readable here: {rel}")
    return path


def _files(root: Path) -> Iterator[Path]:
    seen = 0
    for base, dirs, names in os.walk(root):     # never follows symlinked dirs
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for n in sorted(names):
            p = Path(base) / n
            if n.startswith(".") or p.is_symlink() or not p.is_file():
                continue
            seen += 1
            if seen > MAX_FILES:
                return
            yield p


def _lines(path: Path) -> list[str]:
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError(f"{path.name} is too large to read here")
    data = path.read_bytes()
    if b"\0" in data[:8192]:
        raise ValueError(f"{path.name} is a binary file")
    return data.decode("utf-8", errors="replace").splitlines()


def _clip(line: str) -> str:
    return line if len(line) <= MAX_LINE_CHARS else (
        f"{line[:MAX_LINE_CHARS]}… [+{len(line) - MAX_LINE_CHARS} chars]")


def _list(args: dict[str, Any]) -> str:
    out = [f"{name}/{p.relative_to(root)} ({p.stat().st_size:,} bytes)"
           for name, root in _active.items() for p in _files(root)]
    return "\n".join(out) or "(no files)"


def _read(args: dict[str, Any]) -> str:
    lines = _lines(_resolve(_root(args), str(args.get("path", ""))))
    start = max(0, int(args.get("offset") or 0))
    limit = min(MAX_LINES, max(1, int(args.get("limit") or MAX_LINES)))
    out: list[str] = []
    size = 0
    for n, line in enumerate(lines[start:start + limit], start + 1):
        text = f"{n}\t{_clip(line)}"
        size += len(text) + 1
        if size > MAX_CHARS:
            break
        out.append(text)
    end = start + len(out)
    if end < len(lines):
        out.append(f"[lines {start + 1}-{end} of {len(lines)}; "
                   f"continue with offset={end}]")
    return "\n".join(out) or f"(nothing at offset {start}; {len(lines)} lines)"


def _grep(args: dict[str, Any]) -> str:
    try:
        pat = re.compile(str(args.get("pattern", "")), re.IGNORECASE)
    except re.error as e:
        raise ValueError(f"bad pattern: {e}") from e
    names = [str(args["ref"])] if args.get("ref") else list(_active)
    out: list[str] = []
    for name in names:
        root = _root({"ref": name})
        for p in _files(root):
            try:
                lines = _lines(p)
            except (OSError, ValueError):
                continue
            for n, line in enumerate(lines, 1):
                if pat.search(line):
                    out.append(f"{name}/{p.relative_to(root)}:{n}: {_clip(line)}")
                    if len(out) >= MAX_MATCHES:
                        return "\n".join(
                            [*out, f"[stopped at {MAX_MATCHES} matches]"])
    return "\n".join(out) or "(no matches)"


def _tool(fn: Callable[[dict[str, Any]], str]) -> ToolFn:
    def _fn(args: dict[str, Any]) -> tuple[str, str | None]:
        try:
            return fn(args), None
        except (ValueError, OSError, TypeError) as e:
            return "", str(e)
    return _fn


def tools() -> tuple[list[ToolDef], dict[str, ToolFn]]:
    """(defs, fns) for this turn; both empty when nothing is attached."""
    if not _active:
        return [], {}
    names = ", ".join(_active)
    ref = {"type": "string", "description": f"One of: {names}"}

    def _def(name: str, description: str, props: dict[str, Any],
             required: list[str]) -> ToolDef:
        return ToolDef(name=name, description=description, parameters={
            "type": "object", "properties": props, "required": required})

    return [
        _def("ref_list", f"List the files in the read-only reference folders "
                         f"({names}). These are outside the repo.", {}, []),
        _def("ref_read", "Read a file from a reference folder, numbered lines.",
             {"ref": ref,
              "path": {"type": "string", "description": "Path inside the folder"},
              "offset": {"type": "integer", "description": "Lines to skip"},
              "limit": {"type": "integer",
                        "description": f"Max lines (up to {MAX_LINES})"}},
             ["ref", "path"]),
        _def("ref_grep", "Search reference folders (case-insensitive regex). "
                         "Prefer this to reading whole files.",
             {"pattern": {"type": "string"}, "ref": ref}, ["pattern"]),
    ], {"ref_list": _tool(_list), "ref_read": _tool(_read),
        "ref_grep": _tool(_grep)}
