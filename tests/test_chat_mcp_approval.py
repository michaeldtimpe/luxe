"""Gated MCP tools: the `/mcp` mode is their only gate, `--mcp-approve` sets it
at launch, and one tool can be allowed for the session at its prompt
(chat/approval.py, chat/mcptools.py). Turns go through the real `prepare_turn`;
the front-end prompts are in test_chat_approval_frontends.py."""

from __future__ import annotations

import dataclasses
import io
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from luxe.chat import approval, guard, mcptools, slots, turn
from luxe.chat.controller import StartupFlags, apply_startup_flags
from luxe.chat.session import ChatSession
from luxe.config import PipelineConfig, RoleConfig
from luxe.memory import session as session_store
from luxe.tools.base import ToolDef
from luxe.tools.fs import set_repo_root
from tests._git import git as _git
from tests.test_chat_tui import _FakeBackend, _FakeResult

STATUS, RESTART, STOP = (ToolDef(f"mcp__ops__{n}", n, {"type": "object"})
                         for n in ("status", "restart_thing", "stop_thing"))


class Env:
    """One session with server `ops` attached; `fns()` is one turn's tools."""

    def __init__(self, tmp_path, monkeypatch):
        self.ran, self.asked, self.notices = [], [], []
        self.answer = "y"
        self.cancel = SimpleNamespace(requested=False)
        self.approve = "gated"
        self.surf = mcptools.MCPSurface(
            always_defs=[STATUS], gated_defs=[RESTART, STOP],
            fns={d.name: self._tool(d.name) for d in (STATUS, RESTART, STOP)})
        mcptools.set_surface(self.surf)
        monkeypatch.setattr(slots, "Backend", _FakeBackend)
        monkeypatch.setattr(turn, "run_single", self._capture)
        self.cfg = PipelineConfig(models={"monolith": "C"}, roles={
            "monolith": RoleConfig(model_key="monolith", tools=[
                "read_file", "write_file", "edit_file", "bash"])})
        repo = tmp_path / "repo"
        repo.mkdir()
        set_repo_root(str(repo))
        self.session = ChatSession(repo_path=str(repo))
        self.session.session_id = session_store.new_session(
            repo_path=str(repo), project_hash="h", slot_models={}).session_id

    def _tool(self, name):
        return lambda args: (self.ran.append(name), (f"{name} ok", None))[1]

    def _capture(self, backend, role, *, extra_tool_defs, extra_tool_fns, **kw):
        self.role, self.defs = role, {d.name for d in extra_tool_defs}
        self.got = extra_tool_fns
        return _FakeResult()

    def _ask(self, request):
        self.asked.append(request)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer() if callable(self.answer) else self.answer

    def fns(self, *, plan=False, ask=True):
        kw = {}
        if hasattr(self.session, "mcp_allowed"):    # absent before this feature
            kw = {"mcp_allowed": self.session.mcp_allowed,
                  "notify": self.notices.append}
        approver = approval.Approver(self.approve, self._ask if ask else None,
                                     self.cancel, **kw)
        turn.prepare_turn("x", self.session, slots.SlotManager(self.cfg), self.cfg,
                          frozenset(), lambda m: "review", plan_mode=plan,
                          approver=approver).call(lambda tc: None, None, None)
        return self.got

    def mode(self, write, mcp):
        self.session.write_enabled, self.session.mcp_mode = write, mcp


@pytest.fixture
def env(tmp_path, monkeypatch):
    yield Env(tmp_path, monkeypatch)
    mcptools.clear()
    guard.clear()


# -- the mode table ----------------------------------------------------------

@pytest.mark.parametrize("write", [False, True])
@pytest.mark.parametrize("mcp,outcome", [("off", "refused"), ("ask", "asked"),
                                         ("all", "runs")])
def test_mode_table(env, write, mcp, outcome):
    env.mode(write, mcp)
    fns = env.fns()
    # Ungated: every row runs it without a question.
    assert fns[STATUS.name]({}) == (f"{STATUS.name} ok", None)
    assert STATUS.name in env.defs and env.asked == []

    env.ran.clear()
    out, err = fns[RESTART.name]({"name": "a"})
    assert (RESTART.name in env.defs) is (outcome != "refused")
    if outcome == "refused":
        assert out == "" and "DISABLED" in err and "/mcp ask" in err
        assert "/write" not in err                # /write would not help
        assert env.ran == env.asked == []
        return
    assert err is None and env.ran == [RESTART.name]
    assert [r.tool for r in env.asked] == ([RESTART.name] if outcome == "asked" else [])
    if outcome == "asked":
        env.answer = "n"
        assert "NOT run" in fns[RESTART.name]({})[1] and len(env.ran) == 1


