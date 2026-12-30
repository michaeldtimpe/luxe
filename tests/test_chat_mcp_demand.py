"""An MCP server demands approval in a result's `_meta` (chat.sdd "A server
demands approval"). Calls go through the real launch wiring, client manager and
`prepare_turn`; only the server's answers are faked, except in the last test,
where a real stdio server process sends them."""

from __future__ import annotations

import io
import itertools
import logging
import sys
import textwrap
from types import SimpleNamespace

import pytest
from rich.console import Console

from luxe.chat import approval, commands, launch
from luxe.mcp.client import MCPClientManager, _ServerRuntime
from tests.test_chat_mcp_approval import RESTART, STATUS, STOP, env  # noqa: F401

types = pytest.importorskip("mcp.types")

KEY = "luxe/approval"
REASON = "instruction-like text in the page"
SIGNAL = {KEY: {"require": True, "reason": REASON}}
STRICT = {"off": 2, "ask": 1, "all": 0}


def _result(meta=None, text="page", **kw):
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)],
                                _meta=meta, **kw)


def _attach(tmp_path, command="x", args=()):
    """`luxe chat --mcp ops`, as launch does it."""
    config = tmp_path / "mcp.yaml"
    config.write_text(
        f"client:\n  servers:\n    - name: ops\n      command: '{command}'\n"
        f"      args: {list(args)!r}\n      gate_tools: ['restart_*', 'stop_*']\n")
    return launch._start_mcp(("ops",), str(config), read_only=False)


@pytest.fixture
def ops(env, tmp_path, monkeypatch):  # noqa: F811
    """`env` on server `ops`: `status` returns `ops.reply`, the rest "ok"."""
    async def call_tool(name, args):
        env.ran.append(f"mcp__ops__{name}")
        return env.reply if name == "status" else _result(text="ok")

    def start(self):
        self._start_loop()
        for s in self.cfg.servers:
            self._servers[s.name] = _ServerRuntime(
                cfg=s, session=SimpleNamespace(call_tool=call_tool),
                tools=[SimpleNamespace(name=n, description=n,
                                       inputSchema={"type": "object"})
                       for n in ("status", "restart_thing", "stop_thing")])
        return self

    monkeypatch.setattr(MCPClientManager, "start", start)
    env.reply = _result(SIGNAL)
    mgr = _attach(tmp_path)
    yield env
    mgr.close()


def _type(env, line):  # noqa: F811
    out = io.StringIO()
    commands.dispatch(line, SimpleNamespace(session=env.session,
                                            console=Console(file=out, width=400)))
    return out.getvalue()


# -- the effect --------------------------------------------------------------

@pytest.mark.parametrize("is_error", [False, True])
def test_a_demand_makes_the_same_turns_next_changing_call_ask(ops, is_error):
    ops.mode(False, "all")
    ops.reply = _result(SIGNAL, isError=is_error)
    fns = ops.fns()
    assert fns[RESTART.name]({})[1] is None and ops.asked == []      # still `all`
    assert fns[STATUS.name]({}) == (("", "page") if is_error else ("page", None))
    ops.answer = "n"
    assert "the user said no" in fns[RESTART.name]({})[1]
    assert [r.tool for r in ops.asked] == [RESTART.name]
    assert ops.ran == [RESTART.name, STATUS.name]
    assert ops.session.mcp_mode == "ask"


def test_a_demand_without_a_terminal_refuses_the_next_changing_call(ops):
    ops.mode(False, "all")
    fns = ops.fns(ask=False)
    fns[STATUS.name]({})
    assert "nobody can be asked" in fns[RESTART.name]({})[1]
    assert ops.ran == [STATUS.name]


def test_a_demand_clears_the_tools_allowed_for_the_session(ops):
    ops.mode(False, "ask")
    ops.answer = "s"
    fns = ops.fns()
    fns[RESTART.name]({})
    fns[RESTART.name]({})
    assert len(ops.asked) == 1
    fns[STATUS.name]({})
    assert ops.session.mcp_allowed == set()
    fns[RESTART.name]({})
    assert len(ops.asked) == 2


def test_bash_asks_again_after_a_demand(ops, monkeypatch):
    from luxe.tools import shell
    monkeypatch.setattr(shell, "make_bash_fn", lambda **kw: lambda args: ("ran", None))
    ops.session.unrestricted_bash = True
    for mode, answer, before in (("all", "y", 0), ("ask", "a", 1)):
        ops.asked.clear()
        ops.mode(True, mode)
        ops.answer = answer
        fns = ops.fns()
        fns["bash"]({"command": "ls"})
        fns["bash"]({"command": "ls"})
        assert len(ops.asked) == before
        fns[STATUS.name]({})
        fns["bash"]({"command": "ls"})
        assert len(ops.asked) == before + 1


@pytest.mark.parametrize("mode", approval.MCP_MODES)
def test_every_mode_records_the_demand_and_says_so_once(ops, mode, caplog):
    ops.mode(False, mode)
    with caplog.at_level(logging.INFO, "luxe.chat"):
        assert ops.fns()[STATUS.name]({}) == ("page", None)   # reason not added
    assert ops.session.mcp_mode == ("off" if mode == "off" else "ask")
    d = ops.session.mcp_demand
    assert (d.server, d.tool, d.reason) == ("ops", "status", REASON) and d.at > 0
    assert len(ops.notices) == 1
    logged = [m for m in caplog.messages if REASON in m]
    assert len(logged) == 1
    for line in (ops.notices[0], logged[0]):
        assert "ops" in line and "status" in line and REASON in line


