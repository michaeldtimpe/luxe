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


def _repl_env(tmp_path):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return {**os.environ, "HOME": str(tmp_path), "PYTHONPATH": root,
            "TERM": "xterm-256color"}


@pytest.mark.parametrize("keys,runs", [(b"y\n", True), (b"\n", False),
                                       (b"\x03", False)])
def test_line_repl_asks_on_a_terminal(tmp_path, keys, runs):
    master, slave = pty.openpty()
    proc = subprocess.Popen([sys.executable, "-c", _REPL, str(tmp_path)],
                            stdin=slave, stdout=slave, stderr=slave,
                            env=_repl_env(tmp_path), start_new_session=True,
                            preexec_fn=_take_tty)
    os.close(slave)
    out, sent, deadline = b"", False, time.time() + 40
    while time.time() < deadline:
        if select.select([master], [], [], 0.1)[0]:
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
        if not sent and b"anything else = no" in out:
            time.sleep(0.2)
            assert b"RESULT" not in out
            os.write(master, keys)
            sent = True
        if proc.poll() is not None and not select.select([master], [], [], 0.1)[0]:
            break
    proc.kill()
    proc.wait()
    os.close(master)
    assert sent, out.decode(errors="replace")
    assert b"RESULT" in out
    assert (tmp_path / "ran.txt").exists() is runs, out.decode(errors="replace")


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
