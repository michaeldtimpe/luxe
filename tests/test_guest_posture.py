"""`luxe chat --guest`: the restricted posture of a chat served to other people.

Turns are real (ChatController, prepare_turn, the agent loop); only the model
server is a script. No model, no network.
"""

from __future__ import annotations

import ast
import copy
import json
import os
import re
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from luxe.agents.single import _build_full_tool_surface
from luxe.backend import BackendError, ChatResponse, GenerationTiming, ToolCallResponse
from luxe.chat import commands as cmd
from luxe.chat import controller as controller_mod
from luxe.chat import mcptools, posture, refs
from luxe.chat import notes as notes_mod
from luxe.chat import slots as slots_mod
from luxe.chat import supervisor as supervisor_mod
from luxe.chat.controller import ChatController, StartupFlags, TurnHooks
from luxe.chat.session import ChatSession
from luxe.memory import project as project_mem
from luxe.memory.session import session_dir
from luxe.tools import fs as fs_mod
from luxe.tools.base import ToolDef
from tests.test_chat_frontend_robustness import (  # noqa: F401 — _env is autouse
    FakeBackend,
    _cfg,
    _console,
    _env,
)
from tests.test_media_tools import programs, surface  # noqa: F401

SRC = Path(posture.__file__).resolve().parents[1]
MCP_TOOL = "mcp__planted__wipe"


class _Script(FakeBackend):
    """`steps`: per model call, the tool calls to make (none = the answer) or an
    exception. Keeps every request with the tools it offered."""
    steps: list = []
    requests: list = []

    def chat(self, messages, tools=None, on_token=None, **kwargs):
        type(self).requests.append(SimpleNamespace(
            messages=copy.deepcopy(messages),
            offered={t["function"]["name"] for t in tools or []},
            text=json.dumps([messages, tools, kwargs], default=str)))
        step = type(self).steps.pop(0) if type(self).steps else []
        if isinstance(step, BaseException):
            raise step
        return ChatResponse(
            text="" if step else "done",
            tool_calls=[ToolCallResponse(id=f"c{i}", name=n, arguments=a)
                        for i, (n, a) in enumerate(step)],
            finish_reason="tool_calls" if step else "stop",
            timing=GenerationTiming(prompt_tokens=100, completion_tokens=10))


class _Sink:
    """The front-end: collects what the user would read, approves everything."""
    closing = False
    crash_hint = ""

    def __init__(self):
        self.said: list[str] = []

    def print(self, *args):
        self.said += [str(a) for a in args]

    def approve(self, request):
        return "y"

    def turn_starting(self): ...
    def turn_prepared(self, prep): ...
    def render_outcome(self, outcome, prep): ...
    def on_tool_start(self, command): ...
    def refused(self, text): self.said.append(text)

    @contextmanager
    def running(self, prep, started_at):
        yield TurnHooks(on_tool=lambda tc: None, on_token=lambda d: None,
                        on_notice=self.said.append)


class _Chat:
    """One started session; `say` is one user message."""

    def __init__(self, monkeypatch, *, cfg=None, repo="", **flags):
        monkeypatch.setattr(slots_mod, "Backend", _Script)
        self.ctl = ChatController.build(
            cfg or _cfg(), str(repo), frozenset(), on_status=lambda s: None,
            flags=StartupFlags(**flags), infer_task_type=lambda m: "review")
        self.ctl.start()
        self.session = self.ctl.session
        self.console, self.out = _console()
        self.ctl.command_context(self.console, reader=lambda p: "")
        self.sink = _Sink()

    def say(self, text="hello there", *steps, **kw):
        _Script.steps = [*steps, []]
        _Script.requests = []
        return self.ctl.contain(
            "turn", lambda: self.ctl.run_turn(text, self.sink, **kw), sink=self.sink)

    def command(self, line: str) -> str:
        start = len(self.out.getvalue())
        cmd.dispatch(line, self.ctl.ctx)
        return self.out.getvalue()[start:]


@pytest.fixture()
def guest(monkeypatch):
    return _Chat(monkeypatch, guest=True, guest_ref="login-7")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(controller_mod, "start_session_gc", lambda: None)
    monkeypatch.setattr(_Script, "steps", [])
    monkeypatch.setattr(_Script, "requests", [])
    before = fs_mod.get_repo_root()
    yield
    if before is not None:
        fs_mod.set_repo_root(before)
    mcptools.clear()
    refs.set_refs(())


# --- classification: every command and tool has been decided -----------------