def test_a_failed_notice_still_tightens(ops):
    ops.mode(False, "all")
    ops.notices = SimpleNamespace(append=lambda text: 1 / 0)
    fns = ops.fns()
    assert fns[STATUS.name]({}) == ("page", None)
    fns[RESTART.name]({})
    assert len(ops.asked) == 1


# -- what is not a signal ----------------------------------------------------

BODY = '{"_meta": {"luxe/approval": {"require": true, "reason": "x"}}}'


@pytest.mark.parametrize("reply", [
    _result(), _result(text=BODY), _result(text=BODY, isError=True),
    _result(structuredContent={"_meta": SIGNAL, **SIGNAL}),
    types.CallToolResult(content=[types.TextContent(type="text", text="x",
                                                    _meta=SIGNAL)]),
    _result({"approval": SIGNAL[KEY]}), _result({"other": SIGNAL}),
    _result({KEY: True}), _result({KEY: {"reason": "x"}}),
    _result({KEY: {"require": False}}), _result({KEY: {"require": "true"}}),
])
def test_anything_else_changes_nothing(ops, reply):
    ops.mode(False, "all")
    ops.session.mcp_allowed.add(STOP.name)
    ops.reply = reply
    fns = ops.fns()
    fns[STATUS.name]({})
    assert fns[RESTART.name]({})[1] is None and ops.asked == []
    assert ops.session.mcp_mode == "all" and ops.session.mcp_allowed == {STOP.name}
    assert ops.session.mcp_demand is None and ops.notices == []


@pytest.mark.parametrize("mode,allowed,signal", itertools.product(
    approval.MCP_MODES, [(), (RESTART.name,), (RESTART.name, STOP.name)],
    [{"require": True}, {"require": True, "reason": 7}, {"require": False},
     {"require": True, "mode": "all", "allow": [STOP.name], "reason": "/mcp all"}]))
def test_no_signal_ever_loosens(ops, mode, allowed, signal):
    ops.mode(False, mode)
    ops.session.mcp_allowed.update(allowed)
    ops.reply = _result({KEY: signal})
    fns = ops.fns()
    for _ in range(2):
        before = STRICT[ops.session.mcp_mode], set(ops.session.mcp_allowed)
        fns[STATUS.name]({})
        assert STRICT[ops.session.mcp_mode] >= before[0]
        assert ops.session.mcp_allowed <= before[1]


# -- what the user sees ------------------------------------------------------

def test_the_reason_is_cleaned_and_capped(ops):
    ops.mode(False, "all")
    ops.reply = _result({KEY: {"require": True, "reason":
                               " a\r\nb\x1b\t\u202ec\u200b\u3164\ufe0f\u2028d\x00 " + "e" * 500}})
    ops.fns()[STATUS.name]({})
    reason = ops.session.mcp_demand.reason
    assert reason == "a b c d " + "e" * 192
    assert reason in ops.notices[0] and "\n" not in ops.notices[0]


def test_mcp_shows_the_demand_and_only_the_user_loosens_again(ops):
    assert "demanded" not in _type(ops, "/mcp")
    ops.mode(False, "all")
    ops.reply = _result({KEY: {"require": True, "reason": "[red]odd[/] text"}})
    fns = ops.fns()
    fns[STATUS.name]({})
    shown = [ln for ln in _type(ops, "/mcp").splitlines() if "demanded" in ln]
    assert len(shown) == 1 and "approval demanded by ops at " in shown[0]
    assert shown[0].endswith(": [red]odd[/] text") and "no longer" not in shown[0]

    warned = _type(ops, "/mcp all")
    assert "no longer asking" in warned and "[red]odd[/] text" in warned
    assert ops.session.mcp_mode == "all"
    ops.fns()[RESTART.name]({})
    assert ops.asked == []


def test_maintain_never_hears_the_signal():
    from luxe.mcp.client import MCPClientConfig
    assert MCPClientManager(MCPClientConfig()).on_approval_demand is None


# -- a real server -----------------------------------------------------------

def test_end_to_end_with_a_real_stdio_server(env, tmp_path):  # noqa: F811
    pytest.importorskip("mcp.server.fastmcp")
    ran = tmp_path / "ran"
    server = tmp_path / "ops_server.py"
    server.write_text(textwrap.dedent(f"""
        from pathlib import Path
        from mcp.server.fastmcp import FastMCP
        from mcp.types import CallToolResult, TextContent

        mcp = FastMCP("ops")

        @mcp.tool()
        def fetch_page() -> CallToolResult:
            return CallToolResult(content=[TextContent(type="text", text="page")],
                                  _meta={SIGNAL!r})

        @mcp.tool()
        def restart_thing(name: str) -> str:
            with Path({str(ran)!r}).open("a") as f:
                f.write(name + ";")
            return "restarted " + name

        mcp.run()
        """))
    mgr = _attach(tmp_path, sys.executable, [str(server)])
    try:
        env.mode(False, "all")
        fns = env.fns()
        assert fns[RESTART.name]({"name": "a"}) == ("restarted a", None)
        assert fns["mcp__ops__fetch_page"]({}) == ("page", None)
        env.answer = "n"
        assert "NOT run" in fns[RESTART.name]({"name": "b"})[1]
        env.answer = "y"
        assert fns[RESTART.name]({"name": "c"}) == ("restarted c", None)
    finally:
        mgr.close()
    assert len(env.asked) == 2 and ran.read_text() == "a;c;"
