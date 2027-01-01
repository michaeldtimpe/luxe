"""`/research <question>` (chat.sdd "/research"). No network: the web tools are
fakes, and turns go through the real `prepare_turn` with `run_agent` replaced."""

from __future__ import annotations

import pytest

import luxe.web.search
import luxe.web.tools
from luxe.agents import prompts
from luxe.chat import commands, guard, mcptools, refs, research, supervisor, turn
from luxe.config import PipelineConfig
from luxe.roles import MUTATION_TOOL_NAMES
from luxe.tools.base import ToolDef
from tests.test_chat_mcp_only import Turns

WEB = ("web_fetch", "web_search", "web_answer", "web_page")


def _fake_web(calls: list):
    def make(name):
        def fn(args):
            calls.append((name, args))
            return f"{name} ok", None
        return fn

    return lambda **kw: (
        [ToolDef(name=n, description=n, parameters={"type": "object"}) for n in WEB],
        {n: make(n) for n in WEB})


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr("luxe.tools.fs._REPO_ROOT", tmp_path)
    env = Turns(tmp_path, monkeypatch)
    env.calls = []
    monkeypatch.setattr(luxe.web.tools, "web_tools", _fake_web(env.calls))
    monkeypatch.setattr(luxe.web.search, "configured", lambda: True)
    yield env
    mcptools.clear()
    guard.clear()
    refs.set_refs(())


def _research_turn(env, **kw):
    return turn.prepare_turn(
        prompts.research_task("why?"), env.session, turn_slots(env), env.cfg,
        frozenset(), lambda m: "implement", research=True, **kw)


def turn_slots(env):
    from luxe.chat import slots
    return slots.SlotManager(env.cfg)


# -- the command -------------------------------------------------------------

def test_registered_and_in_help(env):
    assert "/research" in commands._handlers()
    assert "/research" in env.command("/help")


def test_refused_with_web_off_and_does_not_turn_it_on(env):
    out = env.command("/research why is the sky blue")
    assert "/web" in out
    assert env.session.web_enabled is False
    assert env.session.research_pending is None


def test_refused_without_a_search_key(env, monkeypatch):
    monkeypatch.setattr(luxe.web.search, "configured", lambda: False)
    env.session.web_enabled = True
    out = env.command("/research why")
    assert "key" in out
    assert env.session.research_pending is None


def test_queues_the_question(env):
    env.session.web_enabled = True
    env.command("/research why is the sky blue")
    assert env.session.research_pending == "why is the sky blue"
    env.command("/clear")
    assert env.session.research_pending is None


def test_bare_command_prints_usage(env):
    assert "Usage: /research" in env.command("/research")


def test_refused_in_mcp_only(env):
    env.session.mcp_only = True
    env.session.web_enabled = True
    assert "--mcp-only" in env.command("/research why")
    assert env.session.research_pending is None


def test_the_runner_sends_one_prefixed_turn(env):
    sent = []

    class Ctl:
        session = env.session
        cfg = env.cfg

    class Sink:
        def print(self, *a, **k):
            pass

    env.session.research_pending = "why?"
    supervisor.run_research(Ctl(), Sink(),
                            run_turn=lambda m, **kw: sent.append((m, kw)))
    assert sent == [(prompts.research_task("why?"), {"research": True})]
    assert env.session.research_pending is None


def test_the_prefix_is_in_prompts():
    text = prompts.research_task("why?")
    assert text.startswith(prompts.RESEARCH_TASK_PREFIX) and text.endswith("why?")
    assert "web_fetch" in text


# -- the turn ----------------------------------------------------------------

def test_no_write_tools_even_with_write_and_bash_on(env):
    env.session.web_enabled = env.session.write_enabled = True
    env.session.unrestricted_bash = True
    prep = _research_turn(env)
    prep.call(lambda tc: None)
    assert not env.offered & MUTATION_TOOL_NAMES
    assert set(WEB) <= env.offered
    assert prep.dev_bash is False
    for name in MUTATION_TOOL_NAMES & set(env.got):
        out, err = env.got[name]({"path": "x", "content": "y", "command": "ls"})
        assert err, name
    assert env.session.write_enabled is True