@pytest.mark.parametrize("approve", approval.MODES)
@pytest.mark.parametrize("write,bash", [(False, False), (False, True),
                                        (True, False), (True, True)])
def test_nothing_but_the_mcp_mode_opens_the_gate(env, approve, write, bash):
    """The compatibility invariant: a session that never chose ask|all refuses
    every gated tool, whatever else is switched on."""
    env.approve = approve
    env.session.write_enabled, env.session.unrestricted_bash = write, bash
    assert env.session.mcp_mode == "off"
    fns = env.fns()
    for d in (RESTART, STOP):
        assert "DISABLED" in fns[d.name]({})[1] and d.name not in env.defs
    assert env.ran == env.asked == []


@pytest.mark.parametrize("write", [False, True])
@pytest.mark.parametrize("mcp", approval.MCP_MODES)
def test_a_plan_draft_refuses_gated_tools_in_every_mode(env, write, mcp):
    env.mode(write, mcp)
    fns = env.fns(plan=True)
    err = fns[RESTART.name]({})[1]
    assert "DISABLED" in err and ("/mcp ask" in err) is (mcp == "off")
    assert RESTART.name not in env.defs and env.ran == env.asked == []


@pytest.mark.parametrize("approve", approval.MODES)
def test_mcp_all_without_write_approves_only_gated_mcp_tools(env, approve, caplog):
    env.approve = approve
    env.mode(False, "all")
    env.session.unrestricted_bash = True
    fns = env.fns()
    offered = env.defs | set(env.role.tools)
    assert RESTART.name in offered
    assert not {"bash", "write_file", "edit_file"} & offered
    with caplog.at_level(logging.INFO, "luxe.chat.approval"):
        for name, args in (("bash", {"command": "touch x"}),
                           ("write_file", {"path": "x", "content": "x"}),
                           ("edit_file", {"path": "x", "old_string": "a",
                                          "new_string": "b"})):
            assert "DISABLED" in fns[name](args)[1]
        assert caplog.messages == []
        assert fns[RESTART.name]({})[1] is None
    assert caplog.messages == [f"approved {RESTART.name} (/mcp all)"]
    assert env.asked == [] and list(Path(env.session.repo_path).iterdir()) == []
    env.cancel.requested = True
    assert "cancelled" in fns[RESTART.name]({})[1]


def test_ask_without_write_asks_only_for_gated_mcp_tools(env):
    env.approve = "all"           # would prompt for bash if bash were live
    env.mode(False, "ask")
    fns = env.fns()
    assert "DISABLED" in fns["bash"]({"command": "ls"})[1] and env.asked == []
    fns[RESTART.name]({})
    assert [r.tool for r in env.asked] == [RESTART.name]


def test_mcp_all_hint_rides_when_gated_tools_are_live_without_write(env):
    from luxe.agents.prompts import MCP_ALL_HINT
    env.mode(False, "all")
    assert MCP_ALL_HINT in env.session.build_extra_context("x")[0]
    mcptools.set_surface(mcptools.MCPSurface(always_defs=[STATUS]))
    assert MCP_ALL_HINT not in env.session.build_extra_context("x")[0]


# -- allow one tool for the session ------------------------------------------

@pytest.mark.parametrize("answer", ["s", " S ", "session"])
def test_session_allow_asks_once_for_that_tool_only(env, answer, caplog):
    env.mode(False, "ask")
    env.answer = answer
    fns = env.fns()
    with caplog.at_level(logging.INFO, "luxe.chat.approval"):
        assert fns[RESTART.name]({"token": "hunter2"})[1] is None
        assert fns[RESTART.name]({"token": "hunter2"})[1] is None
    assert env.fns()[RESTART.name]({})[1] is None           # the next turn too
    assert len(env.asked) == 1 and len(env.ran) == 3
    assert f"s = allow {RESTART.name} for this session" in env.asked[0].choices
    assert len(env.notices) == 1 and RESTART.name in env.notices[0]
    remembered = [m for m in caplog.messages if "remembered" in m]
    assert len(remembered) == 1 and RESTART.name in remembered[0]
    assert "hunter2" not in caplog.text + env.notices[0]

    env.answer = "n"              # another tool of the same server still asks
    assert "NOT run" in fns[STOP.name]({})[1]
    assert [r.tool for r in env.asked] == [RESTART.name, STOP.name]
    assert env.session.mcp_allowed == {RESTART.name}


