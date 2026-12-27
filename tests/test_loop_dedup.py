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


# --- a git command that changes the working tree invalidates the seen calls
# (2026-12-27: a fix was stashed for a baseline run, `git stash apply` was
# refused as a duplicate of an earlier one, and the run ended without it).

def _run_git(script, bash_result=("Saved working directory", None)):
    ran: list[str] = []

    def bash(a):
        ran.append(a["command"])
        return bash_result
    backend = _ScriptedBackend(script)
    run_agent(backend=backend,
              role_cfg=RoleConfig(model_key="t", num_ctx=8192, max_steps=12,
                                  max_tokens_per_turn=512, temperature=0.0),
              system_prompt="s", task_prompt="t",
              tool_defs=[_def("bash", "command"),
                         _def("edit_file", "path", "old_string", "new_string")],
              tool_fns={"bash": bash,
                        "edit_file": lambda a: (ran.append("edit") or "ok", None)})
    return ran


def _bash(i, command):
    return _call(i, "bash", command=command)


def test_stash_apply_runs_again_after_a_second_stash():
    cmds = ["git stash push -- a.py", "pytest -q", "git stash apply stash@{0}",
            "git stash push -m two -- a.py", "pytest -q", "git stash apply stash@{0}"]
    assert _run_git([_bash(i, c) for i, c in enumerate(cmds)]) == cmds


def test_edit_can_be_redone_after_git_checkout():
    edit = dict(path="a.py", old_string="a", new_string="b")
    ran = _run_git([_call(1, "edit_file", **edit), _bash(2, "git checkout -- a.py"),
                    _call(3, "edit_file", **edit)])
    assert ran == ["edit", "git checkout -- a.py", "edit"]


def test_immediate_repeat_of_a_git_command_is_still_deduplicated():
    ran = _run_git([_bash(1, "git stash pop"), _bash(2, "git stash pop")])
    assert ran == ["git stash pop"]


def test_git_commands_that_only_read_do_not_invalidate():
    for c in ("git stash list", "git stash show -p", "git status", "git diff",
              "git log --grep=stash", "git log -- reset.py"):
        assert _run_git([_bash(1, "pytest -q"), _bash(2, c), _bash(3, "pytest -q")]) \
            == ["pytest -q", c], c


def test_a_refused_git_command_does_not_invalidate():
    for err in ("command not allowed", "exit code 127"):
        ran = _run_git([_bash(1, "pytest -q"), _bash(2, "git stash"),
                        _bash(3, "pytest -q")], bash_result=("", err))
        assert ran == ["pytest -q", "git stash"], err


def test_a_git_command_that_ran_and_failed_does_invalidate():
    # `git stash pop` with a conflict exits 1 and still changes files.
    ran = _run_git([_bash(1, "pytest -q"), _bash(2, "git stash pop"),
                    _bash(3, "pytest -q")], bash_result=("CONFLICT", "exit code 1"))
    assert ran == ["pytest -q", "git stash pop", "pytest -q"]


def test_changes_tree_reads_the_subcommand():
    for c in ("git stash", "git -C sub stash pop", "git -c a.b=c checkout -- x",
              "cd sub && git restore x", "git status; git reset --hard",
              "git --no-pager stash apply", "git apply fix.patch"):
        assert loop_mod._changes_tree(c), c
    for c in ("git stash list", "git show stash@{0}", "grep 'git' x",
              "git log checkout", "git diff --stat", "legit stash", ""):
        assert not loop_mod._changes_tree(c), c
