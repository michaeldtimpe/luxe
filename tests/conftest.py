"""Shared test fixtures."""

from __future__ import annotations

import ipaddress
import os
import socket
import sys
import threading
from pathlib import Path

import pytest

# Tests of closed-cycle scripts moved to scripts/_archive/ live beside them in
# tests/_archive/ — kept runnable by hand, never part of the suite.
collect_ignore = ["_archive"]


# --- Hermetic HOME + network guard -------------------------------------------
#
# The suite used to write into the developer's REAL ~/.luxe: `/theme` tests
# left ~/.luxe/theme set to whatever palette they tried last, a modelcaps test
# minted a real session dir every run (half of ~/.luxe/sessions was pytest's),
# and a loop test appended to ~/.luxe/runs/test-escalation/events.jsonl
# forever. Every test now runs with $HOME at its own tmp dir, and one audit
# hook refuses — and fails the test for — any write under the real home,
# any network egress (DNS lookup / connect to a non-loopback host), or any
# spawn of a host-probe program (see `_HOST_PROBE_PROGRAMS`).
#
# The hook is installed once (audit hooks cannot be removed) and is inert
# outside a test body: `_Guard.active` is set only by the autouse fixture.

_REAL_HOME = os.path.expanduser("~")
_REAL_HOME_PREFIXES = tuple(
    {os.path.join(p, "") for p in (_REAL_HOME, os.path.realpath(_REAL_HOME))})
# The checkout itself (and its .venv) may live under $HOME; writing there is
# the normal business of pytest and of the interpreter's bytecode cache.
_REPO_ROOT = os.path.join(os.path.realpath(Path(__file__).resolve().parents[1]), "")
# The interpreter's own install. On CI, uv puts it under the runner's home
# (/home/runner/work/_temp/uv-python-dir/…), and the FIRST import of a stdlib
# module there writes its bytecode cache — the import system, not the test.
# Only `__pycache__` writes are exempt; anything else there is still refused.
_INTERPRETER_PREFIXES = tuple(
    {os.path.join(os.path.realpath(p), "")
     for p in (sys.base_prefix, sys.prefix, sys.exec_prefix)})


def _is_interpreter_bytecode(p: str) -> bool:
    return (p.startswith(_INTERPRETER_PREFIXES)
            and f"{os.sep}__pycache__{os.sep}" in p)

_REAL_BFCL_DATA = os.path.join(_REAL_HOME, ".luxe", "bfcl-data")

# Modules that bind a ~-derived path at IMPORT time. A module first imported
# inside a test binds the (already redirected) tmp HOME; one imported earlier
# — at collection — still holds the real path, so the fixture repoints it.
# Anything missed here is caught by the write guard below, not silently leaked.
_IMPORT_TIME_HOME_PATHS = (
    ("luxe.chat.theme", "_PREF_PATH", (".luxe", "theme")),
    ("luxe.secrets", "SECRETS_PATH", (".luxe", "secrets.env")),
    ("luxe.modelstore", "DEFAULT_MODELS_DIR", (".omlx", "models")),
)


class _Guard:
    active = False
    allow_network = False
    allow_host_probes = False
    violations: list[str] = []
    # Per-thread reentrancy latch: the hook's own work must not re-enter it,
    # but one thread inside the hook must not blind it for the others.
    _local = threading.local()


def _under_real_home(path) -> bool:
    if isinstance(path, int):
        return False
    try:
        p = os.path.abspath(os.fsdecode(path))
    except (TypeError, ValueError):
        return False
    p = os.path.join(p, "")
    return (p.startswith(_REAL_HOME_PREFIXES) and not p.startswith(_REPO_ROOT)
            and not _is_interpreter_bytecode(p))


def _is_local_host(host) -> bool:
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    if not isinstance(host, str):
        return True
    if host == "" or host.lower() == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False  # a name that would need DNS
    return ip.is_loopback or ip.is_unspecified


_FS_EVENTS = {
    "os.mkdir": (0,), "os.remove": (0,), "os.rmdir": (0,),
    "shutil.rmtree": (0,), "os.rename": (0, 1), "os.replace": (0, 1),
    "os.symlink": (1,), "os.link": (1,), "os.truncate": (0,),
}


# Programs that read the live host's process table, keychain or service
# manager. A test that spawns one asserts whatever this box happens to be
# doing — the 64 GB host's stale oMLX failed a smoke test on 2026-10-21 — so outside a
# `host_probes`-marked test the spawn is refused (see `_stub_host_probes`).
_HOST_PROBE_PROGRAMS = frozenset({"pgrep", "lsof", "security", "brew", "launchctl"})
_SHELLS = frozenset({"sh", "bash", "zsh", "dash"})
_SPAWN_EVENTS = frozenset({"subprocess.Popen", "os.posix_spawn", "os.system"})