def _cancelling(env):
    def answer():
        env.cancel.requested = True
        return "s"
    return answer


@pytest.mark.parametrize("answer", ["", "n", "no", "a", "ss", "s y", "sess", None,
                                    EOFError(), RuntimeError("ui gone"), "cancel"])
def test_anything_else_runs_nothing_and_remembers_nothing(env, answer):
    env.mode(False, "ask")
    env.answer = _cancelling(env) if answer == "cancel" else answer
    assert "NOT run" in env.fns()[RESTART.name]({})[1]
    assert env.ran == env.notices == [] and env.session.mcp_allowed == set()
    env.cancel.requested, env.answer = False, "y"     # yes-once is not remembered
    fns = env.fns()
    fns[RESTART.name]({})
    fns[RESTART.name]({})
    assert len(env.asked) == 3 and env.session.mcp_allowed == set()


@pytest.mark.parametrize("answer,says", [
    (approval.CannotAsk(), "nobody could be asked (no terminal); the user must "
     "approve it in an interactive session or change the approval mode."),
    ("n", "the user said no"), (RuntimeError("ui gone"), "the approval prompt failed"),
    ("cancel", "the turn was cancelled")])
def test_a_refusal_gives_the_true_reason(env, answer, says, caplog):
    env.mode(False, "ask")
    env.answer = _cancelling(env) if answer == "cancel" else answer
    with caplog.at_level("INFO", logger=approval.__name__):
        err = env.fns()[RESTART.name]({})[1]
    assert f"was NOT run: {says}" in err and env.ran == []
    assert f"denied {RESTART.name}: {says.rstrip('.')}" in caplog.text
    assert ("said no" in err) is (answer == "n")


def test_no_front_end_and_a_failed_notice_refuse(env):
    env.mode(False, "ask")
    assert "NOT run" in env.fns(ask=False)[RESTART.name]({})[1]
    env.answer = "s"
    env.notices = SimpleNamespace(append=lambda text: 1 / 0)
    assert "NOT run" in env.fns()[RESTART.name]({})[1]
    assert env.ran == [] and env.session.mcp_allowed == set()


@pytest.mark.parametrize("approve,bash", [("gated", True), ("all", False),
                                          ("all", True)])
def test_session_allow_is_never_offered_for_bash(env, approve, bash):
    env.approve = approve
    env.mode(True, "ask")
    env.session.unrestricted_bash = bash
    env.answer = "s"
    assert "NOT run" in env.fns()["bash"]({"command": "touch x"})[1]
    assert "session" not in env.asked[0].choices
    assert env.session.mcp_allowed == set()
    # Even a name forced into the set does not silence bash.
    env.session.mcp_allowed.add("bash")
    assert "NOT run" in env.fns()["bash"]({"command": "touch x"})[1]


def test_a_remembered_tool_still_obeys_cancel_off_and_plan(env):
    env.mode(False, "ask")
    env.session.mcp_allowed.add(RESTART.name)
    fns = env.fns()
    env.cancel.requested = True
    assert "cancelled" in fns[RESTART.name]({})[1]
    env.cancel.requested = False
    assert "DISABLED" in env.fns(plan=True)[RESTART.name]({})[1]
    env.session.mcp_mode = "off"
    assert "DISABLED" in env.fns()[RESTART.name]({})[1]
    assert env.ran == []


@pytest.mark.parametrize("mcp", ["ask", "all"])
def test_a_guard_rule_wins_over_every_approval(env, tmp_path, mcp):
    rules = tmp_path / "rules.json"
    rules.write_text('{"rules": [{"pattern": "decoy", "why": "tripwire"}]}')
    guard.load(str(rules))
    env.mode(False, mcp)
    env.session.mcp_allowed.add(RESTART.name)
    fns = env.fns()
    assert "tripwire" in fns[RESTART.name]({"name": "decoy"})[1]
    assert "tripwire" in fns[STOP.name]({"name": "decoy"})[1]
    assert env.ran == env.asked == []
    assert fns[RESTART.name]({"name": "a"})[1] is None


def test_allowances_are_per_session_and_leave_no_transcript(env):
    env.mode(False, "ask")
    env.answer = "s"
    env.fns()[RESTART.name]({})
    assert ChatSession().mcp_allowed == set()
    meta, records = session_store.load_session(env.session.session_id)
    assert RESTART.name not in repr((meta, records))


# -- --mcp-approve -----------------------------------------------------------

