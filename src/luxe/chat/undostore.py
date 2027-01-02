"""Undo of agent edits: capture, journal and restore.

A store belongs to one session and one project root. Around each tool call
that may change files the caller does

    step = store.open_step("bash", run_id=..., turn=...)
    try: ...the call...
    finally: store.close_step(step)

and later `turns()`, `plan()` / `plan_redo()` and `apply()`. `plan` only
reads the user's files; `apply` is the only thing here that changes them, and
it is luxe acting on a user command, never a model tool.

What is captured, by tool:

- `write_file` / `edit_file`: the raw bytes before and after, for one path.
  Works for ignored and oversized files, nested repos and without a project.
- `bash`: a scan of the whole tree before and after, into a SHADOW git repo in
  the session folder. Ignored files are never scanned.

NOTHING is written to the user's `.git`. The shadow borrows its objects through
`objects/info/alternates`, has its own index, and its `info/attributes` turns
off every conversion and filter, so a blob holds exactly what is on disk. The
user's index is read by copying the file, so no git command ever opens it.
(One trace: git refreshes the MTIME of an object it finds it already has, also
a borrowed one. That is how git keeps it from being pruned; no byte changes.)

What was not captured is always reported: `uncovered` on a step result and on
a plan names the file, or `None` for a whole call, with the reason.

File states are dicts, as they stand in the journal: `{"kind": "absent"}`,
`{"kind": "file", "oid", "perm", "size"}`, `{"kind": "link", "oid", "size"}`;
`oid` is the git blob id of the raw content, whichever store holds it.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import time
import unicodedata
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from luxe import gitcmd

GIT, DIR, NONE = "git", "dir", "none"   # luxe.project kinds

WRITE_TOOLS = ("write_file", "edit_file")

TEMP_PREFIX = ".luxe-undo-"

#: Where an inherited variable could point a git call at another repo.
_GIT_LOCATION_VARS = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_PREFIX", "GIT_NAMESPACE",
)

#: The shadow's whole config. `precomposeunicode` and the `protect*` keys are
#: off so that a name is stored as it is on disk, and never skipped.
_SHADOW_CONFIG = """\
[core]
\trepositoryformatversion = {version}
\tbare = false
\tfilemode = true
\tsymlinks = true
\tignorecase = false
\tprecomposeunicode = false
\tprotectHFS = false
\tprotectNTFS = false
\tautocrlf = false
\tfsmonitor = false
\tuntrackedCache = false
\thooksPath = /dev/null
\texcludesFile = /dev/null
\tattributesFile = /dev/null
\tfsync = objects
[gc]
\tauto = 0
"""
_SHADOW_ATTRIBUTES = b"* -text -filter -ident -working-tree-encoding\n"

ABSENT: dict[str, Any] = {"kind": "absent"}


class UndoError(Exception):
    """A capture or restore that could not be done; the text is for the user."""


@dataclass(frozen=True)
class Bounds:
    """Limits of one bash scan. Write-tool pre-images have none."""
    file_bytes: int = 10 * 1024 * 1024
    scan_bytes: int = 200 * 1024 * 1024
    scan_files: int = 50_000
    seconds: float = 10.0


DEFAULT_BOUNDS = Bounds()


# --- what callers see --------------------------------------------------------

@dataclass(frozen=True)
class Uncovered:
    """Something undo does not know. `path` None: the whole call."""
    path: str | None
    reason: str
    size: int | None = None


@dataclass
class Step:
    """An open step. Opaque to the caller, except `problem`: why this call
    is not covered, or None."""
    id: str
    tool: str
    path: str | None = None
    pre: dict | None = None
    scan: "_Scan | None" = None
    new_dirs: list[str] = field(default_factory=list)
    problem: str | None = None
    recorded: bool = True


@dataclass(frozen=True)
class StepResult:
    changed: list[str]
    uncovered: list[Uncovered]


@dataclass(frozen=True)
class TurnRow:
    """One row of `/undo list`; `n` counts from 1 = newest."""
    n: int
    run_id: str
    turn: str
    files: list[str]
    added: int
    deleted: int
    bash_runs: int
    uncovered: list[Uncovered]
    incomplete: bool            # a call with no recorded end


@dataclass(frozen=True)
class Conflict:
    path: str
    reason: str
    forceable: bool = True


@dataclass
class Plan:
    """What an undo or redo would do. `refusal` set: `apply` will refuse."""
    op: str                                     # "undo" | "redo"
    n: int = 1
    skip: bool = False
    force: bool = False
    steps: list[str] = field(default_factory=list)
    rows: list[TurnRow] = field(default_factory=list)
    restore: list[str] = field(default_factory=list)    # content comes back
    delete: list[str] = field(default_factory=list)
    already: list[str] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)    # conflicts left alone
    uncovered: list[Uncovered] = field(default_factory=list)
    resuming: bool = False      # finishes an operation that was cut short
    refusal: str | None = None
    notes: list[str] = field(default_factory=list)
    bash_runs: int = 0
    committed_from: str | None = None   # HEAD before the agent's first commit
    switched_from: str | None = None    # branch the agent left
    index_changed: bool = False
    _undo_id: str = ""
    _items: list[dict] = field(default_factory=list)
    _dirs: list[str] = field(default_factory=list)
    _of: str | None = None              # the undo a redo takes back

    @property
    def ok(self) -> bool:
        return self.refusal is None


@dataclass
class Result:
    op: str
    ok: bool
    message: str
    resumed: bool = False
    restored: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    already: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    plan: Plan | None = None


# --- small helpers -----------------------------------------------------------

def blob_id(data: bytes, width: int = 40) -> str:
    """git's blob id of `data`; `width` 64 is a sha256 repo."""
    algo = hashlib.sha256 if width == 64 else hashlib.sha1
    return algo(b"blob %d\0" % len(data) + data).hexdigest()


def _same(a: dict, b: dict) -> bool:
    """Equal as far as undo is concerned: kind, content, executable bit."""
    return (a["kind"] == b["kind"] and a.get("oid") == b.get("oid")
            and bool(a.get("perm", 0) & 0o100) == bool(b.get("perm", 0) & 0o100))