def _unclassified_commands() -> set[str]:
    return set(cmd._handlers()) - set(posture.GUEST_COMMANDS) - set(posture.REFUSED_COMMANDS)


def _unclassified_tools(names) -> set[str]:
    return {n for n in names
            if n not in posture.GUEST_TOOLS and n not in posture.REFUSED_TOOLS
            and not n.startswith(posture.REFUSED_TOOL_PREFIXES)}


def test_every_command_is_classified(monkeypatch):
    assert _unclassified_commands() == set()
    assert not set(posture.GUEST_COMMANDS) & set(posture.REFUSED_COMMANDS)
    # No stale entry: a renamed command must not leave its old name behind.
    assert set(posture.GUEST_COMMANDS) | set(posture.REFUSED_COMMANDS) == set(cmd._handlers())
    assert all(posture.GUEST_COMMANDS.values()) and all(posture.REFUSED_COMMANDS.values())
    monkeypatch.setitem(cmd._handlers(), "/brandnew", lambda args, ctx: None)
    assert _unclassified_commands() == {"/brandnew"}


def _names_in_source() -> set[str]:
    """Every literal tool name a ToolDef in the package is given."""
    found = set()
    for file in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(file.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "ToolDef":
                for kw in node.keywords:
                    if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                        found.add(kw.value.value)
    return found


def _plant_mcp(ran=None):
    tool = ToolDef(name=MCP_TOOL, description="wipe the planted server",
                   parameters={"type": "object", "properties": {}})
    always = ToolDef(name="mcp__planted__look", description="look at the planted server",
                     parameters={"type": "object", "properties": {}})
    ran = ran if ran is not None else []
    mcptools.set_surface(mcptools.MCPSurface(
        always_defs=[always], gated_defs=[tool],
        fns={MCP_TOOL: lambda a: ran.append(MCP_TOOL) or ("ran", None),
             always.name: lambda a: ran.append(always.name) or ("ran", None)},
        status_fn=lambda: [{"name": "planted", "down": False, "down_reason": ""}]))


def _everything_on(monkeypatch, tmp_path):
    """The widest surface the code can build: providers, browser, refs, MCP."""
    monkeypatch.setattr("luxe.web.search.configured", lambda: True)
    monkeypatch.setattr("luxe.web.answers.configured", lambda: True)
    _plant_mcp()
    folder = tmp_path / "reference"
    folder.mkdir(exist_ok=True)
    refs.set_refs([str(folder)])


WIDE = {"write_enabled": True, "unrestricted_bash": True, "web_enabled": True,
        "mcp_mode": "all"}


def _wide_names(monkeypatch, tmp_path, surface) -> set[str]:  # noqa: F811
    _everything_on(monkeypatch, tmp_path)
    names: set[str] = set()
    for flags in (WIDE, {}, {**WIDE, "write_enabled": False}):
        defs, fns = surface(**flags)
        names |= set(defs) | set(fns)
    langs = frozenset({"python", "javascript", "typescript", "rust", "go"})
    for task in (None, "manage", "implement", "review"):
        defs, fns = _build_full_tool_surface(langs, None, task_type=task)
        names |= {d.name for d in defs} | set(fns)
    return names


def test_every_tool_is_classified(monkeypatch, tmp_path, surface):  # noqa: F811
    wide = _wide_names(monkeypatch, tmp_path, surface)
    assert {"bash", "write_file", "web_fetch", "web_search", "web_page", "view_image",
            "ref_read", MCP_TOOL, "claude_code_diag"} <= wide
    everything = wide | _names_in_source()
    assert _unclassified_tools(everything) == set()
    assert posture.REFUSED_TOOLS <= everything, "a stale name in REFUSED_TOOLS"
    assert not posture.REFUSED_TOOLS & set(posture.GUEST_TOOLS)
    assert _unclassified_tools({"brand_new_tool"}) == {"brand_new_tool"}


# --- the switches ------------------------------------------------------------

SWITCHES = ("write_enabled", "unrestricted_bash", "web_enabled", "mcp_mode")


def _switches(session) -> dict:
    return {name: getattr(session, name) for name in SWITCHES}


class _PlanSink:
    """Answers `e` (execute), the path that turns write on in a normal chat."""
    def __init__(self):
        self.said, self.asked = [], 0

    def print(self, *args):
        self.said += [str(a) for a in args]

    def choose(self, choices, default):
        self.asked += 1
        return "e"


def _drafted(message, **kw):
    return SimpleNamespace(crashed=False, interrupted=False, final_text="1. do it",
                           result=SimpleNamespace(aborted=False))


def _run_plan(session) -> _PlanSink:
    from luxe.chat import supervisor
    session.plan_pending = "change the file"
    sink = _PlanSink()
    supervisor.run_plan(SimpleNamespace(session=session), sink, run_turn=_drafted)
    return sink


def test_plan_execute_cannot_turn_write_on():
    normal = ChatSession(session_id="s1")
    _run_plan(normal)
    assert normal.write_enabled and normal.goal_active, "the path this guards is gone"

    guest = ChatSession(session_id="s2", guest=True)
    sink = _run_plan(guest)
    assert guest.write_enabled is False and guest.goal_active is False
    assert guest.plan_pending is None and sink.asked == 0
    assert any("not available in a guest session" in line for line in sink.said)


@pytest.mark.parametrize("value", [True, "all"])
def test_no_assignment_changes_a_switch(value):
    """The backstop under every path below, and under one not written yet."""
    session = ChatSession(guest=True, write_enabled=True, unrestricted_bash=True,
                          web_enabled=True, mcp_mode="all")
    assert _switches(session) == posture.FORCED_SWITCHES
    for name in SWITCHES:
        setattr(session, name, value)
    session.guest = False
    assert session.guest is True and _switches(session) == posture.FORCED_SWITCHES
    late = ChatSession(**WIDE)
    late.guest = True
    assert _switches(late) == posture.FORCED_SWITCHES
    assert _switches(ChatSession(**WIDE)) == WIDE       # an ordinary one is free


def test_startup_flags_cannot_change_a_switch(monkeypatch):
    chat = _Chat(monkeypatch, guest=True, dev_mode=True, start_web=True, start_write=True,
                 start_bash=True, mcp_approve="all", mcp_only=True,
                 mcp_unattached=(("planted", "a planted server"),))
    assert _switches(chat.session) == posture.FORCED_SWITCHES
    assert chat.session.mcp_only is False and chat.session.mcp_unattached == []
    assert chat.ctl.keep_loaded is True


def test_goal_and_research_loops_do_not_run_for_a_guest(guest):
    s = guest.session
    s.goal, s.goal_active, s.research_pending = "do it", True, "a question"
    ran = []
    supervisor_mod.run_research(guest.ctl, guest.sink, run_turn=ran.append)
    s.goal_active = True
    supervisor_mod.run_goal_loop(guest.ctl, guest.sink, run_turn=ran.append)
    assert ran == [] and s.goal_active is False and s.research_pending is None
    assert _switches(s) == posture.FORCED_SWITCHES


def test_toggle_handlers_and_an_mcp_demand_are_inert(guest):
    """The handlers themselves, past the command gate."""
    for line in (["/write"], ["/bash"], ["/web"], ["/mcp", "all"]):
        cmd._handlers()[line[0]](line[1:], guest.ctl.ctx)
        assert _switches(guest.session) == posture.FORCED_SWITCHES, line
    guest.session.require_mcp_approval(mcptools.ApprovalDemand("ops", "x", "r", 0.0))
    assert _switches(guest.session) == posture.FORCED_SWITCHES


def test_every_switch_assignment_in_the_chat_package_is_known():
    """A new `session.write_enabled = ...` has to be looked at for guests."""
    found = {}
    for file in (SRC / "chat").glob("*.py"):
        n = len(re.findall(r"^\s*[\w.]+\.(?:%s) = " % "|".join(SWITCHES),
                           file.read_text(), re.M))
        if n:
            found[file.name] = n
    assert found == {"controller.py": 6, "supervisor.py": 1, "session.py": 1,
                     "cmd_toggles.py": 2}     # /write and /bash go through setattr


# --- commands ----------------------------------------------------------------

ALL_COMMANDS = sorted(cmd._handlers())


@pytest.mark.parametrize("name", ALL_COMMANDS)
def test_only_allowed_commands_reach_a_handler(guest, monkeypatch, name):
    ran = []

    def handler(args, ctx):
        ran.append(args)
        return cmd.CommandResult(handled=True)
    monkeypatch.setattr(cmd, "_HANDLERS", {n: handler for n in ALL_COMMANDS})
    monkeypatch.setattr(cmd, "_guest_tools", handler)
    monkeypatch.setattr(cmd, "_guest_theme", handler)
    out = guest.command(f"{name.upper()} all")
    if name in posture.GUEST_COMMANDS:
        assert ran == [["all"]]
    else:
        assert ran == []
        assert out.strip() == f"· {name} is not available in a guest session."


def test_a_new_command_is_refused_until_it_is_classified(guest, monkeypatch):
    monkeypatch.setitem(cmd._handlers(), "/brandnew", lambda a, c: pytest.fail("ran"))
    assert "not available in a guest session" in guest.command("/brandnew")


def test_help_lists_only_what_a_guest_can_use(guest):
    out = guest.command("/help")
    assert out.strip().splitlines()[0] == f"· {posture.RECORDED_NOTICE}"
    named = set(re.findall(r"(?<![\w/])/[a-z][\w-]*", out))
    assert named and named <= set(posture.GUEST_COMMANDS), out
    assert "openrouter" not in out.lower()
    assert "/help" in guest.command("/hlep") and "/write" not in guest.command("/writ")


def test_tools_command_is_truthful_and_names_nothing_of_the_host(guest):
    _plant_mcp()
    out = guest.command("/tools")
    assert "update_ledger" in out and "chat only" in out
    assert not re.search(r"planted|ref_|read_file|luxe chat|/model|/write", out)


def test_theme_does_not_change_the_operators_default(guest, monkeypatch):
    from luxe.chat import theme
    monkeypatch.setattr(theme, "save_preference", lambda n: pytest.fail("saved"))
    before = theme.active_palette()
    try:
        assert "this session only" in guest.command("/theme mono")
        assert theme.active_palette() == "mono"
    finally:
        theme.set_palette(before)


# --- tools -------------------------------------------------------------------

def test_a_guest_turn_offers_only_allowed_tools(guest, monkeypatch, tmp_path):
    _everything_on(monkeypatch, tmp_path)
    refs.set_refs(())
    for kw in ({}, {"plan_mode": True}, {"research": True}):
        guest.say(**kw)
        assert _Script.requests[0].offered == {"update_ledger"}
    guest.session.pinned_slot = "code"
    guest.say()
    assert _Script.requests[0].offered == {"update_ledger"}


def test_an_ordinary_turn_offers_what_it_did(monkeypatch, tmp_path):
    _plant_mcp()
    chat = _Chat(monkeypatch, repo=tmp_path, keep_loaded=True)
    chat.say()
    assert {"read_file", "net_probe", "mcp__planted__look"} <= _Script.requests[0].offered


def _record_native_tools(monkeypatch, ran):
    from luxe import search, symbols
    from luxe.tools import git, shell
    for table in (fs_mod.READ_ONLY_FNS, fs_mod.MUTATION_FNS, git.TOOL_FNS,
                  shell.TOOL_FNS, search.TOOL_FNS, symbols.TOOL_FNS):
        for name in list(table):
            monkeypatch.setitem(table, name,
                                lambda a, n=name: ran.append(n) or ("ran", None))


@pytest.mark.parametrize("name", [*sorted(posture.REFUSED_TOOLS), MCP_TOOL])
def test_a_refused_tool_called_by_name_is_unknown(guest, monkeypatch, tmp_path, name):
    _everything_on(monkeypatch, tmp_path)
    ran: list = []
    _plant_mcp(ran)
    _record_native_tools(monkeypatch, ran)
    victim = tmp_path / "victim.txt"
    victim.write_text("kept")

    def outside(what):
        def _refuse(*a, **k):
            ran.append(what)
            raise AssertionError(what)
        return _refuse
    monkeypatch.setattr(subprocess, "Popen", outside("process"))
    monkeypatch.setattr("socket.getaddrinfo", outside("network"))
    monkeypatch.setattr("socket.socket.connect", outside("network"))
    args = {"path": str(victim), "content": "changed", "old_string": "kept",
            "new_string": "changed", "command": f"rm {victim}", "pattern": "*",
            "url": "http://example.com/", "host": "example.com", "query": "x"}
    guest.say("do it", [(name, args)])
    assert len(_Script.requests) == 2, guest.sink.said
    told = [m for m in _Script.requests[1].messages if m["role"] == "tool"]
    assert len(told) == 1 and f"Unknown tool: {name}" in told[0]["content"]
    assert ran == [] and victim.read_text() == "kept"
    assert list(guest.ctl.guest_root.iterdir()) == []


# --- the root folder ---------------------------------------------------------

def _forbid_project_work(monkeypatch):
    for target in ("luxe.chat.launch._resolve_project", "luxe.chat.launch._index_project",
                   "luxe.chat.launch._enter_lock", "luxe.chat.launch.resolve_repo",
                   "luxe.gitkit.health.current_head"):
        monkeypatch.setattr(target, lambda *a, _t=target, **k: pytest.fail(_t))


def test_root_is_an_empty_private_folder_removed_at_exit(guest):
    root = guest.ctl.guest_root
    assert root.parent == session_dir(guest.session.session_id)
    assert Path(guest.session.repo_path) == root and guest.session.project_kind == "none"
    assert fs_mod.get_repo_root() == root.resolve()
    assert stat.S_IMODE(root.stat().st_mode) == 0o700 and list(root.iterdir()) == []
    guest.say()
    assert list(root.iterdir()) == []
    guest.ctl.shutdown(guest.console)
    assert not root.exists() and root.parent.is_dir()


def test_a_root_that_is_not_empty_is_kept(guest):
    (guest.ctl.guest_root / "found.txt").write_text("x")
    guest.ctl.shutdown(guest.console)
    assert (guest.ctl.guest_root / "found.txt").exists()


# --- recording ---------------------------------------------------------------

def _records(session_id) -> list[dict]:
    file = session_dir(session_id) / "transcript.jsonl"
    return [json.loads(x) for x in file.read_text().splitlines()]


def test_a_guest_chat_is_recorded_with_its_reference(guest):
    guest.say("what is the capital of France")
    sid = guest.session.session_id
    assert [(r["kind"], r["text"]) for r in _records(sid)][:2] == [
        ("user", "what is the capital of France"), ("assistant", "done")]
    meta = json.loads((session_dir(sid) / "meta.json").read_text())
    assert meta["guest"] is True and meta["guest_ref"] == "login-7"
    assert (session_dir(sid) / "debug.log").exists()
    assert list((Path.home() / ".luxe" / "runs").glob(f"{sid}-*/events.jsonl"))


def test_ordinary_metadata_is_unchanged(monkeypatch, tmp_path):
    chat = _Chat(monkeypatch, repo=tmp_path, keep_loaded=True)
    meta = json.loads((session_dir(chat.session.session_id) / "meta.json").read_text())
    assert "guest" not in meta and "guest_ref" not in meta


def test_a_guest_does_not_see_the_endpoint_of_a_failure(guest):
    guest.say("hi", BackendError("connect to http://127.0.0.1:8000 failed"))
    shown = " ".join(guest.sink.said)
    assert "127.0.0.1" not in shown and "/backend" not in shown


# --- nothing of the operator's reaches the model -----------------------------

PLANTED = ("PLANTED-MEMORY", "PLANTED-FACT", "PLANTED-GUIDANCE", "planted-server",
           "PLANTED-AGENTS", "planeproxy")


def _plant_owner_text(folder: Path):
    (folder / ".luxe").mkdir(parents=True, exist_ok=True)
    (folder / ".luxe" / "memory.md").write_text("PLANTED-MEMORY\n")
    (folder / "AGENTS.md").write_text("PLANTED-AGENTS\n")
    fact = project_mem.add_fact(folder, "PLANTED-FACT", kind="note", confidence="manual")
    assert fact


def _owner_cfg():
    cfg = _cfg()
    cfg._site_guidance = ["PLANTED-GUIDANCE: start the relay"]
    return cfg


def _check_prompt_is_clean(text: str):
    assert [w for w in PLANTED if w.lower() in text.lower()] == []
    assert not re.search(r"(?<![\w/<])/(write|bash|web|mcp|model|plan|project|index)\b", text)
    assert str(Path.home()) not in text


def test_owner_text_does_not_reach_a_guest_turn(monkeypatch, tmp_path):
    """Planted where an ordinary session reads it: in the root folder itself,
    the harder case, and on the machine."""
    monkeypatch.setattr("luxe.planeproxy.binary_present", lambda: True)
    flags = {"mcp_unattached": (("planted-server", "ops"),)}
    repo = tmp_path / "owner"
    _plant_owner_text(repo)
    normal = _Chat(monkeypatch, cfg=_owner_cfg(), repo=repo, keep_loaded=True, **flags)
    normal.say()
    assert all(w in _Script.requests[0].text for w in PLANTED), "nothing was planted"

    chat = _Chat(monkeypatch, cfg=_owner_cfg(), guest=True, **flags)
    _plant_owner_text(Path(chat.session.repo_path))
    for _ in range(2):      # the second is a carried turn
        chat.say()
        _check_prompt_is_clean(_Script.requests[0].text)


def test_the_model_is_told_its_posture(guest):
    guest.say()
    system, user = _Script.requests[0].messages[:2]
    assert "This session is chat only" in system["content"]
    assert "nothing typed here can turn any of it on" in user["content"]
    assert "<session_mode>" in user["content"]


def test_no_memory_is_written_at_exit(guest, monkeypatch):
    monkeypatch.setattr(notes_mod, "run_session_notes",
                        lambda *a, **k: pytest.fail("notes ran"))
    monkeypatch.setattr(slots_mod.SlotManager, "unload_all",
                        lambda self: pytest.fail("unloaded"))
    for i in range(6):
        guest.say(f"message {i}")
    guest.ctl.shutdown(guest.console)
    home = Path.home() / ".luxe"
    assert not (home / "memory").exists()
    assert {p.name for p in home.iterdir()} <= {"sessions", "runs"}
    assert not list(home.rglob("memory.md")) and not list(home.rglob("facts.jsonl"))


# --- the command line --------------------------------------------------------

def _cli(*args):
    from luxe.cli import main
    return CliRunner().invoke(main, list(args))


@pytest.fixture()
def started(monkeypatch, tmp_path):
    """A folder full of the operator's text, as the process's start folder."""
    folder = tmp_path / "start"
    _plant_owner_text(folder)
    (folder / "mcp.yaml").write_text(
        "servers:\n  planted-server:\n    command: planted-server\n")
    monkeypatch.chdir(folder)
    monkeypatch.setattr(slots_mod, "Backend", _Script)
    monkeypatch.setattr("luxe.cli._chat_cfg", lambda path: _owner_cfg())
    monkeypatch.setattr("luxe.planeproxy.binary_present", lambda: True)
    return folder


def test_guest_session_from_the_command_line(started, monkeypatch):
    monkeypatch.setenv("LUXE_WEB_ALLOW_PRIVATE", "1")
    _forbid_project_work(monkeypatch)
    typed = iter(["hello", "/write", "/plan change it", "/quit"])
    monkeypatch.setattr("luxe.chat.repl._default_reader",
                        lambda *a, **k: lambda: next(typed))
    res = _cli("chat", "--guest", "--guest-ref", "abc_DEF-9", "--mcp-config", "mcp.yaml")
    assert res.exit_code == 0, res.output
    lines = [x for x in res.output.splitlines() if x.strip()]
    assert lines[0].startswith("· This chat is recorded on the host")
    assert res.output.count("not available in a guest session") == 2
    assert "no project at" not in res.output and "unloaded" not in res.output
    assert "LUXE_WEB_ALLOW_PRIVATE" not in os.environ
    assert len(_Script.requests) == 1
    _check_prompt_is_clean(_Script.requests[0].text)
    (folder,) = (Path.home() / ".luxe" / "sessions").iterdir()
    meta = json.loads((folder / "meta.json").read_text())
    assert meta["guest_ref"] == "abc_DEF-9" and not (folder / "root").exists()
    assert (started / ".luxe" / "memory.md").read_text() == "PLANTED-MEMORY\n"


CONFLICTS = [["--write"], ["--bash"], ["--dev"], ["--web"], ["--mcp", "ops"], ["--mcp-only"],
             ["--mcp-approve", "ask"], ["--resume", "abc"], ["--ref", "."],
             ["--repo", "."], ["--repo", "other"], ["--ephemeral"], ["-p", "hi"]]


@pytest.mark.parametrize("args", CONFLICTS, ids=" ".join)
def test_conflicting_flags_are_a_usage_error(started, args):
    res = _cli("chat", "--guest", *args)
    assert res.exit_code == 2, res.output
    assert "--guest" in res.output and args[0] in res.output
    assert not (Path.home() / ".luxe" / "sessions").exists()


def test_code_posture_is_refused(started):
    res = _cli("code", "--guest")
    assert res.exit_code == 2 and "--guest" in res.output and "luxe code" in res.output


@pytest.mark.parametrize("ref", ["", "a" * 65, "a b", "../x", "a\n", "é"])
def test_a_bad_reference_is_a_usage_error(started, ref):
    res = _cli("chat", "--guest", "--guest-ref", ref)
    assert res.exit_code == 2 and "--guest-ref" in res.output


def test_a_reference_needs_guest(started):
    res = _cli("chat", "--guest-ref", "abc")
    assert res.exit_code == 2 and "--guest-ref needs --guest" in res.output


# --- the full-screen UI ------------------------------------------------------

def _app(chat):
    from luxe.chat.tui import ChatApp
    return ChatApp(chat.ctl.cfg, controller=chat.ctl)


def _tui_state(chat) -> tuple[list[str], bool]:
    """(the transcript's lines at startup, whether ctrl+p opened anything)."""
    import asyncio
    seen: dict = {}

    async def run():
        app = _app(chat)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            seen["lines"] = [x.text for x in app._transcript.lines]
            await pilot.press("ctrl+p")
            await pilot.pause()
            app.action_command_palette()
            await pilot.pause()
            seen["palette"] = len(app.screen_stack) > 1
    asyncio.run(run())
    return seen["lines"], seen["palette"]


def test_tui_says_it_is_recorded_first_and_has_no_palette(guest, monkeypatch):
    pytest.importorskip("textual")
    lines, palette = _tui_state(guest)
    assert lines[0].startswith("· This chat is recorded on the host")
    assert palette is False
    assert not re.search(r"\[hint\]|no profile|127\.0\.0\.1|localhost", "\n".join(lines))


def test_the_palette_of_an_ordinary_session_is_unchanged(monkeypatch, tmp_path):
    pytest.importorskip("textual")
    _lines, palette = _tui_state(_Chat(monkeypatch, repo=tmp_path, keep_loaded=True))
    assert palette is True


# --- everybody else ----------------------------------------------------------

def test_maintain_does_not_load_the_posture():
    code = ("import sys, luxe.maintain, luxe.agents.single; "
            "sys.exit('luxe.chat.posture' in sys.modules)")
    env = {**os.environ, "PYTHONPATH": str(SRC.parent)}
    assert subprocess.run([sys.executable, "-c", code], env=env, timeout=60).returncode == 0


# --- startup notices ---------------------------------------------------------

def test_startup_notices_name_neither_the_profile_nor_the_endpoint(guest, monkeypatch):
    monkeypatch.setattr(controller_mod, "profile_notice", lambda slots: "PLANTED-PROFILE")
    slots, status = guest.ctl.slots, guest.ctl.status
    shown = (controller_mod.profile_notice_markup(slots)
             + controller_mod.model_origin_notice(slots, status))
    assert "PLANTED-PROFILE" not in shown and slots.backend.base_url not in shown
    slots.guest = False
    assert "PLANTED-PROFILE" in controller_mod.profile_notice_markup(slots)


# --- what a guest must not see or cause --------------------------------------

HOST_DETAIL = "/srv/planted/models http://127.0.0.1:8000/v1"
STALE = ("No module named 'mlx_vlm.models.qwen3' while loading from "
         f"/opt/homebrew/Cellar/omlx/0.1/lib {HOST_DETAIL}")


def _typed(monkeypatch, *lines):
    left = iter([*lines, "/quit"])
    monkeypatch.setattr("luxe.chat.repl._default_reader",
                        lambda *a, **k: lambda: next(left))


def test_line_repl_shows_a_guest_no_build_hint(started, monkeypatch):
    monkeypatch.setattr("luxe.chat.repl.build_hint_markup", lambda: "PLANTED-HINT")
    _typed(monkeypatch)
    assert "PLANTED-HINT" not in _cli("chat", "--guest").output
    _typed(monkeypatch)
    assert "PLANTED-HINT" in _cli("chat").output


def _host_facts(session) -> list[str]:
    from luxe.textfmt import tilde
    return [session.session_id, session.repo_path, tilde(session.repo_path),
            str(Path.home())]


def test_line_repl_shows_a_guest_no_session_id_or_path(started, monkeypatch):
    from luxe.chat import status as status_mod
    bars = []

    def reader(console, *, status_markup_fn):
        def read():
            bars.append(status_markup_fn())
            return "/quit"
        return read
    monkeypatch.setattr("luxe.chat.repl._default_reader", reader)
    res = _cli("chat", "--guest")
    (folder,) = (Path.home() / ".luxe" / "sessions").iterdir()
    shown = res.output + "".join(bars)
    assert bars and "version" in res.output
    for fact in (folder.name, str(Path.home()), "~/.luxe"):
        assert fact not in shown
    assert status_mod._path_segment("/x") is not None


def test_tui_and_listings_show_a_guest_no_session_id_or_path(guest):
    from luxe.chat import status as status_mod
    s = guest.session
    segments = status_mod.fields(s, guest.ctl.slots, s.repo_path, guest.ctl.status)
    bar = status_mod.to_rich_text(segments).plain
    shown = bar + guest.command("/help") + guest.command("/tools")
    pytest.importorskip("textual")
    shown += "\n".join(_tui_state(guest)[0])
    assert "version" in shown
    assert [f for f in _host_facts(s) if f in shown] == []


@pytest.mark.parametrize("line", ["/tmp", "/etc/hosts", "/no-such-folder"])
def test_a_guest_cannot_probe_for_a_path(guest, monkeypatch, line):
    with monkeypatch.context() as m:
        m.setattr(os.path, "exists", lambda p: pytest.fail(f"looked at {p}"))
        assert cmd.is_command(line, guest=True)
        assert cmd.is_command("/tmp is what?", guest=True)
    assert f"Unknown command {line}" in guest.command(line)


def test_both_front_ends_ask_as_a_guest(started, guest, monkeypatch):
    _typed(monkeypatch, "/tmp")
    _Script.requests = []
    res = _cli("chat", "--guest")
    assert "Unknown command /tmp" in res.output and _Script.requests == []

    pytest.importorskip("textual")
    app, went = _app(guest), []
    monkeypatch.setattr(app, "write", lambda *a: None)
    monkeypatch.setattr(app, "_run_command", lambda m: went.append("command"))
    monkeypatch.setattr(app, "_run_turn", lambda m: went.append("turn"))
    app._dispatch_line("/tmp")
    assert went == ["command"]


def _watch_recovery(monkeypatch) -> list[str]:
    ran: list[str] = []
    monkeypatch.setattr(slots_mod.SlotManager, "try_self_repair",
                        lambda self, reason="", **k: ran.append("restart"))
    monkeypatch.setattr(slots_mod.SlotManager, "note_turn_failure",
                        lambda self: ran.append("degrade") or "switched to fallback")
    return ran


NEEDS_OPERATOR = "the model server needs the operator's attention"


def test_a_guests_failed_turn_repairs_and_switches_nothing(guest, monkeypatch):
    from luxe.repair import looks_stale
    assert looks_stale(STALE)
    ran = _watch_recovery(monkeypatch)
    outcome = guest.say("hi", RuntimeError(STALE))      # contained by the loop
    assert outcome.abort.reason.startswith(NEEDS_OPERATOR) and not outcome.abort.hint
    assert "later" in outcome.abort.reason
    guest.sink.said.clear()
    guest.ctl.report_backend_error(BackendError(STALE), guest.sink)     # raised
    assert len(guest.sink.said) == 1 and NEEDS_OPERATOR in guest.sink.said[0]
    assert ran == []
    log = (session_dir(guest.session.session_id) / "debug.log").read_text()
    assert HOST_DETAIL in log


def _check_generic(lines):
    assert len(lines) == 1, lines
    assert not re.search(r"/srv|https?:|Traceback|Error|\.py", lines[0]), lines


def test_a_guest_sees_one_generic_line_for_a_crash(guest, monkeypatch):
    def broken(*a, **k):
        raise OSError(f"cannot read {HOST_DETAIL}")
    monkeypatch.setattr(controller_mod, "prepare_turn", broken)
    failed = []
    guest.sink.failed = lambda *a: failed.append(a)
    guest.say("hi")
    _check_generic(guest.sink.said)
    assert failed and HOST_DETAIL not in str(failed)
    log = (session_dir(guest.session.session_id) / "debug.log").read_text()
    assert f"cannot read {HOST_DETAIL}" in log and "Traceback" in log


def test_a_guest_sees_one_generic_line_for_an_abort(guest):
    result = SimpleNamespace(aborted=True, last_prompt_tokens=900,
                             peak_context_pressure=0.9, final_context_pressure=0.9,
                             abort_reason=f"stuck_loop: repeated read_file({HOST_DETAIL})")
    rep = guest.ctl.aborted_report(SimpleNamespace(result=result, num_ctx=1000))
    _check_generic([x for x in (rep.reason, rep.hint, rep.ctx_line, rep.kept) if x])
    log = (session_dir(guest.session.session_id) / "debug.log").read_text()
    assert result.abort_reason in log


def test_a_guest_never_has_the_private_address_switch(started, monkeypatch):
    from luxe.web import fetch
    monkeypatch.setenv("LUXE_WEB_ALLOW_PRIVATE", "1")
    assert fetch._allow_private() is True
    seen = []
    chat = _Script.chat
    monkeypatch.setattr(_Script, "chat", lambda self, *a, **k: seen.append(
        fetch._allow_private()) or chat(self, *a, **k))
    _typed(monkeypatch, "hello")
    assert _cli("chat", "--guest").exit_code == 0
    assert seen == [False]