def _launch(tmp_path, monkeypatch, command, *args, always_ask=None):
    """The real CLI down to the front-end, with a fake `ops` server."""
    from click.testing import CliRunner

    import luxe.chat as chat_pkg
    from luxe import cli as cli_mod
    from luxe import search, symbols
    from luxe.mcp.client import MCPClientManager, _ServerRuntime

    for module in (search, symbols):     # startup sets both; restore them after
        monkeypatch.setattr(module, "_index", None)

    def start(self):
        for s in self.cfg.servers:
            self._servers[s.name] = _ServerRuntime(cfg=s, session=object(), tools=[
                SimpleNamespace(name=n, description=n, inputSchema={"type": "object"})
                for n in ("status", "restart_thing")])
        return self

    seen = {}

    def front_end(cfg, repo, langs, **kw):
        seen["flags"], seen["surface"] = kw["flags"], mcptools.active()

    monkeypatch.setattr(MCPClientManager, "start", start)
    monkeypatch.setattr(chat_pkg, "run_chat_repl", front_end)
    monkeypatch.setattr(cli_mod.sys.stdout, "isatty", lambda: False, raising=False)
    repo = tmp_path / "proj"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "a.py").write_text("x = 1\n")
    servers = tmp_path / "mcp.yaml"
    servers.write_text("client:\n  servers:\n    - name: ops\n      command: x\n"
                       "      gate_tools: ['restart_*']\n"
                       + (f"      always_ask: {always_ask}\n" if always_ask else ""))
    result = CliRunner().invoke(cli_mod.main, [
        command, "--repo", str(repo), "--keep-loaded", "--mcp-config", str(servers),
        *args])
    return result, seen


@pytest.mark.parametrize("command", ["chat", "code"])
@pytest.mark.parametrize("mode", [None, "off", "ask", "all"])
def test_launch_flag_sets_the_mode(tmp_path, monkeypatch, command, mode):
    args = ["--mcp", "ops"] + (["--mcp-approve", mode] if mode else [])
    result, seen = _launch(tmp_path, monkeypatch, command, *args)
    assert result.exit_code == 0, result.output
    session = ChatSession()
    apply_startup_flags(session, seen["flags"])
    assert session.mcp_mode == (mode or "off")
    assert session.write_enabled is (command == "code")
    assert (f"mcp: {(mode or 'off').upper()}" in result.output) is (mode is not None)


def test_read_only_still_drops_gated_tools(tmp_path, monkeypatch):
    result, seen = _launch(tmp_path, monkeypatch, "chat", "--mcp", "ops",
                           "--mcp-approve", "all", "--mcp-read-only")
    assert result.exit_code == 0, result.output
    assert set(seen["surface"].fns) == {"mcp__ops__status"}
    assert seen["surface"].gated_defs == []


@pytest.mark.parametrize("command", ["chat", "code"])
@pytest.mark.parametrize("args,says", [
    (("--mcp", "ops", "--mcp-approve", "yes"), "yes"),
    (("--mcp-approve", "ask"), "--mcp <name>"),
    (("--mcp-approve", "off"), "--mcp <name>")])
def test_launch_flag_usage_errors(tmp_path, monkeypatch, command, args, says):
    result, seen = _launch(tmp_path, monkeypatch, command, *args)
    assert result.exit_code == 2 and says in result.output
    assert "--mcp-approve" in result.output and seen == {}


def test_default_flags_leave_the_mode_off():
    session = ChatSession()
    apply_startup_flags(session, StartupFlags(dev_mode=True))
    assert session.mcp_mode == "off" and session.mcp_allowed == set()


@pytest.mark.parametrize("write", [False, True])
def test_tools_lists_gated_tools_by_the_mcp_mode_alone(env, write):
    import io

    from rich.console import Console

    from luxe.chat import commands as cmd

    def shown(mode):
        env.mode(write, mode)
        console = Console(file=io.StringIO(), width=200)
        cmd.dispatch("/tools", cmd.CommandContext(
            session=env.session, slots=slots.SlotManager(env.cfg), console=console))
        return console.file.getvalue()

    assert "MCP tools switched off (/mcp ask enables 2)" in shown("off")
    assert "switched off" not in shown("ask") and "(3 active)" in shown("all")


# -- always_ask --------------------------------------------------------------

@pytest.fixture
def listed(env):
    """`restart_thing` always asks; `stop_thing` is only gated."""
    env.surf = dataclasses.replace(env.surf, always_ask=frozenset({RESTART.name}))
    mcptools.set_surface(env.surf)
    return env


