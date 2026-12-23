"""Keep the restricted bash inside the repository (2026-12-22).

The file tools resolve every path through `fs._resolve_rel`; the shell never
did, so `grep`/`sed`/`cat` could read any file on the host. On SWE-bench that
leaked an answer: a run grepped the host pip's vendored copy of `requests`,
which already held the upstream fix (psf__requests-5414). The instance images
hold the same kind of copy, so `image_leak` covers commands run there.

This is an ARGUMENT check, not a sandbox: code run by `python`, `make` and
friends can still open any path. Switched on by `shell.set_repo_only`
(tools.sdd § "Repo-only shell"); off = never called.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

#: Options whose NEXT token is text, not a path (a pattern, count or format).
_TEXT_OPTS = {
    "grep": frozenset({"-e", "--regexp", "-A", "-B", "-C", "-m", "-d", "-D",
                       "--include", "--exclude", "--exclude-dir"}),
    "sed": frozenset({"-e", "--expression"}),
    "git": frozenset({"-S", "-G", "--grep", "--author", "--format", "--pretty",
                      "-m", "--message"}),
    "find": frozenset({"-path", "-ipath", "-wholename", "-name", "-iname",
                       "-regex", "-iregex", "-not", "-printf"}),
}
#: The same options with the text attached (`--grep=/x`, `-S/x`).
_TEXT_GLUED = {
    "grep": ("-e", "--regexp=", "--include=", "--exclude"),
    "sed": ("-e", "--expression="),
    "git": ("-S", "-G", "--grep=", "--author=", "--format=", "--pretty="),
}
#: Presence of one of these means the first operand is a file, not a pattern.
_PATTERN_OPTS = {
    "grep": ("-e", "--regexp", "-f", "--file"),
    "sed": ("-e", "--expression", "-f", "--file"),
}
_GIT_NETWORK = frozenset({"clone", "fetch", "pull", "ls-remote", "submodule"})
_GIT_VALUE_OPTS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
_VAR = re.compile(r"\$(?:\{(\w+)\}|(\w+))")
_GLOB = re.compile(r"[*?\[]")
#: sed's r/R/w/W commands name a file inside the script.
_SED_FILE = re.compile(r"(?:^|[^\w\\])[rRwW]\s+([^\s;}]+)")
_IMAGE_COPIES = re.compile(r"_vendor\b|/opt/miniconda3/(?:pkgs|lib)\b")


def _outside(word: str, root: Path, cwd: Path, env: dict[str, str]) -> bool:
    """Does `word`, read as a path, name something that exists outside `root`?

    A path that does not exist passes: nothing can be read from it, and the
    command then fails with its own message."""
    word = _VAR.sub(lambda m: env.get(m.group(1) or m.group(2), ""), word)
    if word.startswith("~"):
        word = os.path.expanduser(word)
    if not word:
        return False
    m = _GLOB.search(word)
    if m:
        word = word[:m.start()].rpartition("/")[0] or ("/" if word[0] == "/" else ".")
    try:
        real = (cwd / word).resolve()
        if real == Path(os.devnull) or real.is_relative_to(root):
            return False
        return real.exists()
    except (OSError, ValueError, RuntimeError):
        return False


def _words(token: str) -> list[str]:
    """The path-like readings of one token: itself, an option's attached
    value (`--file=/x`, `-f/x`), and each brace alternative."""
    out = [token]
    if token.startswith("--"):
        out = [token.partition("=")[2]]
    elif token.startswith("-"):
        out = [token[2:]] if len(token) > 2 else []
    for w in list(out):
        if "{" in w and "${" not in w:
            out += re.split(r"[{},]", w)
    return [w for w in out if w]


def _path_tokens(tokens: list[str]) -> list[str]:
    """Arguments that may be paths, without patterns, sed scripts and other
    text arguments (`grep /usr x` searches for the text "/usr")."""
    binary, args = os.path.basename(tokens[0]), tokens[1:]
    text_opts = _TEXT_OPTS.get(binary, frozenset())
    glued = _TEXT_GLUED.get(binary, ())
    pattern_opts = _PATTERN_OPTS.get(binary)
    # `-e X`, `-eX` and clusters (`-ne X`) all supply the pattern.
    has_pattern = pattern_opts is None or any(
        a.startswith(pattern_opts) or re.fullmatch(r"-[A-Za-z]*[ef]", a)
        for a in args)
    out: list[str] = []
    skip = False
    for a in args:
        if skip:
            skip = False
            if binary == "sed":
                out += _SED_FILE.findall(a)
            continue
        if a in text_opts or (binary in ("grep", "sed")
                              and re.fullmatch(r"-[A-Za-z]*e", a)):
            skip = True
            continue
        if glued and a.startswith(glued) and a != "--":
            continue
        if not has_pattern and not a.startswith("-"):
            has_pattern = True
            if binary == "sed":
                out += _SED_FILE.findall(a)
            continue
        out.append(a)
    return out


def _git_network(tokens: list[str]) -> str | None:
    """The git subcommand when it would contact a remote, else None. A
    `-c alias.x=…` definition counts: it can hide any command."""
    args = tokens[1:]
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "-c" and i + 1 < len(args) and args[i + 1].startswith("alias."):
            return "-c alias"
        i += 2 if args[i] in _GIT_VALUE_OPTS else 1
    if i >= len(args):
        return None
    sub, rest = args[i], args[i + 1:]
    if sub in _GIT_NETWORK:
        return sub
    if sub == "remote" and any(r in ("update", "add", "show", "set-url") for r in rest):
        return f"remote {rest[0]}"
    if sub == "archive" and any(r.startswith("--remote") for r in rest):
        return "archive --remote"
    return None


def host_refusal(tokens: list[str], root: str | Path, cwd: str | Path,
                 env: dict[str, str]) -> str | None:
    """Why this validated host command may not run, or None."""
    if os.path.basename(tokens[0]) == "git":
        net = _git_network(tokens)
        if net:
            return (f"`git {net}` is not available: this shell works only on "
                    "the local repository.")
    r, c = Path(root).resolve(), Path(cwd)
    for token in _path_tokens(tokens):
        for word in _words(token):
            if _outside(word, r, c, env):
                return (f"'{word}' is outside the repository. This shell only "
                        "reads files inside it: use paths relative to the "
                        "repo root.")
    return None


def image_leak(command: str) -> str | None:
    """Why this command may not run in the instance image, or None: it names
    a second, newer copy of a package (pip's vendored ones, conda's own)."""
    m = _IMAGE_COPIES.search(command)
    if not m:
        return None
    return (f"'{m.group(0)}' holds other packages' bundled copies, not this "
            "project. Work from the repository's own files.")
