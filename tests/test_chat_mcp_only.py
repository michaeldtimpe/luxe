"""What a turn's tool surface really is: the role allowlist's three meanings, and
`luxe chat --mcp-only`. Turns go through the real `prepare_turn` and `run_single`;
only `run_agent` is replaced, so the surface and the prompt are the ones sent."""

from __future__ import annotations

import io
import re
from types import SimpleNamespace

import pytest
from rich.console import Console

from luxe.agents import single
from luxe.chat import commands, guard, mcptools, modelcaps, refs, slots, turn
from luxe.chat.controller import (
    StartupFlags,
    apply_startup_flags,
    mcp_only_summary,
)
from luxe.chat.session import ChatSession
from luxe.config import PipelineConfig, RoleConfig
from luxe.media.tools import availability as media_availability
from luxe.roles import MUTATION_TOOL_NAMES, make_read_only_role
from luxe.tools.base import dispatch_tool
from luxe.tools.fs import set_repo_root
from tests.test_chat_mcp_approval import RESTART, STATUS, STOP, Env, _launch
from tests.test_chat_tui import _FakeResult

EXTRAS = {"update_ledger", "net_probe", "planeproxy_diag", "claude_code_diag"}
NATIVE = {"read_file", "list_dir", "glob", "grep", "bm25_search", "find_symbol",
          "git_diff", "git_log", "git_show", "lint", "typecheck", "security_scan",
          "deps_audit"} | MUTATION_TOOL_NAMES
#: Offered by what is installed on the host (media.sdd).
MEDIA = set(media_availability())
GATED = {RESTART.name, STOP.name}


class Turns(Env):
    def __init__(self, tmp_path, monkeypatch):
        super().__init__(tmp_path, monkeypatch)
        monkeypatch.setattr(turn, "run_single", single.run_single)
        monkeypatch.setattr(single, "run_agent", self._agent)

    def _agent(self, backend, role, *, system_prompt, task_prompt, tool_defs,
               tool_fns, **kw):
        self.offered = {d.name for d in tool_defs}
        self.prompt = system_prompt + "\n" + task_prompt
        self.got = tool_fns
        return _FakeResult()

    def role_tools(self, tools):
        self.cfg = PipelineConfig(models={"monolith": "C"}, roles={
            "monolith": RoleConfig(model_key="monolith", tools=tools)})

    def command(self, line):
        out = io.StringIO()
        ctx = commands.CommandContext(
            session=self.session, slots=slots.SlotManager(self.cfg),
            console=Console(file=out, width=400))
        commands.dispatch(line, ctx)
        return out.getvalue()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr("luxe.tools.fs._REPO_ROOT", tmp_path)    # restored after
    yield Turns(tmp_path, monkeypatch)
    mcptools.clear()
    guard.clear()
    refs.set_refs(())


@pytest.fixture
def only(env):
    env.session.mcp_only = True
    return env


def _no_tool_model(monkeypatch):
    monkeypatch.setattr(modelcaps, "for_model", lambda b, m: modelcaps.ToolCapability(
        modelcaps.UNSUPPORTED, "no tool template"))


# -- the role allowlist ------------------------------------------------------

@pytest.mark.parametrize("tools,offers", [(None, True), ([], False), (["none"], False)])
def test_run_single_allowlist(env, tools, offers):
    single.run_single(None, RoleConfig(model_key="m", tools=tools), goal="x")
    assert bool(env.offered) is offers and bool(env.got) is offers


def test_an_omitted_allowlist_is_still_every_tool():
    assert RoleConfig(model_key="m").tools is None


@pytest.mark.parametrize("tools", [None, [], ["write_file", "edit_file", "bash"]])
def test_a_read_only_role_never_reaches_a_write_tool(env, tools):
    role = make_read_only_role(RoleConfig(model_key="m", tools=tools))
    single.run_single(None, role, goal="x")
    assert not (env.offered | set(env.got)) & MUTATION_TOOL_NAMES


def _readers():
    return set(single.native_tool_names()) - MUTATION_TOOL_NAMES


def test_read_only_with_the_list_omitted_offers_every_reader(env, tmp_path):
    role = make_read_only_role(RoleConfig(model_key="m"))
    single.run_single(None, role, goal="x", task_type="manage")
    assert env.offered == set(env.got) == _readers()
    assert {"read_file", "git_diff", "lint", "cve_lookup"} <= env.offered
    set_repo_root(str(tmp_path))
    before = sorted(tmp_path.rglob("*"))
    for name, args in (("write_file", {"path": "w.txt", "content": "hi"}),
                       ("edit_file", {"path": "w.txt", "old_string": "",
                                      "new_string": "hi"}),
                       ("bash", {"command": "touch w.txt"})):
        assert dispatch_tool(name, args, env.got).error == f"Unknown tool: {name}"
    assert sorted(tmp_path.rglob("*")) == before