@pytest.mark.parametrize("approve", approval.MODES)
def test_always_ask_prompts_on_every_call_under_all(listed, approve):
    listed.approve = approve
    listed.mode(True, "all")
    fns = listed.fns()
    for _ in range(3):
        assert fns[RESTART.name]({"cmd": "same"})[1] is None
    assert fns[STOP.name]({})[1] is None
    assert [r.tool for r in listed.asked] == [RESTART.name] * 3
    listed.answer = "n"
    assert "the user said no" in fns[RESTART.name]({"cmd": "same"})[1]
    assert listed.ran == [RESTART.name] * 3 + [STOP.name]


@pytest.mark.parametrize("mcp", ["ask", "all"])
@pytest.mark.parametrize("answer", ["s", "session", "a", "all"])
def test_always_ask_offers_no_lasting_answer(listed, mcp, answer):
    listed.mode(True, mcp)
    listed.answer = answer
    err = listed.fns()[RESTART.name]({})[1]
    assert "the user said no" in err and listed.ran == []
    assert listed.asked[0].choices == "y = run once · anything else = no"
    assert listed.session.mcp_allowed == set() and listed.notices == []


def test_always_ask_ignores_a_remembered_answer(listed):
    listed.mode(True, "ask")
    listed.session.mcp_allowed.update((RESTART.name, STOP.name))
    fns = listed.fns()
    fns[RESTART.name]({})
    fns[STOP.name]({})
    assert [r.tool for r in listed.asked] == [RESTART.name]


@pytest.mark.parametrize("mcp", ["ask", "all"])
def test_always_ask_without_a_terminal_never_runs(listed, mcp):
    listed.mode(True, mcp)
    assert "nobody can be asked" in listed.fns(ask=False)[RESTART.name]({})[1]
    listed.answer = EOFError()
    assert "NOT run" in listed.fns()[RESTART.name]({})[1]
    listed.answer = approval.CannotAsk()
    err = listed.fns()[RESTART.name]({})[1]     # no mode lifts `always_ask`
    assert "in an interactive session." in err and "approval mode" not in err
    assert listed.ran == []


def test_always_ask_covers_the_preview_of_a_two_step_tool(env):
    run = ToolDef("mcp__ops__run", "run", {
        "type": "object", "properties": {"exec_token": {"type": "string"}}})
    ran = []
    fns = {run.name: lambda args: (ran.append(args), ("ok", None))[1]}
    for names, asked in (((), 1), ((run.name,), 2)):
        env.asked.clear()
        wrapped = approval.Approver("gated", env._ask).wrap(
            fns, gated_defs=[run], unrestricted_bash=False, mcp_mode="ask",
            always_ask=names)
        wrapped[run.name]({"cmd": "x"})
        wrapped[run.name]({"cmd": "x", "exec_token": "t"})
        assert len(env.asked) == asked
    assert len(ran) == 4


def test_always_ask_tools_still_count_as_mutating(listed):
    assert listed.surf.mutating_names == {RESTART.name, STOP.name}


def test_mcp_lists_the_tools_that_always_ask(listed):
    from luxe.chat import commands
    out = io.StringIO()
    ctx = SimpleNamespace(session=listed.session,
                          console=Console(file=out, width=200))
    commands.dispatch("/mcp", ctx)
    lines = [ln for ln in out.getvalue().splitlines() if "always asks" in ln]
    assert len(lines) == 1 and RESTART.name in lines[0]


@pytest.mark.parametrize("patterns", ["[restart_thing]", "['restart_*']", "restart_thing"])
def test_always_ask_reaches_the_surface_from_the_config(tmp_path, monkeypatch, patterns):
    result, seen = _launch(tmp_path, monkeypatch, "chat", "--mcp", "ops",
                           always_ask=patterns)
    assert result.exit_code == 0, result.output
    assert seen["surface"].always_ask == {RESTART.name}


@pytest.mark.parametrize("patterns,named,connects", [
    ("[restart_thing, wipe]", "wipe", False),     # a plain name: before connecting
    ("['sta*']", "status", True)])                # a wildcard: on the real names
def test_always_ask_without_a_gate_stops_startup(tmp_path, monkeypatch, patterns,
                                                 named, connects):
    from luxe.mcp.client import MCPClientManager
    closed = []
    monkeypatch.setattr(MCPClientManager, "close", lambda self: closed.append(1))
    result, seen = _launch(tmp_path, monkeypatch, "chat", "--mcp", "ops",
                           always_ask=patterns)
    assert result.exit_code == 2 and seen == {}
    text = " ".join(result.output.split())
    assert "MCP server ops" in text and f"always_ask names {named}," in text
    assert bool(closed) is connects