def _fold(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _prefixes(rel: str) -> Iterator[str]:
    """`a/b/c` -> `a`, `a/b`, `a/b/c`."""
    parts = rel.split("/")
    for i in range(1, len(parts) + 1):
        yield "/".join(parts[:i])


def _bad_path(rel: str) -> str | None:
    parts = rel.split("/")
    if not rel or os.path.isabs(rel) or any(p in ("", ".", "..") for p in parts) or "\0" in rel:
        return "path leaves the project"
    if any(_fold(p) == ".git" for p in parts):
        return "path is inside git metadata"
    return None


def _fsync_dir(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError:
        pass                    # some filesystems refuse it on a directory
    finally:
        os.close(fd)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def _line_counts(old: bytes, new: bytes) -> tuple[int, int]:
    """(+, -) by counting lines; a moved line counts as unchanged."""
    if b"\0" in old[:8000] or b"\0" in new[:8000]:
        return 0, 0
    a, b = Counter(old.splitlines()), Counter(new.splitlines())
    return sum((b - a).values()), sum((a - b).values())


class _Disk:
    """Exact-name view of the tree below `root`.

    On a case-insensitive volume `lstat("foo")` succeeds for `Foo`, so every
    component is checked against the directory listing. Listings are cached:
    make a new one per decision."""

    def __init__(self, root: Path):
        self.root = root
        self._names: dict[str, set[str]] = {}

    def names(self, rel_dir: str) -> set[str]:
        if rel_dir not in self._names:
            try:
                self._names[rel_dir] = set(os.listdir(self.root / rel_dir))
            except OSError:
                self._names[rel_dir] = set()
        return self._names[rel_dir]

    def look(self, rel: str) -> tuple[os.stat_result | None, str | None, str | None]:
        """(lstat, blocker, why). No stat: nothing of that exact name is
        there. The blocker is the component in the way: a parent that is not a
        real directory, or an entry whose name differs only in case."""
        parent = ""
        st = None
        for here in _prefixes(rel):
            try:
                st = os.lstat(self.root / here)
            except (FileNotFoundError, NotADirectoryError):
                return None, None, None
            name = here.rsplit("/", 1)[-1]
            names = self.names(parent)
            if name not in names:
                twin = next((n for n in names if _fold(n) == _fold(name)), name)
                return None, f"{parent}/{twin}".lstrip("/"), "a name that differs only in case"
            if here != rel and not stat.S_ISDIR(st.st_mode):
                what = "a symlink" if stat.S_ISLNK(st.st_mode) else "a file"
                return None, here, f"{what} where a folder was"
            parent = here
        return st, None, None

    def read(self, rel: str) -> tuple[dict, bytes, int] | None:
        """(state without oid, content, mode) or None for absent. A folder is
        "no file here". Raises UndoError for a device, socket or pipe."""
        st, _, _ = self.look(rel)
        if st is None or stat.S_ISDIR(st.st_mode):
            return None
        full = self.root / rel
        if stat.S_ISLNK(st.st_mode):
            data = os.fsencode(os.readlink(full))
            return {"kind": "link", "size": len(data)}, data, st.st_mode
        if stat.S_ISREG(st.st_mode):
            data = full.read_bytes()
            perm = stat.S_IMODE(st.st_mode) & 0o777
            return {"kind": "file", "perm": perm, "size": len(data)}, data, st.st_mode
        raise UndoError("not a regular file")

    def state(self, rel: str, width: int = 40) -> dict:
        got = self.read(rel)
        if got is None:
            return dict(ABSENT)
        return {**got[0], "oid": blob_id(got[1], width)}

    def canonical(self, rel: str) -> str:
        """`rel` in the spelling the disk uses, for the parts that exist."""
        out = ""
        for name in rel.split("/"):
            names = self.names(out)
            if name not in names and os.path.lexists(self.root / out / name):
                name = next((n for n in names if _fold(n) == _fold(name)), name)
            out = f"{out}/{name}".lstrip("/")
        return out


# --- storage: on disk, or in memory ------------------------------------------

class _DiskStorage:
    """`journal.jsonl` and `blobs/` in one session's undo folder."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.journal = folder / "journal.jsonl"
        self.blobs = folder / "blobs"

    def _mkdir(self, folder: Path) -> None:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)

    def append(self, record: dict) -> None:
        """One whole line, on the disk before this returns."""
        self._mkdir(self.folder)
        fresh = not self.journal.exists()
        line = json.dumps(record, separators=(",", ":")).encode() + b"\n"
        fd = os.open(self.journal, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            size = os.fstat(fd).st_size
            if size and os.pread(fd, 1, size - 1) != b"\n":
                line = b"\n" + line         # a line cut short by a crash
            _write_all(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
        if fresh:
            _fsync_dir(self.folder)

    def records(self) -> tuple[list[dict], int]:
        """(records, number of unreadable lines)."""
        try:
            raw = self.journal.read_bytes()
        except FileNotFoundError:
            return [], 0
        out, damaged = [], 0
        for line in raw.split(b"\n"):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                rec["kind"]
            except (ValueError, TypeError, KeyError):
                damaged += 1
                continue
            out.append(rec)
        return out, damaged

    def put(self, oid: str, data: bytes) -> None:
        target = self.blobs / oid
        if target.exists():
            return
        self._mkdir(self.folder)
        self._mkdir(self.blobs)
        tmp = self.blobs / f"tmp-{uuid.uuid4().hex}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            _write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, target)
        _fsync_dir(self.blobs)

    def get(self, oid: str) -> bytes | None:
        try:
            return (self.blobs / oid).read_bytes()
        except OSError:
            return None


class _MemoryStorage:
    """The same, for an ephemeral session. Touches no file."""

    def __init__(self) -> None:
        self._records: list[dict] = []
        self._blobs: dict[str, bytes] = {}

    def append(self, record: dict) -> None:
        self._records.append(json.loads(json.dumps(record)))

    def records(self) -> tuple[list[dict], int]:
        return list(self._records), 0

    def put(self, oid: str, data: bytes) -> None:
        self._blobs[oid] = data

    def get(self, oid: str) -> bytes | None:
        return self._blobs.get(oid)


# --- the shadow repo ---------------------------------------------------------

@dataclass
class _UserRepo:
    top: Path
    prefix: str             # root relative to top: "" or "sub/"
    git_dir: Path
    index: Path
    exclude: Path
    objects: Path
    width: int              # hex digits of an object id


@dataclass
class _Scan:
    """One look at the tree. `error` set: nothing else is usable."""
    started: float
    error: str | None = None
    tree: str = ""
    perms: dict[str, int] = field(default_factory=dict)
    left_out: dict[str, tuple] = field(default_factory=dict)    # path -> (signature, reason, size)
    nested: dict[str, str | None] = field(default_factory=dict)  # "sub/" -> fingerprint
    ignored: set[str] = field(default_factory=set)              # "x.log", "build/"
    forced: set[str] = field(default_factory=set)               # tracked though ignored
    rules: bytes = b""
    repo: _UserRepo | None = None
    head: str | None = None
    branch: str | None = None
    index_print: str | None = None


def _user_git(root: Path, *args: str, timeout: float) -> subprocess.CompletedProcess[bytes]:
    """A read-only question to the user's repo; never one that opens the index."""
    try:
        return gitcmd.run_bytes(
            "-C", str(root), *args, timeout=timeout,
            extra_env={**dict.fromkeys(_GIT_LOCATION_VARS), "GIT_OPTIONAL_LOCKS": "0",
                       "GIT_TERMINAL_PROMPT": "0"})
    except subprocess.TimeoutExpired:
        raise UndoError(f"git {args[0]} took more than {timeout:.1f} s") from None


def _find_repo(root: Path, timeout: float) -> _UserRepo | None:
    """The git repo `root` is in, or None. A `.git` that git itself refuses
    (ownership, damage) raises: its exclude rules would be unknown."""
    proc = _user_git(root, "rev-parse", "--path-format=absolute", "--show-toplevel",
                     "--git-dir", "--git-path", "index", "--git-path", "info/exclude",
                     "--git-path", "objects", "--show-object-format", "--show-prefix",
                     timeout=timeout)
    if proc.returncode != 0:
        if any(os.path.lexists(p / ".git") for p in (root, *root.parents)):
            raise UndoError("git cannot read this repository: "
                            + proc.stderr.decode(errors="replace").strip()[:200])
        return None
    lines = os.fsdecode(proc.stdout).split("\n")
    if len(lines) < 7:
        raise UndoError("git gave an unexpected answer about this repository")
    top, git_dir, index, exclude, objects, fmt, prefix = lines[:7]
    return _UserRepo(Path(top), prefix, Path(git_dir), Path(index), Path(exclude),
                     Path(objects), 64 if fmt == "sha256" else 40)


class _Shadow:
    """The private repo for one root. Every call names it with `--git-dir`,
    the user's tree with `--work-tree`, and an index file of its own."""

    def __init__(self, folder: Path, root: Path, session_dir: Path, bounds: Bounds):
        self.root = root
        self.dir = folder / (hashlib.sha256(os.fsencode(root)).hexdigest()[:16] + ".git")
        self.index = self.dir / "undo-index"
        self.session_dir = session_dir
        self.bounds = bounds
        self._deadline = float("inf")

    def _left(self) -> float:
        """Seconds until the scan's deadline; raises once it has passed."""
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise UndoError(f"the scan took more than {self.bounds.seconds:g} s")
        return left

    def git(self, *args: str, top: Path | None = None, index: Path | None = None,
            input: bytes | None = None, check: bool = True,
            timeout: float | None = None) -> subprocess.CompletedProcess[bytes]:
        if timeout is None:
            timeout = self._left()
        drop = {k: None for k in os.environ if k.startswith("GIT_")}
        env = {**drop, "GIT_INDEX_FILE": str(index or self.index),
               "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_ATTR_NOSYSTEM": "1",
               "GIT_NO_REPLACE_OBJECTS": "1", "GIT_LITERAL_PATHSPECS": "1",
               "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
        where = [f"--git-dir={self.dir}"]
        if top is not None:
            where.append(f"--work-tree={top}")
        try:
            proc = gitcmd.run_bytes(*where, *args, cwd=top or self.dir, input=input,
                                    extra_env=env, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise UndoError(f"the scan took more than {self.bounds.seconds:g} s") from None
        if check and proc.returncode != 0:
            name = args[2] if args[0] == "-c" else args[0]
            raise UndoError(f"git {name} failed: "
                            + proc.stderr.decode(errors="replace").strip()[:200])
        return proc

    def _prepare(self, repo: _UserRepo | None) -> bytes:
        """Create the shadow if needed, and bring the borrowed objects and the
        exclude rules up to date. Returns the rules."""
        info = self.dir / "info"
        if not (info / "attributes").exists():      # written last
            width = repo.width if repo else 40
            self.dir.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.dir.mkdir(exist_ok=True, mode=0o700)
            for sub in ("objects/info", "objects/pack", "refs", "info"):
                (self.dir / sub).mkdir(parents=True, exist_ok=True)
            config = _SHADOW_CONFIG.format(version=int(width == 64))
            if width == 64:
                config += "[extensions]\n\tobjectFormat = sha256\n"
            (self.dir / "config").write_text(config)
            (self.dir / "HEAD").write_text("ref: refs/heads/none\n")
            (info / "attributes").write_bytes(_SHADOW_ATTRIBUTES)
        if repo and "\n" not in str(repo.objects):
            (self.dir / "objects/info/alternates").write_bytes(os.fsencode(repo.objects) + b"\n")
        # git reads the user-wide file first and lets info/exclude overrule it.
        rules = []
        for source in (self._excludes_file(repo), repo.exclude if repo else None):
            if source is not None and source.is_file():
                rules.append(source.read_bytes().removeprefix(b"\xef\xbb\xbf"))
        text = b"\n".join(rules) + b"\n"
        (info / "exclude").write_bytes(text)
        return text

    def _excludes_file(self, repo: _UserRepo | None) -> Path | None:
        proc = _user_git(self.root, "config", "--type=path", "--get", "core.excludesFile",
                         timeout=self._left())
        named = os.fsdecode(proc.stdout).rstrip("\n") if proc.returncode == 0 else ""
        if named:
            return (repo.top if repo else self.root) / named
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
        return Path(base, "git", "ignore")

    def _tracked(self, repo: _UserRepo) -> tuple[set[str], set[str], str]:
        """(files, submodules, fingerprint) of the user's index, from a COPY."""
        copy = self.dir / "user-index"
        try:
            copy.write_bytes(repo.index.read_bytes())
        except FileNotFoundError:
            copy.unlink(missing_ok=True)        # nothing staged or committed yet
        for shared in (n for n in os.listdir(repo.git_dir) if n.startswith("sharedindex.")):
            shutil.copyfile(repo.git_dir / shared, self.dir / shared)
        out = self.git("ls-files", "-s", "-z", top=repo.top, index=copy).stdout
        files, subs = set(), set()
        for entry in out.split(b"\0")[:-1]:
            meta, name = entry.split(b"\t", 1)
            (subs if meta.startswith(b"160000") else files).add(os.fsdecode(name))
        return files, subs, hashlib.sha256(out).hexdigest()

    def scan(self, before: _Scan | None = None) -> _Scan:
        """Record the tree. With `before`, files that one saw stay in view
        even if the call has made them ignored."""
        scan = _Scan(started=time.time())
        self._deadline = time.monotonic() + self.bounds.seconds
        try:
            self._scan(scan, before)
        except (UndoError, OSError, subprocess.SubprocessError, ValueError) as e:
            scan.error = str(e) or type(e).__name__
            if time.monotonic() >= self._deadline:
                scan.error = f"the scan took more than {self.bounds.seconds:g} s"
            self.index.unlink(missing_ok=True)      # may be half-updated
        finally:
            self._deadline = float("inf")
        return scan

    def _scan(self, scan: _Scan, before: _Scan | None) -> None:
        repo = scan.repo = _find_repo(self.root, self._left())
        if before is not None and (before.repo is None) != (repo is None):
            raise UndoError("the call created or removed the git repository itself")
        scan.rules = self._prepare(repo)
        # Left behind by a git that was killed; nobody else uses this index.
        Path(f"{self.index}.lock").unlink(missing_ok=True)
        top, prefix = (repo.top, repo.prefix) if repo else (self.root, "")
        below = ["--", prefix] if prefix else []
        tracked: set[str] = set()
        nested: set[str] = set()
        if repo:
            tracked, subs, scan.index_print = self._tracked(repo)
            nested |= {s + "/" for s in subs if s.startswith(prefix)}
            head = _user_git(self.root, "rev-parse", "-q", "--verify", "HEAD", timeout=self._left())
            scan.head = head.stdout.decode().strip() or None
            ref = _user_git(self.root, "symbolic-ref", "-q", "HEAD", timeout=self._left())
            scan.branch = os.fsdecode(ref.stdout).strip().removeprefix("refs/heads/") or None

        # An index that does not exist: "others" is then every file not ignored.
        nothing = self.dir / "no-index"

        def listing(*flags: str, index: Path = nothing) -> list[str]:
            out = self.git("ls-files", "-z", *flags, *below, top=top, index=index).stdout
            return [os.fsdecode(n) for n in out.split(b"\0")[:-1]]

        found = set()
        for name in listing("--others", "--exclude-standard"):
            (nested if name.endswith("/") else found).add(name)
        if before is None:
            scan.ignored = set(listing("--others", "--ignored", "--exclude-standard",
                                       "--directory"))
        disk = _Disk(top)
        extra = {n for n in tracked if n.startswith(prefix)}
        if before is not None:
            extra |= {prefix + n for n in (*before.perms, *before.left_out)}
        for name in extra - found:
            if disk.look(name)[0] is not None:
                found.add(name)
                if name in tracked:
                    scan.forced.add(name)
        own = os.path.relpath(self.session_dir, top) + "/"

        names, total = [], 0
        for name in sorted(found):
            base = name.rsplit("/", 1)[-1]
            if name.startswith(own) or base.startswith(TEMP_PREFIX) or _bad_path(name):
                continue
            try:
                st = os.lstat(top / name)
            except (FileNotFoundError, NotADirectoryError):
                continue
            rel = name[len(prefix):]
            sign = (st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            if stat.S_ISREG(st.st_mode):
                if st.st_size > self.bounds.file_bytes:
                    scan.left_out[rel] = (sign, "over the size limit", st.st_size)
                    continue
                if not os.access(top / name, os.R_OK):
                    scan.left_out[rel] = (sign, "not readable", st.st_size)
                    continue
            elif not stat.S_ISLNK(st.st_mode):
                continue
            names.append(name)
            total += st.st_size
            scan.perms[rel] = stat.S_IMODE(st.st_mode) & 0o777
            if len(names) > self.bounds.scan_files:
                raise UndoError(f"more than {self.bounds.scan_files} files")
            if total > self.bounds.scan_bytes:
                raise UndoError(f"more than {self.bounds.scan_bytes} bytes of files")

        gone = set(listing("--cached", index=self.index)) - set(names)
        if gone:
            null = b"0 " + b"0" * (repo.width if repo else 40) + b"\t"
            self.git("update-index", "-z", "--index-info", top=top,
                     input=b"".join(null + os.fsencode(n) + b"\0" for n in sorted(gone)))
        # New content streams into one pack: a file per object costs about 1 ms
        # each, so a large tree git does not know would never fit the bound.
        done = self.git("-c", "core.bigFileThreshold=1", "update-index", "--add", "--remove",
                        "-z", "--stdin", top=top,
                        input=b"".join(os.fsencode(n) + b"\0" for n in names))
        if b"gnoring path" in done.stderr:
            raise UndoError(done.stderr.decode(errors="replace").strip()[:200])
        scan.tree = self.git("write-tree", top=top).stdout.decode().strip()
        scan.nested = {n[len(prefix):]: self._nested_print(top / n) for n in nested}
        scan.ignored = {n[len(prefix):] for n in scan.ignored if n != prefix}
        scan.forced = {n[len(prefix):] for n in scan.forced}

    def _nested_print(self, folder: Path) -> str | None:
        """Names, sizes and times of a nested repo's files: enough to say
        that it changed. None: too many to look at."""
        seen = hashlib.sha256()
        count = 0
        for base, dirs, files in os.walk(folder):
            dirs[:] = sorted(d for d in dirs if d != ".git")
            for name in sorted(files):
                if name == ".git":
                    continue
                count += 1
                if count > self.bounds.scan_files or time.monotonic() > self._deadline:
                    return None
                st = os.lstat(os.path.join(base, name))
                seen.update(f"{os.path.join(base, name)!r} {st.st_size} {st.st_mtime_ns} "
                            f"{st.st_ctime_ns}\n".encode())
        return seen.hexdigest()

    def changes(self, pre: str, post: str, prefix: str,
                perms: tuple[dict, dict]) -> list[dict]:
        """Path, pre, post, +, - for every file that differs."""
        below = [f"--relative={prefix}"] if prefix else []
        out = self.git("diff-tree", "-r", "-z", "--no-renames", "--no-ext-diff",
                       "--no-textconv", "--no-abbrev", "--raw", "--numstat", *below,
                       pre, post, timeout=60).stdout
        fields = iter(out.split(b"\0")[:-1])
        found: dict[str, dict] = {}
        for item in fields:
            if item.startswith(b":"):
                old, new, old_id, new_id, _ = item[1:].decode().split(" ")
                rel = os.fsdecode(next(fields))
                found[rel] = {"path": rel, "add": 0, "del": 0,
                              "pre": _git_state(old, old_id, perms[0].get(rel)),
                              "post": _git_state(new, new_id, perms[1].get(rel))}
            else:
                add, cut, name = item.split(b"\t", 2)
                if add != b"-":
                    found[os.fsdecode(name)].update(add=int(add), **{"del": int(cut)})
        sizes = self.sizes({s["oid"] for c in found.values()
                            for s in (c["pre"], c["post"]) if "oid" in s})
        for change in found.values():
            for state in (change["pre"], change["post"]):
                if "oid" in state:
                    state["size"] = sizes.get(state["oid"], 0)
        return list(found.values())

    def sizes(self, oids: Iterable[str]) -> dict[str, int]:
        """Those of `oids` that exist, with their sizes."""
        oids = sorted(oids)
        if not oids or not self.dir.is_dir():
            return {}
        out = self.git("cat-file", "--batch-check", timeout=60, check=False,
                       input="".join(o + "\n" for o in oids).encode()).stdout
        rows = (line.split() for line in out.decode(errors="replace").splitlines())
        return {r[0]: int(r[2]) for r in rows if len(r) == 3 and r[1] == "blob"}

    def get(self, oid: str) -> bytes | None:
        if not self.dir.is_dir():
            return None
        proc = self.git("cat-file", "blob", oid, timeout=60, check=False)
        return proc.stdout if proc.returncode == 0 else None


def _git_state(mode: str, oid: str, perm: int | None) -> dict:
    if mode == "000000":
        return dict(ABSENT)
    if mode == "120000":
        return {"kind": "link", "oid": oid}
    return {"kind": "file", "oid": oid,
            "perm": perm if perm is not None else (0o755 if mode == "100755" else 0o644)}


# --- the store ---------------------------------------------------------------

@dataclass
class _History:
    """The journal, read."""
    steps: list[dict] = field(default_factory=list)     # step_open + "close"
    undone: set[str] = field(default_factory=set)
    unfinished: dict | None = None                      # an undo_begin
    redoable: list[dict] = field(default_factory=list)  # newest last
    damaged: int = 0


def _close_changes(step: dict) -> list[dict]:
    return (step.get("close") or {}).get("changes", [])


def _step_uncovered(step: dict) -> list[Uncovered]:
    rows = (step.get("close") or {}).get("uncovered", [])
    return [Uncovered(r["path"], r["reason"], r.get("size")) for r in rows]


def _touched(step: dict) -> bool:
    """Files changed, or may have (a call with no recorded end)."""
    return (step.get("close") is None or bool(_close_changes(step))
            or any(u.path for u in _step_uncovered(step)))


class UndoStore:
    """Undo for one project root, kept in `folder` (`<session>/undo`).

    `root` is the folder the tools' paths are relative to. `kind` is the
    project's: with `none` only the write tools are covered. `after_step` is
    for the tests: called after every single thing `apply` does."""

    def __init__(self, folder: str | Path, root: str | Path, kind: str = GIT, *,
                 bounds: Bounds = DEFAULT_BOUNDS):
        folder = Path(folder)
        self._setup(_DiskStorage(folder), root, kind)
        if kind in (GIT, DIR):
            self._shadow = _Shadow(folder.resolve(), self.root, folder.resolve().parent, bounds)

    def _setup(self, storage: Any, root: str | Path, kind: str) -> None:
        self.root = Path(root).resolve()
        self.kind = kind
        self._storage = storage
        self._shadow: _Shadow | None = None
        self._no_bash = "there is no project"
        self._width: int | None = None
        self._known_stores: list[Any] | None = None
        self._lost: list[str] = []          # journal writes that failed
        self.after_step: Callable[[str, str], None] = lambda what, name: None

    # -- capture --

    def open_step(self, tool: str, *, run_id: str, turn: str | int = "",
                  path: str | None = None) -> Step:
        """Record the state BEFORE a call. `path` is what a write tool was
        given; without it the whole tree is scanned. Never raises for a
        capture that fails: the step carries the `problem`."""
        step = Step(uuid.uuid4().hex, tool)
        record: dict[str, Any] = {"kind": "step_open", "id": step.id, "root": str(self.root),
                                  "run": run_id, "turn": str(turn), "tool": tool,
                                  "time": time.time()}
        try:
            if path is not None:
                self._open_write(step, path)
                record.update(path=step.path, pre=step.pre, dirs=step.new_dirs)
            elif self._shadow is None:
                step.problem = self._no_bash
            else:
                step.scan = self._shadow.scan()
                step.problem = step.scan.error
                if step.problem is None:
                    record.update(_scan_record(step.scan))
        except (UndoError, OSError, ValueError, subprocess.SubprocessError) as e:
            step.problem = str(e) or type(e).__name__
            if path is not None:
                step.problem = f"{path}: {step.problem}"
        if step.problem is not None:
            record["problem"] = step.problem
        self._record(record, step)
        return step

    def _record(self, record: dict, step: Step) -> None:
        try:
            self._storage.append(record)
        except OSError as e:
            step.recorded = False
            step.problem = f"the undo journal could not be written: {e}"
            self._lost.append(f"a {step.tool} call is not in the undo history ({e})")

    def _id_width(self) -> int:
        if self._width is None:
            repo = None
            if self.kind == GIT:
                try:
                    repo = _find_repo(self.root, 10.0)
                except (UndoError, OSError, subprocess.SubprocessError):
                    pass
            self._width = repo.width if repo else 40
        return self._width

    def _capture(self, rel: str) -> tuple[dict, bytes]:
        got = _Disk(self.root).read(rel)
        if got is None:
            return dict(ABSENT), b""
        state, data, _ = got
        state["oid"] = blob_id(data, self._id_width())
        self._storage.put(state["oid"], data)
        return state, data

    def _open_write(self, step: Step, path: str) -> None:
        # Where the tool's write lands: through symlinks, as `fs._resolve_rel`.
        target = (self.root / path).resolve()
        if not target.is_relative_to(self.root) or target == self.root:
            raise UndoError("path leaves the project")
        rel = _Disk(self.root).canonical(target.relative_to(self.root).as_posix())
        if bad := _bad_path(rel):
            raise UndoError(bad)
        step.path = rel
        step.new_dirs = [p for p in _prefixes(rel)
                         if p != rel and not os.path.lexists(self.root / p)]
        step.pre, _ = self._capture(rel)

    def close_step(self, step: Step) -> StepResult:
        """Record the state AFTER the call, also one that failed."""
        if not step.recorded:
            return StepResult([], [Uncovered(step.path, step.problem or "")])
        record: dict[str, Any] = {"kind": "step_close", "id": step.id, "changes": [],
                                  "uncovered": []}
        problem = step.problem
        if problem is None:
            try:
                if step.scan is not None:
                    self._close_bash(step.scan, record)
                else:
                    self._close_write(step, record)
            except (UndoError, OSError, ValueError, subprocess.SubprocessError) as e:
                problem = str(e) or type(e).__name__
        if problem is not None:
            record["uncovered"].append({"path": step.path, "reason": problem, "size": None})
        self._record(record, step)
        if not step.recorded:
            return StepResult([], [Uncovered(step.path, step.problem or "")])
        return StepResult([c["path"] for c in record["changes"]],
                          _step_uncovered({"close": record}))

    def _close_write(self, step: Step, record: dict) -> None:
        assert step.path is not None and step.pre is not None
        post, data = self._capture(step.path)
        if _same(step.pre, post):
            return
        old = self._object(step.pre["oid"]) or b"" if "oid" in step.pre else b""
        add, cut = _line_counts(old, data)
        record["changes"] = [{"path": step.path, "pre": step.pre, "post": post,
                              "add": add, "del": cut}]

    def _close_bash(self, pre: _Scan, record: dict) -> None:
        assert self._shadow is not None
        post = self._shadow.scan(before=pre)
        if post.error is not None:
            raise UndoError(post.error)
        record["after"] = _scan_record(post)
        uncovered = {}
        for rel in pre.left_out.keys() | post.left_out.keys():
            old, new = pre.left_out.get(rel), post.left_out.get(rel)
            if old is None or new is None or old[0] != new[0]:
                _, reason, size = new or old    # type: ignore[misc]
                what = "changed" if old and (new or rel in post.perms) else (
                    "deleted" if old else "changed" if rel in pre.perms else "created")
                uncovered[rel] = (f"{what}; {reason}", size)
        changes = self._shadow.changes(pre.tree, post.tree, pre.repo.prefix if pre.repo else "",
                                       (pre.perms, post.perms))
        changes = [c for c in changes if c["path"] not in uncovered]

        # A file that "appeared" may only have come into view: it was ignored,
        # or in a nested repo. Undo must not delete it as the agent's.
        hidden = []
        for c in changes:
            if c["pre"]["kind"] != "absent":
                continue
            rel = c["path"]
            parents = {p + "/" for p in _prefixes(rel)}
            if parents & pre.nested.keys():
                hidden.append((rel, True))
            elif rel in pre.ignored or parents & pre.ignored:
                st = os.lstat(self.root / rel)
                hidden.append((rel, rel in post.forced or st.st_ctime < pre.started))
        rules_changed = (pre.rules != post.rules or any(sure for _, sure in hidden)
                         or any(c["path"].rsplit("/", 1)[-1] == ".gitignore" for c in changes))
        if rules_changed:
            for rel, _ in hidden:
                uncovered[rel] = ("it was ignored or in a nested repo before the call", None)
        record["changes"] = [c for c in changes if c["path"] not in uncovered]
        unknown = []
        for rel in sorted(pre.nested.keys() | post.nested.keys()):
            old_print, new_print = pre.nested.get(rel, ""), post.nested.get(rel, "")
            if old_print is None or new_print is None:
                unknown.append({"path": None, "size": None, "reason":
                                f"{rel} is a nested repo too large to check; not covered"})
            elif old_print != new_print:
                uncovered[rel] = ("changed; a nested repo or submodule is not covered", None)
        record["uncovered"] = [{"path": p, "reason": r, "size": s}
                               for p, (r, s) in sorted(uncovered.items())] + unknown

    # -- history --

    def add_parent(self, folder: str | Path) -> None:
        """This session continues another: its turns can be undone from here
        for as long as its undo folder exists."""
        self._storage.append({"kind": "parent", "folder": str(Path(folder).resolve())})
        self._known_stores = None

    def _chain(self) -> tuple[list[dict], int, list[Any]]:
        """(records oldest first, damaged lines, every storage involved)."""
        records, damaged = self._storage.records()
        stores, seen = [self._storage], {getattr(self._storage, "folder", None)}
        current = records
        while True:
            parent = next((Path(r["folder"]) for r in current if r["kind"] == "parent"), None)
            if parent is None or parent in seen or not parent.is_dir():
                return records, damaged, stores
            seen.add(parent)
            stores.append(_DiskStorage(parent))
            current, bad = stores[-1].records()
            records, damaged = current + records, damaged + bad

    def _history(self) -> _History:
        records, damaged, _ = self._chain()
        h = _History(damaged=damaged)
        by_id: dict[str, dict] = {}
        begun: dict[str, dict] = {}
        for rec in records:
            kind = rec["kind"]
            if kind == "step_close":
                if (step := by_id.get(rec["id"])) is not None:
                    step["close"] = rec
                    if _touched(step):
                        h.redoable.clear()
                continue
            if kind == "undo_end":
                if (begin := begun.pop(rec["id"], None)) is None:
                    continue
                if begin["op"] == "undo":
                    h.undone |= set(begin["steps"])
                    h.redoable.append({**begin, "done": rec["done"]})
                else:
                    h.undone -= set(begin["steps"])
                    h.redoable = [u for u in h.redoable if u["id"] != begin["of"]]
                continue
            if rec.get("root") != str(self.root):
                continue
            if kind == "step_open":
                by_id[rec["id"]] = step = dict(rec)
                h.steps.append(step)
            elif kind == "undo_begin":
                begun[rec["id"]] = rec
        h.unfinished = next(reversed(begun.values()), None)
        return h

    def turns(self) -> list[TurnRow]:
        """Turns that changed files and are not undone, newest first."""
        return self._rows(self._history())

    def _rows(self, h: _History) -> list[TurnRow]:
        runs: dict[str, list[dict]] = {}
        for step in h.steps:
            if step["id"] not in h.undone:
                runs.setdefault(step["run"], []).append(step)
        rows = []
        for run, steps in reversed(runs.items()):
            if not any(_touched(s) for s in steps):
                continue
            changes = [c for s in steps for c in _close_changes(s)]
            rows.append(TurnRow(
                n=len(rows) + 1, run_id=run, turn=steps[0]["turn"],
                files=sorted({c["path"] for c in changes}),
                added=sum(c["add"] for c in changes), deleted=sum(c["del"] for c in changes),
                bash_runs=sum(s["tool"] not in WRITE_TOOLS for s in steps),
                uncovered=[u for s in steps for u in _step_uncovered(s)],
                incomplete=any(s.get("close") is None for s in steps)))
        return rows

    # -- objects --

    def _stores(self) -> list[Any]:
        if self._known_stores is None:
            self._known_stores = self._chain()[2]
        return self._known_stores

    def _object(self, oid: str) -> bytes | None:
        """The content, or None if it is gone or damaged."""
        for store in self._stores():
            data = store.get(oid)
            if data is None and (shadow := self._shadow_in(store)) is not None:
                data = shadow.get(oid)
            if data is not None and blob_id(data, len(oid)) == oid:
                return data
        return None

    def _shadow_in(self, store: Any) -> _Shadow | None:
        if self._shadow is None or store is self._storage:
            return self._shadow
        return _Shadow(store.folder, self.root, store.folder.parent, self._shadow.bounds)

    def _missing(self, oids: set[str]) -> set[str]:
        for store in self._stores():
            oids = {o for o in oids if (data := store.get(o)) is None
                    or blob_id(data, len(o)) != o}
            if oids and (shadow := self._shadow_in(store)) is not None:
                oids -= shadow.sizes(oids).keys()
        return oids

    # -- plan --

    def plan(self, n: int = 1, *, skip: bool = False, force: bool = False) -> Plan:
        """Undo rows 1 to `n`. Changes nothing of the user's. If an earlier
        undo or redo was cut short, this is the plan that finishes THAT one
        (`resuming`)."""
        h = self._history()
        if h.unfinished is not None:
            return self._resume(h, skip, force)
        rows = self._rows(h)
        plan = Plan("undo", n=n, skip=skip, force=force, rows=rows[:n])
        self._history_notes(plan, h)
        if not 1 <= n <= len(rows):
            plan.refusal = ("there is nothing to undo" if not rows
                            else f"there are only {len(rows)} turns to undo")
            live = [s for s in h.steps if s["id"] not in h.undone]
            plan.uncovered = [u for s in live for u in _step_uncovered(s)]
            return plan
        runs = {r.run_id for r in plan.rows}
        first = next(i for i, s in enumerate(h.steps)
                     if s["run"] in runs and s["id"] not in h.undone)
        steps = [s for s in h.steps[first:] if s["id"] not in h.undone]
        plan.steps = [s["id"] for s in steps]
        plan.uncovered = [u for s in steps for u in _step_uncovered(s)]
        plan.bash_runs = sum(s["tool"] not in WRITE_TOOLS for s in steps)
        plan._dirs = sorted({d for s in steps for d in s.get("dirs", [])})
        self._git_notes(plan, steps)

        items: dict[str, dict] = {}
        for step in steps:
            reason = "changed by someone else between the agent's edits"
            changes = _close_changes(step)
            if step.get("close") is None:
                reason = f"a {step['tool']} call has no recorded end"
                changes = self._unclosed(step, plan)
            for c in changes:
                item = items.setdefault(c["path"], {"path": c["path"], "target": c["pre"],
                                                    "expect": c["pre"], "why": None})
                if step.get("close") is None or not _same(item["expect"], c["pre"]):
                    item["why"] = reason
                item["expect"] = c["post"]
        self._preflight(plan, list(items.values()))
        return plan

    def plan_redo(self, *, skip: bool = False, force: bool = False) -> Plan:
        """Put back what the last undo took. Gone once a later step has
        changed files."""
        h = self._history()
        if h.unfinished is not None:
            return self._resume(h, skip, force)
        plan = Plan("redo", skip=skip, force=force)
        self._history_notes(plan, h)
        if not h.redoable:
            plan.refusal = ("there is nothing to redo: files have changed since the last undo"
                            if h.undone else "there is nothing to redo")
            return plan
        last = h.redoable[-1]
        plan.steps = last["steps"]
        plan._dirs = last.get("dirs", [])
        done = set(last["done"])
        self._preflight(plan, [{"path": i["path"], "target": i["expect"],
                                "expect": i["target"], "why": None}
                               for i in last["items"] if i["path"] in done])
        plan._of = last["id"]
        return plan

    def _resume(self, h: _History, skip: bool, force: bool) -> Plan:
        begin = h.unfinished
        assert begin is not None
        plan = Plan(begin["op"], skip=skip, force=force, steps=begin["steps"], resuming=True,
                    _undo_id=begin["id"], _dirs=begin.get("dirs", []))
        plan._of = begin.get("of")
        plan.notes.append(f"the last {begin['op']} was cut short; this finishes it")
        self._history_notes(plan, h)
        self._preflight(plan, [{**i, "why": None} for i in begin["items"]])
        return plan

    def _history_notes(self, plan: Plan, h: _History) -> None:
        if h.damaged:
            plan.notes.append(f"{h.damaged} unreadable line(s) in the undo journal were skipped")
        plan.notes.extend(self._lost)

    def _git_notes(self, plan: Plan, steps: list[dict]) -> None:
        for step in steps:
            after = (step.get("close") or {}).get("after")
            if after is None or "tree" not in step:
                continue
            if step["branch"] != after["branch"]:
                plan.switched_from = plan.switched_from or step["branch"] or step["head"]
            elif step["head"] != after["head"]:
                plan.committed_from = plan.committed_from or step["head"]
            plan.index_changed |= step["index"] != after["index"]
        if plan.switched_from and not plan.force:
            ref = _user_git(self.root, "symbolic-ref", "-q", "--short", "HEAD", timeout=10)
            if os.fsdecode(ref.stdout).strip() != plan.switched_from:
                plan.refusal = f"the agent switched branch; it was {plan.switched_from}"

    def _unclosed(self, step: dict, plan: Plan) -> list[dict]:
        """What a call with no recorded end may have changed: everything that
        differs now. All of it is a conflict."""
        width = self._id_width()
        if "path" in step and step.get("pre"):
            try:
                now = _Disk(self.root).state(step["path"], width)
            except (UndoError, OSError):
                now = dict(ABSENT)
            return [{"path": step["path"], "pre": step["pre"], "post": now}]
        why = f"a {step['tool']} call has no recorded end"
        if "tree" not in step or self._shadow is None:
            plan.uncovered.append(Uncovered(None, f"{why}; {step.get('problem', 'not covered')}"))
            return []
        now = self._shadow.scan()
        try:
            if now.error is not None:
                raise UndoError(now.error)
            prefix = now.repo.prefix if now.repo else ""
            return self._shadow.changes(step["tree"], now.tree, prefix, ({}, now.perms))
        except (UndoError, OSError) as e:
            plan.refusal = f"{why}, and what it changed cannot be read: {e}"
            return []

    def _preflight(self, plan: Plan, items: list[dict]) -> None:
        """Sort `items` into to-do, already done and conflict. Reads only."""
        gone = self._missing({i["target"]["oid"] for i in items if "oid" in i["target"]})
        disk = _Disk(self.root)
        todo: dict[str, dict] = {}
        for item in items:
            rel, target, expect = item["path"], item["target"], item["expect"]
            problem: Conflict | None = None
            oid = target.get("oid") or expect.get("oid") or ""
            try:
                if bad := _bad_path(rel):
                    raise UndoError(bad)
                now = disk.state(rel, len(oid) or 40)
            except (UndoError, OSError) as e:
                plan.conflicts.append(
                    Conflict(rel, getattr(e, "strerror", None) or str(e), False))
                continue
            if _same(now, target):
                plan.already.append(rel)
                continue
            if target.get("oid") in gone:
                problem = Conflict(rel, f"its saved content is gone ({target['oid'][:12]})", False)
            elif item["why"]:
                problem = Conflict(rel, item["why"])
            elif not _same(now, expect):
                problem = Conflict(rel, "deleted since the agent's edit" if now["kind"] == "absent"
                                   else "changed since the agent's edit")
            if problem is not None and problem.forceable and plan.force:
                item, problem = {**item, "expect": now}, None
            if problem is not None:
                plan.conflicts.append(problem)
            else:
                todo[rel] = {k: v for k, v in item.items() if k != "why"}
        # What is in the way must go in the same plan. Leaving one file can
        # block another, so repeat until nothing moves.
        moved = True
        while moved:
            moved = False
            for rel, item in list(todo.items()):
                if item["target"]["kind"] != "absent" and (why := self._blocked(disk, rel, todo)):
                    plan.conflicts.append(Conflict(rel, why, False))
                    del todo[rel]
                    moved = True
        if plan.conflicts and plan.skip:
            plan.skipped = [c.path for c in plan.conflicts]
        elif plan.conflicts and plan.refusal is None:
            plan.refusal = f"{len(plan.conflicts)} file(s) are not as the agent left them"
        plan._items = list(todo.values())
        plan.restore = [r for r, i in todo.items() if i["target"]["kind"] != "absent"]
        plan.delete = [r for r, i in todo.items() if i["target"]["kind"] == "absent"]

    def _blocked(self, disk: _Disk, rel: str, todo: dict[str, dict]) -> str | None:
        """Why `rel` cannot be written, unless the plan clears the way."""
        st, blocker, why = disk.look(rel)
        if st is not None and stat.S_ISDIR(st.st_mode):
            blocker, why = rel, "a folder is there"
        if blocker is None:
            return None
        st = os.lstat(self.root / blocker)
        if stat.S_ISDIR(st.st_mode):
            inside = [os.path.relpath(os.path.join(base, n), self.root)
                      for base, dirs, files in os.walk(self.root / blocker)
                      for n in files + [d for d in dirs if os.path.islink(os.path.join(base, d))]]
        else:
            inside = [blocker]
        kept = [p for p in inside if p not in todo or todo[p]["target"]["kind"] != "absent"]
        return f"{why}: {kept[0]}" if kept else None

    # -- apply --

    def apply(self, plan: Plan) -> Result:
        """Carry out `plan`, looked at afresh first. Safe to run again after
        any failure: a file is replaced whole or not at all."""
        fresh = (self.plan(plan.n, skip=plan.skip, force=plan.force) if plan.op == "undo"
                 else self.plan_redo(skip=plan.skip, force=plan.force))
        if (fresh.op, fresh.steps, fresh._undo_id) != (plan.op, plan.steps, plan._undo_id):
            return Result(plan.op, False, f"the history has changed; run /{plan.op} again",
                          plan=fresh)
        plan = fresh
        if plan.refusal is not None:
            return Result(plan.op, False, plan.refusal, resumed=plan.resuming, plan=plan)
        result = Result(plan.op, False, "", resumed=plan.resuming, already=list(plan.already),
                        skipped=list(plan.skipped), plan=plan)
        try:
            if plan.force:
                for item in plan._items:
                    if "oid" in item["expect"]:
                        self._save_current(item)
                        self.after_step("save", item["path"])
            undo_id = plan._undo_id or uuid.uuid4().hex
            # Resuming: files done before the crash belong to this undo too.
            begun = self._begun(undo_id)
            before = plan._items + [i for i in begun if i["path"] in plan.already]
            self._storage.append({
                "kind": "undo_begin", "id": undo_id, "root": str(self.root), "op": plan.op,
                "steps": plan.steps, "items": before, "dirs": plan._dirs,
                "of": plan._of, "time": time.time()})
        except (OSError, UndoError) as e:
            result.message = f"nothing was changed: {e}"
            return result
        self.after_step("begin", "")

        first, last = self._order(plan._items)
        writes = [i for i in plan._items if i["target"]["kind"] != "absent"]
        for act, items in ((self._delete, first), (self._put, writes),
                           (self._delete, last)):
            for item in items:
                rel = item["path"]
                try:
                    act(item, undo_id)
                except (OSError, UndoError) as e:
                    result.failed.append((rel, getattr(e, "strerror", None) or str(e)))
        self._prune(plan._dirs)
        for item in begun:
            try:
                self._temp(item["path"], undo_id).unlink()
            except OSError:
                pass

        # Trust the disk, not the loop above.
        bad = dict(result.failed)
        disk = _Disk(self.root)
        for item in plan._items:
            rel, target = item["path"], item["target"]
            if rel not in bad:
                try:
                    if not _same(disk.state(rel, len(target.get("oid", "")) or 40), target):
                        bad[rel] = "not as expected after the restore"
                except (OSError, UndoError) as e:
                    bad[rel] = str(e)
            if rel not in bad:
                (result.deleted if target["kind"] == "absent" else result.restored).append(rel)
        result.failed = sorted(bad.items())
        self.after_step("verify", "")

        count = len(result.restored) + len(result.deleted)
        if bad and not (plan.skip and plan.resuming):
            names = "; ".join(f"{p}: {why}" for p, why in result.failed)
            result.message = (f"restored {count} of {len(plan._items)}; these {len(bad)} failed: "
                              f"{names}; run /{plan.op} again")
            return result
        done = [i["path"] for i in before if i["path"] not in bad]
        try:
            self._storage.append({"kind": "undo_end", "id": undo_id, "done": done,
                                  "skipped": result.skipped + sorted(bad), "time": time.time()})
        except OSError as e:
            result.message = f"the files are restored, but the journal is not: {e}"
            return result
        self.after_step("end", "")
        result.ok = True
        result.message = (f"finished the {plan.op} that was cut short: " if plan.resuming else "") \
            + f"{len(result.restored)} restored, {len(result.deleted)} deleted"
        return result

    def _begun(self, undo_id: str) -> list[dict]:
        begin = self._history().unfinished
        return begin["items"] if begin and begin["id"] == undo_id else []

    def _save_current(self, item: dict) -> None:
        got = _Disk(self.root).read(item["path"])
        oid = item["expect"]["oid"]
        if got is None or blob_id(got[1], len(oid)) != oid:
            raise UndoError(f"{item['path']} is changing right now")
        self._storage.put(oid, got[1])

    @staticmethod
    def _order(items: list[dict]) -> tuple[list[dict], list[dict]]:
        """Deletions split into those that must come before the restores (a
        file/folder swap, or names that differ only in case) and the rest."""
        spelled: dict[str, set[str]] = {}       # folded prefix -> exact ones
        whole = set()
        for item in items:
            if item["target"]["kind"] != "absent":
                whole.add(item["path"])
                for p in _prefixes(item["path"]):
                    spelled.setdefault(_fold(p), set()).add(p)
        first, last = [], []
        for item in items:
            if item["target"]["kind"] != "absent":
                continue
            rel = item["path"]
            early = any(p in whole or spelled.get(_fold(p), set()) - {p} for p in _prefixes(rel)) \
                or rel in spelled.get(_fold(rel), ())
            (first if early else last).append(item)
        return first, last

    def _check(self, item: dict) -> bool:
        """Right before touching it: False if already done, raises if it is
        neither as expected nor done."""
        oid = item["target"].get("oid") or item["expect"].get("oid") or ""
        now = _Disk(self.root).state(item["path"], len(oid) or 40)
        if _same(now, item["target"]):
            return False
        if not _same(now, item["expect"]):
            raise UndoError("changed while restoring")
        return True

    def _delete(self, item: dict, undo_id: str) -> None:
        rel = item["path"]
        if self._check(item):
            os.unlink(self.root / rel)
            _fsync_dir((self.root / rel).parent)
            self.after_step("delete", rel)

    def _rmdir(self, rel: str) -> None:
        st, _, _ = _Disk(self.root).look(rel)
        if st is None or not stat.S_ISDIR(st.st_mode):
            return
        try:
            os.rmdir(self.root / rel)
        except OSError:
            return              # not empty: the write that needs it will say so
        self.after_step("rmdir", rel)

    def _prune(self, dirs: list[str]) -> None:
        """Folders a write tool made, if nothing is left in them."""
        for rel in sorted(dirs, key=lambda d: -d.count("/")):
            self._rmdir(rel)

    def _temp(self, rel: str, undo_id: str) -> Path:
        """The same name on a re-run, so one a crash left is found again."""
        tag = hashlib.sha256(os.fsencode(rel)).hexdigest()[:12]
        return (self.root / rel).parent / f"{TEMP_PREFIX}{undo_id[:12]}-{tag}"

    def _put(self, item: dict, undo_id: str) -> None:
        rel, target = item["path"], item["target"]
        full = self.root / rel
        tmp = self._temp(rel, undo_id)
        st, blocker, why = _Disk(self.root).look(rel)
        if st is not None and stat.S_ISDIR(st.st_mode):
            blocker, why = rel, "a folder is there"
        if blocker is not None:
            # A folder the deletions emptied, now or in a run cut short.
            if not stat.S_ISDIR(os.lstat(self.root / blocker).st_mode):
                raise UndoError(f"{why}: {blocker}")
            for base, _, _ in os.walk(self.root / blocker, topdown=False):
                os.rmdir(base)
                self.after_step("rmdir", base)
        if not self._check(item):
            return
        data = self._object(target["oid"])
        if data is None:
            raise UndoError("its saved content is gone")
        full.parent.mkdir(parents=True, exist_ok=True)
        # No symlink may lead out, also not one that appeared since.
        if full.parent.resolve() != full.parent:
            raise UndoError("a symlink is in the path")
        tmp.unlink(missing_ok=True)
        try:
            if target["kind"] == "link":
                os.symlink(os.fsdecode(data), tmp)
            else:
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    _write_all(fd, data)
                    os.fsync(fd)
                    os.fchmod(fd, target["perm"])
                finally:
                    os.close(fd)
            self.after_step("temp", rel)
            os.replace(tmp, full)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise
        _fsync_dir(full.parent)
        self.after_step("replace", rel)


class MemoryUndoStore(UndoStore):
    """Undo for an ephemeral session: the write tools only, and nothing on
    disk. Gone with the process."""

    def __init__(self, root: str | Path, kind: str = GIT):
        self._setup(_MemoryStorage(), root, kind)
        self._no_bash = "bash is not covered in an ephemeral session"


def _scan_record(scan: _Scan) -> dict:
    return {"tree": scan.tree, "head": scan.head, "branch": scan.branch,
            "index": scan.index_print}
