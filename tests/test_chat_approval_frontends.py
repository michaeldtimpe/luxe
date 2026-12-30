"""The approval prompt through the real front-ends (run_single is stubbed with
one that calls the bash tool the way the agent loop does)."""

from __future__ import annotations

import asyncio
import os
import pty
import select
import subprocess
import sys
import textwrap
import time

import pytest

pytest.importorskip("textual")

from textual.widgets import Input  # noqa: E402

from luxe.chat import turn as turn_mod  # noqa: E402
from luxe.chat.tui import ApprovalScreen  # noqa: E402
from luxe.tools.fs import set_repo_root  # noqa: E402
from tests.test_chat_tui import _env, _FakeResult, _make_app  # noqa: E402,F401

CMD = "echo [red]ran[/red] > ran.txt"


def _tui_answer(tmp_path, monkeypatch, *keys):
    """Run one turn whose model calls bash; press `keys` at the prompt."""
    seen = {}

    def fake_run_single(backend, role_cfg, *, extra_tool_fns, **kw):
        seen["result"] = extra_tool_fns["bash"]({"command": CMD})
        return _FakeResult()

    monkeypatch.setattr(turn_mod, "run_single", fake_run_single)

    async def scenario():
        app = _make_app(tmp_path)
        set_repo_root(str(tmp_path / "repo"))
        app.session.write_enabled = app.session.unrestricted_bash = True
        async with app.run_test() as pilot:
            app.query_one("#prompt", Input).value = "go"
            await pilot.press("enter")
            for _ in range(100):
                await pilot.pause(0.02)
                if isinstance(app.screen, ApprovalScreen):
                    break
            assert isinstance(app.screen, ApprovalScreen)
            assert "result" not in seen          # blocked until answered
            assert app.screen._request.body == CMD
            # Nothing behind the box may show through it.
            box = app.screen.query_one("#approval_box")
            assert box.styles.background.a == 1
            assert app.screen.query_one("#approval_body").region in box.region
            await pilot.press(*keys)
            for _ in range(100):
                await pilot.pause(0.02)
                if not app._busy:
                    break
            assert not app._busy
    asyncio.run(scenario())
    return seen["result"]


def test_tui_yes_runs(tmp_path, monkeypatch):
    out, err = _tui_answer(tmp_path, monkeypatch, "y", "enter")
    assert err is None and (tmp_path / "repo" / "ran.txt").exists()


@pytest.mark.parametrize("keys", [("enter",), ("escape",), ("ctrl+c",),
                                  ("n", "enter"), ("y", "o", "enter")])
def test_tui_anything_else_does_not_run(tmp_path, monkeypatch, keys):
    out, err = _tui_answer(tmp_path, monkeypatch, *keys)
    assert "NOT run" in err and not (tmp_path / "repo" / "ran.txt").exists()


TOOL = "mcp__ops__restart_thing"


def _ops_surface(ran):
    from luxe.chat import mcptools
    from luxe.tools.base import ToolDef
    return mcptools.MCPSurface(
        gated_defs=[ToolDef(TOOL, "restart", {"type": "object"})],
        fns={TOOL: lambda args: (ran.append(args), ("ok", None))[1]})


@pytest.mark.parametrize("keys,runs", [(("s", "enter"), 2), (("escape",), 0),
                                       (("ctrl+c",), 0), (("x", "enter"), 0)])
def test_tui_session_allow(tmp_path, monkeypatch, keys, runs):
    """Two calls to one gated MCP tool, write mode off; the second only when
    the first ran."""
    from luxe.chat import mcptools
    ran, shown = [], []

    def fake_run_single(backend, role_cfg, *, extra_tool_fns, **kw):
        if extra_tool_fns[TOOL]({"name": "a"})[1] is None:
            extra_tool_fns[TOOL]({"name": "b"})
        return _FakeResult()

    monkeypatch.setattr(turn_mod, "run_single", fake_run_single)
    monkeypatch.setattr(mcptools, "_active", _ops_surface(ran))

    async def scenario():
        app = _make_app(tmp_path)
        app.session.mcp_mode = "ask"
        write = app.write
        monkeypatch.setattr(app, "write", lambda r: (shown.append(str(r)), write(r)))
        async with app.run_test(size=(60, 24)) as pilot:
            app.query_one("#prompt", Input).value = "go"
            await pilot.press("enter")
            for _ in range(100):
                await pilot.pause(0.02)
                if isinstance(app.screen, ApprovalScreen):
                    break
            assert isinstance(app.screen, ApprovalScreen) and ran == []
            assert f"s = allow {TOOL}" in app.screen._request.choices
            # The longer choices line leaves the answer field on screen.
            box = app.screen.query_one("#approval_box")
            assert app.screen.query_one("#prompt_input").region in box.region
            await pilot.press(*keys)
            for _ in range(100):
                await pilot.pause(0.02)
                if not app._busy:
                    break
            assert not app._busy
        assert app.session.mcp_allowed == ({TOOL} if runs else set())
    asyncio.run(scenario())
    assert len(ran) == runs
    assert sum("without asking" in s and TOOL in s for s in shown) == bool(runs)


