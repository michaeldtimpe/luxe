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


# --- a successful call to a declared mutating extra tool invalidates the seen
# calls (2026-12-30: a chat model queued an import through an MCP server, and
# the status read that verifies it was refused as a repeat of the one before).

STATUS = "mcp__sim__media_title_status"
IMPORT = "mcp__sim__import_queue_item"


def _run_mcp(script, monkeypatch, mutating=(IMPORT,), import_result=("queued", None)):
    ran: list[str] = []
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(loop_mod, "append_event",
                        lambda run_id, kind, **kw: events.append((kind, kw)))

    def tool(name, answer):
        return lambda a: (ran.append(name) or answer())
    backend = _ScriptedBackend(script)
    result = run_agent(
        backend=backend,
        role_cfg=RoleConfig(model_key="t", num_ctx=8192, max_steps=10,
                            max_tokens_per_turn=512, temperature=0.0),
        system_prompt="s", task_prompt="t",
        tool_defs=[_def(STATUS, "app", "title"), _def(IMPORT, "item"),
                   _def("edit_file", "path", "old_string", "new_string")],
        tool_fns={STATUS: tool(STATUS, lambda: (f"imports={ran.count(IMPORT)}", None)),
                  IMPORT: tool(IMPORT, lambda: import_result),
                  "edit_file": tool("edit_file", lambda: ("ok", None))},
        run_id="t", mutating_tools=mutating)
    answers = [m["content"] for m in backend.calls[-1] if m.get("role") == "tool"]
    resets = [kw for kind, kw in events if kind == "dedup_reset_after_mutation"]
    return result, ran, answers, resets


def _status(i):
    return _call(i, STATUS, app="tv", title="x")


def _import(i, item="1"):
    return _call(i, IMPORT, item=item)


def test_a_read_repeated_after_a_mutating_call_runs_again(monkeypatch):
    result, ran, answers, resets = _run_mcp(
        [_status(1), _import(2), _status(3), _import(4, "2"), _status(5)], monkeypatch)
    assert ran == [STATUS, IMPORT, STATUS, IMPORT, STATUS]
    assert answers == ["imports=0", "queued", "imports=1", "queued", "imports=2"]
    assert not result.aborted
    assert [(r["name"], r["keys_dropped"]) for r in resets] == [(IMPORT, 1), (IMPORT, 2)]


def test_the_verifying_read_does_not_count_toward_the_abort(monkeypatch):
    # Before, both later reads were refused: two repeat steps, turn over.
    result, ran, answers, _ = _run_mcp(
        [_status(1), _import(2), _status(3), _status(4)], monkeypatch)
    assert not result.aborted
    assert ran == [STATUS, IMPORT, STATUS]
    assert answers[2] == "imports=1" and answers[3].startswith("You already called")


def test_an_immediate_repeat_of_a_mutating_call_is_still_deduplicated(monkeypatch):
    _, ran, answers, resets = _run_mcp([_import(1), _import(2)], monkeypatch)
    assert ran == [IMPORT] and len(resets) == 1
    assert answers[1].startswith("You already called")


def test_a_mutating_call_keeps_the_file_write_keys(monkeypatch):
    edit = dict(path="a.py", old_string="a", new_string="b")
    _, ran, _, _ = _run_mcp(
        [_call(1, "edit_file", **edit), _import(2), _call(3, "edit_file", **edit)],
        monkeypatch)
    assert ran == ["edit_file", IMPORT]


def test_repeated_reads_with_no_mutation_between_still_abort(monkeypatch):
    result, ran, _, resets = _run_mcp(
        [_import(1), _status(2), _status(3), _status(4), _import(5, "2")], monkeypatch)
    assert ran == [IMPORT, STATUS] and len(resets) == 1
    assert result.aborted and "Stuck in loop" in result.abort_reason


def test_a_mutating_call_that_errors_does_not_invalidate(monkeypatch):
    for err in ("server said no", "NOT run: the user said no"):
        _, ran, answers, resets = _run_mcp(
            [_status(1), _import(2), _status(3)], monkeypatch, import_result=("", err))
        assert ran == [STATUS, IMPORT] and not resets, err
        assert answers[2].startswith("You already called"), err


def test_a_schema_rejected_mutating_call_does_not_invalidate(monkeypatch):
    _, ran, _, resets = _run_mcp([_status(1), _call(2, IMPORT), _status(3)], monkeypatch)
    assert ran == [STATUS] and not resets


def test_a_write_like_name_alone_does_not_invalidate(monkeypatch):
    _, ran, _, resets = _run_mcp(
        [_status(1), _import(2), _status(3)], monkeypatch, mutating=())
    assert ran == [STATUS, IMPORT] and not resets


def test_the_browser_page_is_never_deduplicated():
    """`web_page` acts on a page that changes under it: a second `scroll down`,
    a `read` after a click, a `look` after a scroll are each a new question to
    a new state. Answering "you already called this" left the model unable to
    scroll twice (chat-only tool; never on the benchmark path)."""
    ran: list[str] = []
    backend = _ScriptedBackend([
        _call(1, "web_page", action="scroll"),
        _call(2, "web_page", action="scroll"),
        _call(3, "web_page", action="look"),
        _call(4, "web_page", action="scroll"),
        _call(5, "web_page", action="look"),
    ])
    run_agent(backend=backend,
              role_cfg=RoleConfig(model_key="t", num_ctx=8192, max_steps=10,
                                  max_tokens_per_turn=512, temperature=0.0),
              system_prompt="s", task_prompt="t",
              tool_defs=[_def("web_page", "action")],
              tool_fns={"web_page": lambda a: (ran.append(a["action"]) or "page", None)})
    assert ran == ["scroll", "scroll", "look", "scroll", "look"]
