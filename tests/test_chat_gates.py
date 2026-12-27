"""The chat gates, checked on what a turn really hands to `run_single`.

Until 2026-12 nothing failed when any of these was broken: over a thousand
chat tests passed with write mode forced on, with plan mode able to write,
and with the web tools always present."""
from __future__ import annotations

import pytest

from luxe.chat import repl
from luxe.chat import slots as slots_mod
from luxe.chat import turn as turn_mod
from luxe.chat.session import ChatSession
from luxe.config import PipelineConfig, RoleConfig
from luxe.roles import MUTATION_TOOL_NAMES

WEB = {"web_fetch", "web_search", "web_answer"}


class _Backend:
    def __init__(self, base_url="", model="", timeout_s=1.0, api_key=""):
        self.base_url, self.model = base_url, model

    def unload_all_loaded(self, *, except_for=None):
        return {}

    def thermal_guard(self, *a, **k):
        return True


@pytest.fixture
def turn(tmp_path, monkeypatch):
    """turn(**session fields, plan=...) -> (tools offered, tool functions)."""
    monkeypatch.setattr(slots_mod, "Backend", _Backend)
    cfg = PipelineConfig(
        models={"monolith": "M"},
        roles={"monolith": RoleConfig(model_key="monolith", tools=[
            "read_file", "write_file", "edit_file", "bash"])})
    got: dict = {}

    def capture(backend, role_cfg, **kw):
        got.update(kw, role=role_cfg)
        raise RuntimeError("captured")
    patched = [m for m in (repl, turn_mod) if hasattr(m, "run_single")]
    assert patched
    for m in patched:
        monkeypatch.setattr(m, "run_single", capture)

    def go(plan=False, **fields):
        got.clear()
        s = ChatSession(repo_path=str(tmp_path))
        for k, v in fields.items():
            assert hasattr(s, k)
            setattr(s, k, v)
        prep = repl.prepare_turn("hello", s, slots_mod.SlotManager(cfg), cfg,
                                 frozenset(), lambda m: "review", plan_mode=plan)
        with pytest.raises(RuntimeError, match="captured"):
            prep.call(lambda *a, **k: None)
        offered = set(got["role"].tools or []) | {d.name for d in got["extra_tool_defs"]}
        return offered, got["extra_tool_fns"]
    return go


def test_a_new_session_cannot_write(turn):
    offered, fns = turn()
    assert "read_file" in offered and not offered & MUTATION_TOOL_NAMES
    for name in ("write_file", "edit_file", "bash"):    # called anyway: refused
        out, err = fns[name]({"path": "x", "content": "x", "old_string": "a",
                              "new_string": "b", "command": "touch x"})
        assert err and "/write" in err


def test_write_mode_can_write(turn):
    assert MUTATION_TOOL_NAMES <= turn(write_enabled=True)[0]


def test_plan_mode_cannot_write_even_with_write_on(turn):
    offered, _ = turn(plan=True, write_enabled=True, unrestricted_bash=True)
    assert not offered & MUTATION_TOOL_NAMES


def test_web_tools_only_when_enabled(turn):
    offered, fns = turn()
    assert not offered & WEB and not set(fns) & WEB
    assert "web_fetch" in turn(web_enabled=True)[0]
