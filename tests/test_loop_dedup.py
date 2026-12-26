"""Duplicate-call detection is invalidated by a successful write (2026-09
review): a `grep`/`bash` repeated AFTER an edit must run again, because the
edit changed what it returns. Before, the loop answered "You already called
… the result was provided above" — false, and it blocked re-verification."""

from __future__ import annotations

import luxe.agents.loop as loop_mod
from luxe.agents.loop import run_agent
from luxe.backend import ChatResponse, GenerationTiming, ToolCallResponse
from luxe.config import RoleConfig
from luxe.tools.base import ToolDef


class _ScriptedBackend:
    def __init__(self, scripted):
        self._scripted = list(scripted)
        self.calls = []

    def chat(self, messages, **kwargs):
        self.calls.append([dict(m) for m in messages])
        if not self._scripted:
            return ChatResponse(text="done", finish_reason="stop",
                                timing=GenerationTiming(prompt_tokens=10,
                                                        completion_tokens=10))
        return self._scripted.pop(0)


def _def(name, *props):
    return ToolDef(name=name, description=name, parameters={
        "type": "object",
        "properties": {p: {"type": "string"} for p in props},
        "required": list(props)})


def _call(i, name, **args):
    return ChatResponse(
        text="", finish_reason="tool_calls",
        tool_calls=[ToolCallResponse(id=f"c{i}", name=name, arguments=args)],
        timing=GenerationTiming(prompt_tokens=10, completion_tokens=10))


def _run(script):
    ran: list[str] = []
    fns = {
        "grep": lambda a: (ran.append("grep") or "hits", None),
        "edit_file": lambda a: (ran.append("edit_file") or "ok", None),
    }
    backend = _ScriptedBackend(script)
    run_agent(backend=backend,
              role_cfg=RoleConfig(model_key="t", num_ctx=8192, max_steps=10,
                                  max_tokens_per_turn=512, temperature=0.0),
              system_prompt="s", task_prompt="t",
              tool_defs=[_def("grep", "pattern"),
                         _def("edit_file", "path", "old_string", "new_string")],
              tool_fns=fns)
    return ran, backend


def test_repeat_before_any_write_is_still_deduplicated():
    ran, _ = _run([_call(1, "grep", pattern="x"), _call(2, "grep", pattern="x")])
    assert ran == ["grep"]


def test_repeat_after_a_write_runs_again():
    ran, backend = _run([
        _call(1, "grep", pattern="x"),
        _call(2, "edit_file", path="a.py", old_string="a", new_string="b"),
        _call(3, "grep", pattern="x"),
    ])
    assert ran == ["grep", "edit_file", "grep"]
    tool_msgs = [m["content"] for m in backend.calls[-1] if m.get("role") == "tool"]
    assert not any(c.startswith("You already called") for c in tool_msgs)


def test_identical_write_repeated_is_still_deduplicated():
    edit = dict(path="a.py", old_string="a", new_string="b")
    ran, _ = _run([_call(1, "edit_file", **edit), _call(2, "edit_file", **edit)])
    assert ran == ["edit_file"]


# --- the stuck-loop abort counts a step only when ALL its calls are repeats
# (2026-12-25: a run was ended after two steps of 5 to 6 calls holding one
# repeat each, with four new reads and greps in the last one).

def _step(i, *patterns):
    return ChatResponse(
        text="", finish_reason="tool_calls",
        tool_calls=[ToolCallResponse(id=f"c{i}_{n}", name="grep",
                                     arguments={"pattern": p})
                    for n, p in enumerate(patterns)],
        timing=GenerationTiming(prompt_tokens=10, completion_tokens=10))


def _run_steps(script, monkeypatch):
    ran: list[str] = []
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(loop_mod, "append_event",
                        lambda run_id, kind, **kw: events.append((kind, kw)))
    result = run_agent(
        backend=_ScriptedBackend(script),
        role_cfg=RoleConfig(model_key="t", num_ctx=8192, max_steps=10,
                            max_tokens_per_turn=512, temperature=0.0),
        system_prompt="s", task_prompt="t",
        tool_defs=[_def("grep", "pattern")],
        tool_fns={"grep": lambda a: (ran.append(a["pattern"]) or "hits", None)},
        run_id="t")
    done = [kw for kind, kw in events if kind == "tool_step_done"]
    return result, ran, done


def test_steps_with_one_repeat_among_new_calls_do_not_abort(monkeypatch):
    result, ran, done = _run_steps([
        _step(1, "a"), _step(2, "a", "b"), _step(3, "c", "a"), _step(4, "a", "d")], monkeypatch)
    assert not result.aborted
    assert ran == ["a", "b", "c", "d"]          # repeats stay deduplicated
    assert [d["step_had_repeat"] for d in done] == [False, True, True, True]
    assert [d["consecutive_repeat_steps"] for d in done] == [0, 0, 0, 0]


def test_two_steps_of_only_repeats_still_abort(monkeypatch):
    result, ran, _ = _run_steps([
        _step(1, "a", "b"), _step(2, "a", "b"), _step(3, "b"), _step(4, "c")], monkeypatch)
    assert result.aborted and "Stuck in loop" in result.abort_reason
    assert ran == ["a", "b"]


def test_a_partly_new_step_resets_the_streak(monkeypatch):
    result, ran, done = _run_steps([
        _step(1, "a"), _step(2, "a"), _step(3, "a", "b"), _step(4, "a"), _step(5, "c")], monkeypatch)
    assert not result.aborted
    assert ran == ["a", "b", "c"]
    assert [d["consecutive_repeat_steps"] for d in done] == [0, 1, 0, 1, 0]