def test_it_keeps_the_conversational_persona(env):
    env.session.web_enabled = True
    prep = _research_turn(env)
    assert prep.role_cfg.task_prompt_id == "chat_conversational"
    assert prep.slot == "chat"


def test_budget_is_enforced_on_the_turns_web_tools(env):
    env.session.web_enabled = True
    env.cfg = env.cfg.model_copy(update={"research_max_searches": 2,
                                         "research_max_pages": 1})
    prep = _research_turn(env)
    prep.call(lambda tc: None)
    assert env.got["web_search"]({"query": "a"})[1] is None
    assert env.got["web_answer"]({"query": "b"})[1] is None
    assert env.got["web_search"]({"query": "c"})[1]
    assert env.got["web_fetch"]({"url": "u"})[1] is None
    assert env.got["web_page"]({"action": "open", "url": "u"})[1]
    assert [n for n, _ in env.calls] == ["web_search", "web_answer", "web_fetch"]


def test_the_seventh_search_and_ninth_page_are_refused():
    calls: list = []
    _, fns = _fake_web(calls)()
    cfg = PipelineConfig(models={"monolith": "C"}, roles={})
    assert (cfg.research_max_searches, cfg.research_max_pages) == (6, 8)
    got = research.budget_web_fns(fns, max_searches=6, max_pages=8)
    for i in range(6):
        name = "web_search" if i % 2 else "web_answer"
        assert got[name]({"query": str(i)}) == (f"{name} ok", None)
    for name in ("web_search", "web_answer"):
        out, err = got[name]({"query": "seven"})
        assert out == "" and err == prompts.research_budget_spent("search", 6)
    for i in range(8):
        name = "web_fetch" if i % 2 else "web_page"
        args = {"url": str(i), "action": "open"}
        assert got[name](args) == (f"{name} ok", None)
    for name in ("web_fetch", "web_page"):
        out, err = got[name]({"url": "nine", "action": "open"})
        assert out == "" and err == prompts.research_budget_spent("page", 8)
    # The capture command reads a page too (it is offered when configured).
    seen = []
    capped = research.budget_web_fns({"web_capture": lambda a: (seen.append(a), ("ok", None))[1]},
                                     max_searches=1, max_pages=1)
    assert capped["web_capture"]({"url": "u"}) == ("ok", None)
    assert capped["web_capture"]({"url": "v"})[1] == prompts.research_budget_spent("page", 1)
    assert len(seen) == 1
    # Reading, typing in or scrolling the page it has is not a page read ...
    for action in ("read", "type", "scroll"):
        assert got["web_page"]({"action": action})[1] is None
    # ... but a click or a step back can load another page, so it counts.
    for action in ("click", "back"):
        out, err = got["web_page"]({"action": action, "target": "1"})
        assert out == "" and err == prompts.research_budget_spent("page", 8)
    assert len(calls) == 6 + 8 + 3


def test_an_ordinary_turn_is_not_budgeted(env):
    env.session.web_enabled = True
    prep = turn.prepare_turn("hi", env.session, turn_slots(env), env.cfg,
                             frozenset(), lambda m: "review")
    prep.call(lambda tc: None)
    for i in range(20):
        assert env.got["web_search"]({"query": str(i)})[1] is None


# --- both front-ends run the queued question --------------------------------

def test_the_line_repl_and_tui_both_run_research():
    """Each front-end has its own post-command dispatch; both must pick the
    queued question up."""
    import inspect

    from luxe.chat import repl, tui

    assert "ctl.run_research" in inspect.getsource(repl.run_chat_repl)
    assert "controller.run_research" in inspect.getsource(tui.ChatApp._command_body)