_REPL = textwrap.dedent("""
    import sys, pathlib
    from rich.console import Console
    from luxe.chat import repl, slots, turn
    from luxe.chat.controller import StartupFlags
    from luxe.config import PipelineConfig, RoleConfig
    from tests.test_chat_tui import _FakeBackend, _FakeResult
    from luxe.tools.fs import set_repo_root
    slots.Backend = _FakeBackend
    repo = sys.argv[1]
    set_repo_root(repo)
    def fake(backend, role, *, extra_tool_fns, **kw):
        print("RESULT", extra_tool_fns["bash"]({"command": "touch ran.txt"}))
        return _FakeResult()
    turn.run_single = fake
    lines = iter(["go", "/quit"])
    cfg = PipelineConfig(models={"monolith": "C"}, notes=False,
                         roles={"monolith": RoleConfig(model_key="monolith")})
    repl.run_chat_repl(cfg, repo, frozenset(), console=Console(),
                       flags=StartupFlags(keep_loaded=True, dev_mode=True),
                       reader=lambda *a: next(lines))
""")


# The same REPL with write mode off, `/mcp ask`, and two calls to one gated tool.
_REPL_MCP = (_REPL
             .replace('''    print("RESULT", extra_tool_fns["bash"]({"command": "touch ran.txt"}))
''', '''    for n in "12":
        print("RESULT", extra_tool_fns[TOOL]({"n": n}))
''')
             .replace("dev_mode=True", 'mcp_approve="ask"')
             .replace("slots.Backend =", '''from luxe.chat import mcptools
from tests.test_chat_approval_frontends import TOOL, _ops_surface
mcptools.set_surface(_ops_surface([]))
slots.Backend ='''))


def _repl_env(tmp_path):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    # src first: in a worktree, the installed luxe is another checkout.
    src = os.path.dirname(os.path.dirname(turn_mod.__file__))
    return {**os.environ, "HOME": str(tmp_path),
            "PYTHONPATH": os.pathsep.join((os.path.dirname(src), root)),
            "TERM": "xterm-256color"}


@pytest.mark.parametrize("keys,runs,says", [
    (b"y\n", True, ""), (b"\n", False, "the user said no"),
    (b"n\n", False, "the user said no"), (b"\x04", False, "the user said no"),
    (b"\x03", False, "the turn was cancelled")])
def test_line_repl_asks_on_a_terminal(tmp_path, keys, runs, says):
    out, _ = _on_a_terminal(_REPL, tmp_path, keys)
    assert (tmp_path / "ran.txt").exists() is runs, out
    assert says in out and "nobody could be asked" not in out


@pytest.mark.parametrize("keys,prompts,runs", [
    (b"s\n", 1, 2), (b"y\n", 2, 2), (b"n\n", 2, 0), (b"\x04", 2, 0)])
def test_line_repl_session_allow(tmp_path, keys, prompts, runs):
    out, asked = _on_a_terminal(_REPL_MCP, tmp_path, keys)
    assert (asked, out.count("('ok', None)")) == (prompts, runs), out
    assert f"s = allow {TOOL} for this session" in out
    assert ("without asking" in out) is (keys == b"s\n")


def _on_a_terminal(script, tmp_path, keys):
    """(output, prompts answered) with `keys` typed at every approval prompt."""
    master, slave = pty.openpty()
    proc = subprocess.Popen([sys.executable, "-c", script, str(tmp_path)],
                            stdin=slave, stdout=slave, stderr=slave,
                            env=_repl_env(tmp_path), start_new_session=True,
                            preexec_fn=_take_tty)
    os.close(slave)
    out, sent, deadline = b"", 0, time.time() + 40
    while time.time() < deadline:
        if select.select([master], [], [], 0.1)[0]:
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
        if out.count(b"anything else = no") > sent:
            time.sleep(0.2)
            assert out.count(b"RESULT") == sent
            os.write(master, keys)
            sent += 1
        if proc.poll() is not None and not select.select([master], [], [], 0.1)[0]:
            break
    proc.kill()
    proc.wait()
    os.close(master)
    assert sent, out.decode(errors="replace")
    assert b"RESULT" in out
    return out.decode(errors="replace"), sent


def _take_tty():
    import fcntl
    import termios
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def test_line_repl_refuses_when_piped_and_leaves_stdin_alone(tmp_path):
    proc = subprocess.run([sys.executable, "-c", _REPL, str(tmp_path)],
                          input="y\ny\n", capture_output=True, text=True,
                          env=_repl_env(tmp_path), timeout=60)
    assert "no terminal to ask" in proc.stdout, proc.stdout + proc.stderr
    assert "NOT run" in proc.stdout and not (tmp_path / "ran.txt").exists()
    assert "nobody could be asked (no terminal)" in proc.stdout, proc.stdout
    assert "said no" not in proc.stdout


def test_piped_stdin_is_never_a_session_allow(tmp_path):
    proc = subprocess.run([sys.executable, "-c", _REPL_MCP, str(tmp_path)],
                          input="s\ns\n", capture_output=True, text=True,
                          env=_repl_env(tmp_path), timeout=60)
    assert proc.stdout.count("no terminal to ask") == 2, proc.stdout + proc.stderr
    assert "('ok', None)" not in proc.stdout and "without asking for" not in proc.stdout