def _spawned_program(event: str, args: tuple) -> str:
    """Basename of the program a spawn event runs ("" if unreadable). A
    `shell=True` spawn is `/bin/sh -c CMD` by audit time; report CMD's head."""
    try:
        if event == "os.system":
            argv = os.fsdecode(args[0]).split()
        else:
            # subprocess.Popen: (executable, args, cwd, env);
            # os.posix_spawn: (path, argv, env).
            raw = args[1]
            argv = ([os.fsdecode(raw)] if isinstance(raw, (str, bytes, os.PathLike))
                    else [os.fsdecode(a) for a in raw])
            if args[0] is not None:
                argv[:1] = [os.fsdecode(args[0])]
        prog = os.path.basename(argv[0]) if argv else ""
        if prog in _SHELLS and len(argv) >= 3 and argv[1] == "-c":
            head = argv[2].split()
            prog = os.path.basename(head[0]) if head else prog
        return prog
    except (TypeError, ValueError, IndexError):
        return ""


def _refuse(msg: str, exc: type[BaseException]) -> None:
    _Guard.violations.append(msg)
    raise exc(msg)


def _audit(event: str, args: tuple) -> None:
    if not _Guard.active or getattr(_Guard._local, "busy", False):
        return
    _Guard._local.busy = True
    try:
        if event == "open":
            path, mode, flags = args
            writes = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
                isinstance(flags, int)
                and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
            if writes and _under_real_home(path):
                _refuse(f"write under the real home: {path}", PermissionError)
        elif event in _FS_EVENTS:
            for i in _FS_EVENTS[event]:
                if _under_real_home(args[i]):
                    _refuse(f"{event} under the real home: {args[i]}", PermissionError)
        elif event in _SPAWN_EVENTS:
            prog = _spawned_program(event, args)
            if prog in _HOST_PROBE_PROGRAMS and not _Guard.allow_host_probes:
                _refuse(f"host probe spawned: {prog} (mark the test "
                        f"`host_probes` if it means to read this host)",
                        PermissionError)
        elif _Guard.allow_network:
            pass
        elif event == "socket.getaddrinfo":
            if not _is_local_host(args[0]):
                _refuse(f"DNS lookup of {args[0]!r}", ConnectionRefusedError)
        elif event == "socket.connect":
            sock, addr = args
            if (getattr(sock, "family", None) in (socket.AF_INET, socket.AF_INET6)
                    and not _is_local_host(addr[0])):
                _refuse(f"connect to {addr!r}", ConnectionRefusedError)
    finally:
        _Guard._local.busy = False


sys.addaudithook(_audit)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    if report.when == "call":
        item._luxe_call_failed = report.failed
    return report


@pytest.fixture
def sandbox_guard():
    """The guard state, for tests that pin the sandbox itself."""
    return _Guard


@pytest.fixture(autouse=True)
def _hermetic_home(request, tmp_path_factory, monkeypatch):
    """Point $HOME (and every import-time ~ path) at a per-test tmp dir, and
    refuse real-home writes and network egress for the test body."""
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    for var in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
                "XDG_STATE_HOME"):
        monkeypatch.delenv(var, raising=False)
    # A moved HOME hides the developer's ~/.gitconfig (identity, signing,
    # default branch). Give git a fixed, unsigned one so tests that commit
    # behave the same on every box; repo-local config still wins over it.
    (home / ".gitconfig").write_text(
        "[user]\n\tname = luxe-test\n\temail = luxe-test@example.invalid\n"
        "[init]\n\tdefaultBranch = main\n"
        "[commit]\n\tgpgsign = false\n[tag]\n\tgpgsign = false\n")
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    # Vendored benchmark DATA is the one thing under the real home tests may
    # READ (the BFCL loader defaults to ~/.luxe/bfcl-data); keep them on it.
    if "LUXE_BFCL_DATA_DIR" not in os.environ and os.path.isdir(_REAL_BFCL_DATA):
        monkeypatch.setenv("LUXE_BFCL_DATA_DIR", _REAL_BFCL_DATA)
    for mod_name, attr, parts in _IMPORT_TIME_HOME_PATHS:
        mod = sys.modules.get(mod_name)
        if mod is not None:
            monkeypatch.setattr(mod, attr, home.joinpath(*parts))

    _Guard.violations = []
    _Guard.allow_network = request.node.get_closest_marker("live_network") is not None
    _Guard.allow_host_probes = request.node.get_closest_marker("host_probes") is not None
    _Guard.active = True
    try:
        yield home
    finally:
        _Guard.active = False
    # A refusal raised inside the test body already failed it; only report
    # here when the test swallowed the refusal (e.g. `except OSError: pass`).
    if _Guard.violations and not getattr(request.node, "_luxe_call_failed", False):
        pytest.fail("test escaped its sandbox:\n  " + "\n  ".join(
            dict.fromkeys(_Guard.violations)), pytrace=False)