def test_read_only_keeps_the_task_and_language_gates(env):
    role = make_read_only_role(RoleConfig(model_key="m"))
    python = frozenset({"python"})
    single.run_single(None, role, goal="x", languages=python)
    full = single._build_full_tool_surface(python, None, "review")[1]
    assert env.offered == set(full) - MUTATION_TOOL_NAMES
    assert "cve_lookup" not in env.offered and "vet_go" not in env.offered


@pytest.mark.parametrize("listed", [None, ["read_file", "peek", "stamp"]])
def test_a_tool_added_later_follows_its_registration(env, monkeypatch, listed):
    from luxe.tools import fs
    from luxe.tools.base import ToolDef

    def add(defs_fn, table, name):
        old = getattr(fs, defs_fn)
        monkeypatch.setattr(fs, defs_fn, lambda: [*old(), ToolDef(name, "x", {})])
        monkeypatch.setitem(getattr(fs, table), name, lambda a: ("", None))

    add("read_only_defs", "READ_ONLY_FNS", "peek")
    add("mutation_defs", "MUTATION_FNS", "stamp")
    single.run_single(None, make_read_only_role(
        RoleConfig(model_key="m", tools=listed)), goal="x")
    assert "peek" in env.offered and "stamp" not in env.offered | set(env.got)


@pytest.mark.parametrize("write,plan", [(False, False), (True, True)])
def test_a_read_only_chat_turn_with_the_list_omitted(env, write, plan):
    env.role_tools(None)
    env.session.write_enabled = write
    fns = env.fns(plan=plan)
    chat_never = {"cve_lookup"} | {n for n, built in
                                   turn.index_tools_available().items() if not built}
    assert env.offered - EXTRAS - MEDIA - {STATUS.name} == _readers() - chat_never
    set_repo_root(env.session.repo_path)
    assert "DISABLED" in fns["write_file"]({"path": "w.txt", "content": "hi"})[1]


def test_tools_command_with_the_list_omitted(env):
    env.role_tools(None)
    active, gated = env.command("/tools").split("Gated by read-only mode")
    assert "read_file" in active and "write_file" not in active
    assert all(n in gated for n in MUTATION_TOOL_NAMES)


@pytest.mark.parametrize("write", [False, True])
def test_a_model_without_tool_support_is_offered_no_native_tool(env, monkeypatch, write):
    _no_tool_model(monkeypatch)
    env.session.write_enabled = write
    env.fns()
    assert not env.offered & NATIVE


@pytest.mark.parametrize("bash", [False, True])
def test_an_empty_allowlist_holds_with_write_on(env, bash):
    env.role_tools([])
    env.session.write_enabled, env.session.unrestricted_bash = True, bash
    fns = env.fns()
    assert env.offered == EXTRAS | {STATUS.name}
    assert not set(fns) & NATIVE


@pytest.mark.parametrize("tools", [None, [], ["write_file"]])
@pytest.mark.parametrize("plan", [False, True])
def test_a_read_only_chat_turn_offers_no_write_tool(env, tools, plan):
    env.role_tools(tools)
    env.session.write_enabled = plan        # /plan is read-only with /write on
    fns = env.fns(plan=plan)
    assert not env.offered & MUTATION_TOOL_NAMES
    assert "DISABLED" in fns["write_file"]({"path": "x", "content": "x"})[1]


# -- --mcp-only: the surface -------------------------------------------------

@pytest.mark.parametrize("mode,plan,offered", [
    ("off", False, {STATUS.name}),
    ("ask", False, {STATUS.name} | GATED),
    ("all", False, {STATUS.name} | GATED),
    ("all", True, {STATUS.name})])
@pytest.mark.parametrize("native", [["read_file", "write_file", "bash"], None])
def test_only_mcp_tools_are_offered(only, mode, plan, offered, native):
    only.role_tools(native)
    # Fields no command can set here: the surface must not depend on that.
    only.session.write_enabled = only.session.unrestricted_bash = True
    only.session.web_enabled = True
    only.session.mcp_mode = mode
    fns = only.fns(plan=plan)
    assert only.offered == offered
    assert set(fns) == {STATUS.name} | GATED       # gated ones hold stubs when off


def test_ref_tools_ride_along(only, tmp_path):
    folder = tmp_path / "notes"
    folder.mkdir()
    refs.set_refs((str(folder),))
    only.fns()
    assert only.offered == {STATUS.name, "ref_list", "ref_read", "ref_grep"}


def test_a_model_without_tool_support_is_offered_nothing(only, monkeypatch):
    _no_tool_model(monkeypatch)
    assert only.fns() == {} and only.offered == set()
    assert "cannot call tools" in only.prompt
    assert "offers no tools" in mcp_only_summary(only.session,
                                                slots.SlotManager(only.cfg))


@pytest.mark.parametrize("name", sorted(EXTRAS | NATIVE | {"web_fetch"}))
def test_a_luxe_tool_called_by_name_is_unknown(only, name):
    call = dispatch_tool(name, {"host": "example.com", "path": "x"}, only.fns())
    assert call.error == f"Unknown tool: {name}"


