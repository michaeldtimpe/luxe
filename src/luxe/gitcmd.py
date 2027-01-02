"""One place that spawns `git`.

Eight modules had their own two-to-five-line subprocess wrapper. The LAUNCH is
identical in all of them — build `["git", …]`, capture both streams as text,
bound it with a timeout — so it lives here once. What is NOT identical, and is
deliberately left at the call sites, is the ERROR POLICY: `chat.inspection`
reports the exception's `str()`, `gitkit.health` reports "git not found" /
"git timed out after Ns", `chat.status` swallows everything into `None`,
`tools.git` truncates and names the exit code. Those strings are user-visible
and each subsystem's own; folding them together would change output.

Two entry points because the two ways of pointing git at a repo are NOT
equivalent when the directory is missing:

- `run()` uses `git -C <repo>`, so a bad path comes back as a non-zero exit
  with git's message on stderr.
- `run_in()` uses `cwd=<repo>`, so a bad path raises `FileNotFoundError` /
  `NotADirectoryError` out of `Popen` — indistinguishable, at the call site,
  from git itself being absent.

Callers keep whichever form they already used. Neither function catches
anything: the exceptions are the signal.

Both forms pin the host git config that would otherwise corrupt captured output
(`_CONFIG_PINS`) and decode with `errors="replace"`.

Not for the benchmark path's exact-flag call sites (`pr.py`, `citations.py`,
`spec_validator.py`) — those construct their argv deliberately and stay raw
(they pin the same config themselves, plus the diff-format settings their
parsers depend on).
"""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from pathlib import Path

from luxe.secrets import scrubbed_env


#: Host git config that would corrupt CAPTURED output, pinned off at every
#: invocation (2026-08-12). `color.ui=always` in a user's ~/.gitconfig makes
#: git emit ANSI escapes even when stdout is a pipe — every consumer here
#: parses that output, and one of them grades a benchmark. A pager configured
#: to something that isn't `cat` can wedge or reformat. `--no-pager` is
#: belt-and-braces with `core.pager` for the versions that consult only one.
#: These are git's own defaults for a non-tty, so a default-config host sees
#: no change at all.
_CONFIG_PINS: tuple[str, ...] = ("-c", "color.ui=false", "-c", "core.pager=cat",
                                 "--no-pager")

#: Text decoding for every git call: a repo can hold a filename or a commit
#: message that is not valid UTF-8, and one bad byte must not discard the whole
#: output with a UnicodeDecodeError (`luxe.fswalk` sets the same precedent).
_DECODE = {"text": True, "errors": "replace"}

#: No git call reads luxe's stdin (2026-09-26; tools.sdd "No tool spawn
#: inherits luxe's stdin"). A credential or editor prompt on an inherited
#: stdin blocks for the whole timeout under a TTY and drains the session's
#: queued input under a pipe (`printf … | luxe chat`).
_NO_STDIN = {"stdin": subprocess.DEVNULL}

#: The pins for a call whose DIFF TEXT is parsed, for the raw call sites that
#: build their own argv (`pr.diff_against_base`,
#: `spec_validator._added_lines_from_diff`) — they live here, in the neutral
#: module, rather than in either caller. `diff.noprefix` and
#: `diff.mnemonicprefix` rewrite the `+++ b/<path>` header both parsers key on,
#: which would zero a grade with no error anywhere. Pair with `--no-ext-diff`
#: in the argv (`diff.external` replaces git's diff wholesale) and `parse_env()`.
DIFF_PARSE_PINS: tuple[str, ...] = (
    "-c", "color.ui=false",
    "-c", "diff.noprefix=false",
    "-c", "diff.mnemonicprefix=false",
    "-c", "core.pager=cat",
    "--no-pager",
)


def parse_env() -> dict[str, str]:
    """Environment for a git call whose output is parsed: no system config
    (the `-c` pins cover ~/.gitconfig and the repo, `GIT_CONFIG_NOSYSTEM`
    covers /etc/gitconfig) and no credential prompt on an inherited stdin.
    Built on `scrubbed_env()` like every git luxe spawns (see `_env`)."""
    env = scrubbed_env()
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _env() -> dict[str, str]:
    """The environment of EVERY git luxe spawns (2026-10-22): the process env
    minus secret-named variables (`luxe.secrets.scrubbed_env`). A hook
    (`.git/hooks/*`) or config-driven command (`diff.external`,
    `core.sshCommand`, a filter) runs inside this environment — one a model
    planted (via bash, or a repo that arrived poisoned; the fs write tools
    refuse `.git/**`) must not find credentials there. argv and pins are
    unchanged; the keep-list (SSH_AUTH_SOCK, GPG_TTY) still passes, so ssh
    and commit signing keep working."""
    return scrubbed_env()


def run(repo: str | Path, *args: str,
        timeout: float | None = None) -> subprocess.CompletedProcess:
    """`git -C <repo> <args…>`, output captured as text.

    A missing or non-repo `repo` returns a non-zero CompletedProcess rather
    than raising — git handles the path itself.
    """
    return subprocess.run(["git", "-C", str(repo), *_CONFIG_PINS, *args],
                          capture_output=True, timeout=timeout, env=_env(),
                          **_DECODE, **_NO_STDIN)


def run_in(repo: str | Path, *args: str,
           timeout: float | None = None,
           stdin: int | None = subprocess.DEVNULL) -> subprocess.CompletedProcess:
    """`git <args…>` with `cwd=<repo>`, output captured as text.

    Raises `FileNotFoundError` when `repo` does not exist OR when git is not on
    PATH — callers that distinguish the two must do so some other way.
    `stdin` defaults to DEVNULL (tools.sdd: no spawn inherits luxe's stdin);
    a hook-running call (`commit`) therefore cannot read the operator's
    terminal either.
    """
    return subprocess.run(["git", *_CONFIG_PINS, *args], cwd=str(repo),
                          capture_output=True, timeout=timeout, stdin=stdin,
                          env=_env(), check=False, **_DECODE)


def run_ok(repo: str | Path, *args: str,
           timeout: float | None = 10.0) -> tuple[bool, str]:
    """`run()` reduced to (succeeded?, text): stdout when git exited 0, else
    stderr, else the exception's own message. Everything stripped.

    The shape `chat.inspection` uses. `gitkit.health` wants the same tuple but
    with its own wording for a missing binary and a timeout, so it maps
    `run_in` itself — see the module docstring.
    """
    try:
        proc = run(repo, *args, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    return proc.returncode == 0, (proc.stdout if proc.returncode == 0
                                  else proc.stderr).strip()


def run_bytes(*args: str, cwd: str | Path | None = None,
              input: bytes | None = None,
              extra_env: Mapping[str, str | None] | None = None,
              timeout: float | None = None,
              ) -> subprocess.CompletedProcess[bytes]:
    """`git <args...>` with stdin, stdout and stderr as RAW BYTES.

    For file content (`chat.undostore`): the text runners decode with
    `errors="replace"`, which rewrites any byte that is not UTF-8. `input` is
    fed on a pipe; without it stdin is DEVNULL, never luxe's own. `extra_env`
    goes on top of the scrubbed environment; a value of None REMOVES that
    variable (an inherited `GIT_DIR` would otherwise redirect the call).
    Raises what `run_in` raises.
    """
    env = _env()
    for name, value in (extra_env or {}).items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    feed = _NO_STDIN if input is None else {"input": input}
    return subprocess.run(["git", *_CONFIG_PINS, *args],
                          cwd=None if cwd is None else str(cwd),
                          capture_output=True, timeout=timeout, env=env,
                          check=False, **feed)