# --- Host probes off by default ----------------------------------------------
#
# Three luxe functions read the live host, and every test that reached one
# asserted this box's state rather than the code's: `staleproc.check_omlx`
# (pgrep + lsof — a stale oMLX on the 64 GB host added a real warning to a smoke report
# and failed a test that never mentioned staleness), `secrets._from_keychain`
# (`security`, answer cached in module state across tests — order-dependent),
# and `planeproxy._resolve_bin` (the real PATH — moves `planeproxy_present`).
# Each is pinned to the "nothing here" answer; a test that patches one again
# wins. A test that means to exercise the real function is marked
# `host_probes`, which also lifts the spawn guard in `_audit`.

def _inconclusive_omlx():
    from luxe.staleproc import StaleCheck
    return StaleCheck(formula="omlx",
                      reason="host probes are stubbed in tests (tests/conftest.py)")


@pytest.fixture(autouse=True)
def _stub_host_probes(request, monkeypatch, _hermetic_home):
    from luxe import secrets

    secrets._KEYCHAIN_CACHE.clear()
    # Secret-name/value state (2026-10-22): names luxe resolved and the
    # derived caches are process-global — reset so test order stays irrelevant.
    secrets._RESOLVED_NAMES.clear()
    secrets.clear_cache()
    if request.node.get_closest_marker("host_probes") is None:
        from luxe import planeproxy, repair, staleproc
        monkeypatch.setattr(staleproc, "check_omlx", _inconclusive_omlx)
        # repair binds check_omlx at import; the chat callers import it lazily.
        monkeypatch.setattr(repair, "check_omlx", _inconclusive_omlx)
        monkeypatch.setattr(secrets, "_from_keychain", lambda name: "")
        monkeypatch.setattr(planeproxy, "_resolve_bin", lambda: None)
    yield
    secrets._KEYCHAIN_CACHE.clear()


@pytest.fixture
def tmp_repo(tmp_path: Path) -> Path:
    """Create a minimal repo structure for testing."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text(
        'def greet(name: str) -> str:\n    return f"Hello, {name}!"\n\n'
        'def add(a: int, b: int) -> int:\n    return a + b\n'
    )
    (tmp_path / "src" / "utils.py").write_text(
        'import os\n\ndef get_env(key: str) -> str:\n    return os.environ.get(key, "")\n'
    )
    (tmp_path / "README.md").write_text("# Test Repo\n\nA test repository.\n")
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "test"\nversion = "0.1.0"\n')
    return tmp_path


@pytest.fixture(autouse=True)
def _reset_tool_sizing_globals():
    """`tools/fs.py`'s sizing toggles are PROCESS-GLOBAL, and since chat's read
    budget went default-ON (2026-08-24,
    `acceptance/chat_bigread_2026_08_24/REPORT.md`) every `prepare_turn` call in
    the suite leaves one set — which is how a chat-seam test silently moved
    `read_limit()` under a later `test_read_file_large.py` assertion about the
    fixed 256 KB cap. Reset after each test so module order stays irrelevant."""
    yield
    from luxe.tools import fs as _fs
    _fs.set_read_budget(None)
    _fs.set_large_file_notes(False)


@pytest.fixture
def config_path() -> Path:
    return Path(__file__).parent.parent / "configs" / "single_64gb.yaml"


@pytest.fixture
def stub_public_dns(monkeypatch):
    """Answer every hostname lookup with a public address, never real DNS.

    Works WITH the autouse network guard above: the stub never reaches the
    real resolver for a name, so no `socket.getaddrinfo` audit event fires
    and web tests need no `live_network` exemption.

    The web egress guard resolves names before it allows them; tests that
    only need "a public name" must not depend on the network or the host's
    resolver. IP literals still go to the real getaddrinfo (no lookup
    happens for those). A test that needs a specific answer patches
    `socket.getaddrinfo` again on top of this.
    """
    import ipaddress
    import socket

    real = socket.getaddrinfo

    def _stub(host, port, *a, **k):
        name = host.decode() if isinstance(host, bytes) else str(host)
        try:
            ipaddress.ip_address(name)
            return real(host, port, *a, **k)
        except ValueError:
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                     "", ("93.184.216.34", int(port or 80)))]

    monkeypatch.setattr(socket, "getaddrinfo", _stub)


@pytest.fixture
def serve_http():
    """Start socketserver-style servers on daemon threads; stop them at teardown.

    `serve_http(srv)` returns `srv`, already serving. `shutdown()` waits for
    `serve_forever` to notice, and at the default 0.5 s poll every test server
    cost half a second of teardown; 0.05 s makes that wait negligible.
    """
    started = []

    def _serve(srv):
        threading.Thread(target=srv.serve_forever,
                         kwargs={"poll_interval": 0.05}, daemon=True).start()
        started.append(srv)
        return srv

    yield _serve
    for srv in reversed(started):
        srv.shutdown()
        srv.server_close()


@pytest.fixture(autouse=True)
def _reset_web_key_cache():
    """`luxe.web.keys` caches provider-key lookups for the process; a value
    one test resolved must not leak into the next."""
    yield
    from luxe.web import keys as _keys
    _keys.clear()