def test_approval_is_unchanged(only):
    only.session.mcp_mode = "ask"
    only.answer = "s"
    fns = only.fns()
    fns[RESTART.name]({})
    fns[RESTART.name]({})
    assert len(only.asked) == 1 and only.ran == [RESTART.name] * 2
    only.session.require_mcp_approval(mcptools.ApprovalDemand("ops", "status", "r", 0.0))
    only.answer = "n"
    assert "NOT run" in only.fns()[RESTART.name]({})[1] and len(only.asked) == 2


# -- the prompt --------------------------------------------------------------

@pytest.mark.parametrize("kind", ["plain", "plan", "pinned", "no_project", "no_tools"])
def test_the_prompt_names_no_native_tool(only, monkeypatch, kind):
    s = only.session
    s.planeproxy_present = True
    s.mcp_mode = "all"
    if kind == "pinned":
        s.pinned_slot = "code"
    if kind == "no_project":
        s.project_kind = "none"
    if kind == "no_tools":
        _no_tool_model(monkeypatch)
    only.fns(plan=kind == "plan")
    words = NATIVE | EXTRAS | {"/write", "/bash", "file", "files", "repository", "repo"}
    found = {w for w in words
             if re.search(rf"(?<![\w/]){re.escape(w)}(?!\w)", only.prompt)}
    assert found == set(), only.prompt


def test_plan_hint_and_choices(only, monkeypatch):
    from luxe.agents.prompts import MCP_ONLY_PLAN_HINT
    from luxe.chat import supervisor

    seen = {}

    def choose(choices, default):
        seen["choices"] = choices
        return "d"

    def run_turn(message, plan_mode=False):
        seen["message"] = message
        return SimpleNamespace(crashed=False, interrupted=False, final_text="1. x",
                               result=SimpleNamespace(aborted=False))

    only.session.plan_pending = "restart it"
    sink = SimpleNamespace(print=lambda *a: None, choose=choose)
    supervisor.run_plan(SimpleNamespace(session=only.session), sink, run_turn=run_turn)
    assert seen["choices"] == ("s", "d")
    assert seen["message"].endswith(MCP_ONLY_PLAN_HINT)
    assert not re.search(r"\bfiles?\b|code", MCP_ONLY_PLAN_HINT)


# -- commands and output -----------------------------------------------------

@pytest.mark.parametrize("line", [
    "/write", "/bash", "/web", "/goal do it", "/init", "/gitaudit", "/gaudit",
    "/gitplan", "/gitrefactor", "/compare x"])
def test_commands_that_would_add_native_tools_are_refused(only, line):
    out = only.command(line)
    assert "--mcp-only" in out and "refused" in out
    s = only.session
    assert not (s.write_enabled or s.unrestricted_bash or s.web_enabled or s.goal_active)


@pytest.mark.parametrize("mode", ["off", "ask"])
def test_tools_status_and_banner_list_the_surface(only, mode):
    only.session.mcp_mode = mode
    only.fns()
    listed = only.command("/tools")
    assert "MCP-only session" in listed
    assert not any(re.search(rf"\b{n}\b", listed) for n in NATIVE | EXTRAS | MEDIA)
    active = set(re.findall(r"mcp__\w+", listed.split("switched off")[0]))
    assert active == only.offered
    for text in (only.command("/status"),
                 mcp_only_summary(only.session, slots.SlotManager(only.cfg))):
        assert "MCP-only session" in text
        offers = text.split("offers ")[1].split(" · ")[0]
        assert set(re.findall(r"mcp__\w+", offers)) == only.offered
        assert ("off until /mcp ask" in text) is (mode == "off")


def test_a_normal_session_has_no_mcp_only_text(env):
    assert mcp_only_summary(env.session, slots.SlotManager(env.cfg)) == ""
    assert "MCP-only" not in env.command("/tools") + env.command("/status")
    env.fns()
    assert EXTRAS | {"read_file", STATUS.name} <= env.offered


# -- launch ------------------------------------------------------------------

def test_the_flag_reaches_the_session(tmp_path, monkeypatch):
    result, seen = _launch(tmp_path, monkeypatch, "chat", "--mcp", "ops", "--mcp-only")
    assert result.exit_code == 0, result.output
    session = ChatSession()
    apply_startup_flags(session, seen["flags"])
    assert session.mcp_only is True and session.write_enabled is False
    apply_startup_flags(session, StartupFlags())
    assert session.mcp_only is False


@pytest.mark.parametrize("command,args,says", [
    ("chat", ("--mcp-only",), "--mcp <name>"),
    ("chat", ("--mcp-only", "--mcp", "ops", "--dev"), "--dev"),
    ("chat", ("--mcp-only", "--mcp", "ops", "--web"), "--web"),
    ("code", ("--mcp-only", "--mcp", "ops"), "luxe code")])
def test_flag_usage_errors(tmp_path, monkeypatch, command, args, says):
    result, seen = _launch(tmp_path, monkeypatch, command, *args)
    assert result.exit_code == 2 and says in result.output and seen == {}
    assert "--mcp-only" in result.output and "No such option" not in result.output
