"""Capture of agent edits in the undo store (undo, slice 3; chat/turn.py).

The turns are real: a `ChatController` drives `prepare_turn` and the agent
loop, with real tools on a real git repo. Only the model server is a script.
"""

from __future__ import annotations

import copy
import json
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from luxe import ephemeral
from luxe.backend import BackendError, ChatResponse, GenerationTiming, ToolCallResponse
from luxe.chat import commands as cmd
from luxe.chat import controller as controller_mod
from luxe.chat import guard, mcptools, undostore
from luxe.chat import slots as slots_mod
from luxe.chat import turn as turn_mod
from luxe.chat.controller import ChatController, StartupFlags, TurnHooks
from luxe.chat.render import ChatCancelled
from luxe.chat.undostore import MemoryUndoStore, UndoStore
from luxe.memory.session import session_dir
from luxe.tools import fs as fs_mod
from luxe.tools.base import ToolDef
from tests._git import git
from tests.test_chat_frontend_robustness import (  # noqa: F401 — _env is autouse
    FakeBackend,
    _cfg,
    _console,
    _env,
)
from tests.test_maintain_pipeline import Harness, Pass

KEEP = "first\nsecond\n"


class _Script(FakeBackend):
    """`steps`: per model call, the tool calls to make (none = the answer) or
    an exception to raise. Keeps a copy of every request."""
    steps: list = []
    requests: list = []

    def chat(self, messages, on_token=None, **kwargs):
        type(self).requests.append(copy.deepcopy(messages))
        step = type(self).steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return ChatResponse(
            text="" if step else "done",
            tool_calls=[ToolCallResponse(id=f"c{i}", name=n, arguments=a)
                        for i, (n, a) in enumerate(step)],
            finish_reason="tool_calls" if step else "stop",
            timing=GenerationTiming(prompt_tokens=100, completion_tokens=10))


class _Sink:
    """The front-end: collects what the user would read."""
    closing = False
    crash_hint = "(session continues)"

    def __init__(self, answer: str = "y", on_tool=None):
        self.said: list[str] = []
        self.asked: list[str] = []
        self.notices: list[str] = []
        self.answer, self.on_tool = answer, on_tool or (lambda tc: None)

    def print(self, *args):
        self.said += [str(a) for a in args]

    def approve(self, request):
        self.asked.append(request.tool)
        return self.answer

    def turn_starting(self): ...
    def turn_prepared(self, prep): ...
    def render_outcome(self, outcome, prep): ...
    def on_tool_start(self, command): ...
    def refused(self, text): self.said.append(text)

    @contextmanager
    def running(self, prep, started_at):
        yield TurnHooks(on_tool=self.on_tool, on_token=lambda d: None,
                        on_notice=self.notices.append)


class _Chat:
    """One session on `repo`; `say` is one user message."""

    def __init__(self, repo: Path, **flags):
        flags.setdefault("dev_mode", True)
        flags.setdefault("approve", "off")
        fs_mod.set_repo_root(repo)
        self.ctl = ChatController.build(
            _cfg(), str(repo), frozenset(), on_status=lambda s: None,
            flags=StartupFlags(keep_loaded=True, **flags), infer_task_type=lambda m: "review")
        self.ctl.start()
        self.session = self.ctl.session
        self.console, self.out = _console()
        self.ctl.command_context(self.console, reader=lambda p: "", on_project=self._attach)
        self.sink = _Sink()

    @staticmethod
    def _attach(target):
        fs_mod.set_repo_root(target)
        return {"root": str(target), "kind": "git", "label": "git repo", "files": 0, "symbols": 0,
                "languages": []}

    def say(self, *steps, text="please do it", sink=None):
        _Script.steps = [*steps, []]
        self.sink = sink or _Sink()
        return self.ctl.contain("turn", self.ctl.run_turn, text, self.sink, sink=self.sink)

    def command(self, line: str) -> str:
        cmd.dispatch(line, self.ctl.ctx)
        return self.out.getvalue()

    @property
    def store(self) -> UndoStore:
        return self.session.undo_store()

    @property
    def folder(self) -> Path:
        return session_dir(self.session.session_id) / "undo"

    def journal(self) -> list[dict]:
        file = self.folder / "journal.jsonl"
        return [json.loads(x) for x in file.read_text().splitlines()] if file.exists() else []

    def undo(self, n: int = 1):
        plan = self.store.plan(n)
        assert plan.ok, plan.refusal
        result = self.store.apply(plan)
        assert result.ok, result.message
        return plan

    def close(self):
        self.ctl.shutdown(self.console, notes=False)


def write(path, content):
    return [("write_file", {"path": path, "content": content})]


def bash(command):
    return [("bash", {"command": command})]


def _make_repo(folder: Path) -> Path:
    folder.mkdir()
    git(folder, "init", "-q")
    (folder / "keep.txt").write_text(KEEP)
    (folder / "gone.txt").write_bytes(b"bin\0ary\r\n")
    git(folder, "add", ".")
    git(folder, "commit", "-q", "-m", "base")
    return folder


@pytest.fixture(autouse=True)
def _world(_env, monkeypatch):  # noqa: F811
    # `_env` moves HOME past the ~/.gitconfig conftest writes.
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "luxe-test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "luxe-test@example.invalid")
    monkeypatch.setattr(slots_mod, "Backend", _Script)
    monkeypatch.setattr(_Script, "steps", [])
    monkeypatch.setattr(_Script, "requests", [])
    monkeypatch.setattr(controller_mod, "start_session_gc", lambda: None)
    monkeypatch.setattr(fs_mod, "_REPO_ROOT", None)
    mcptools.clear()
    guard.clear()
    yield
    mcptools.clear()
    guard.clear()


@pytest.fixture
def repo(tmp_path):
    return _make_repo(tmp_path / "repo")


@pytest.fixture
def start(repo):
    """Opens sessions, and closes them (the debug log is a global handler)."""
    opened = []

    def _start(where=repo, **flags):
        opened.append(_Chat(where, **flags))
        return opened[-1]
    yield _start
    for chat in opened:
        chat.close()


@pytest.fixture
def scans(monkeypatch):
    seen = []
    real = undostore._Shadow.scan
    monkeypatch.setattr(undostore._Shadow, "scan",
                        lambda self, before=None: seen.append(1) or real(self, before))
    return seen


# --- what is captured --------------------------------------------------------

def test_a_write_is_undone_without_any_scan(start, repo, scans):
    chat = start()
    outcome = chat.say(write("keep.txt", "first\nsecond\nthird\n"), text="add  a\nthird line")
    assert "third" in (repo / "keep.txt").read_text()
    [row] = chat.store.turns()
    assert (row.run_id, row.turn, row.files) == (
        outcome.undo.run_id, "add a third line", ["keep.txt"])
    assert row.run_id == chat.session.turns[0].run_id
    assert not scans and not chat.sink.notices
    chat.undo()
    assert (repo / "keep.txt").read_text() == KEEP


def test_an_edit_and_a_new_file_are_undone(start, repo):
    chat = start()
    chat.say([("edit_file", {"path": "keep.txt", "old_string": "second",
                             "new_string": "2nd"}),
              *write("new/deep.md", "hello\n")])
    assert "2nd" in (repo / "keep.txt").read_text() and (repo / "new/deep.md").exists()
    chat.undo()
    assert (repo / "keep.txt").read_text() == KEEP and not (repo / "new").exists()


def test_what_bash_deleted_and_created_is_undone(start, repo, scans):
    chat = start()
    outcome = chat.say(bash("rm gone.txt && echo x > made.txt"))
    assert not (repo / "gone.txt").exists() and (repo / "made.txt").exists()
    assert len(scans) == 2
    assert outcome.undo.bash_runs == 1 and outcome.undo.uncovered == []
    assert not chat.sink.notices
    chat.undo()
    assert (repo / "gone.txt").read_bytes() == b"bin\0ary\r\n"
    assert not (repo / "made.txt").exists()
    assert git(repo, "status", "--porcelain") == ""


def test_a_turn_that_only_reads_leaves_nothing_and_never_scans(start, scans):
    chat = start()
    outcome = chat.say([("read_file", {"path": "keep.txt"})], [("list_dir", {"path": "."})])
    assert outcome.tool_calls == 2
    assert not chat.folder.exists() and not scans
    assert chat.session.undo_stores == {} and chat.session.undo_turns == {}


# --- refusals ----------------------------------------------------------------

@pytest.mark.parametrize("step, tool", [
    (bash("rm gone.txt"), "bash"), (write("keep.txt", "first\nx\n"), "write_file")])
def test_a_guard_refusal_captures_nothing(start, repo, tmp_path, scans, step, tool):
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"rules": [{"pattern": "gone|keep", "why": "decoy"}]}))
    guard.load(str(rules))
    chat = start(approve="all")
    chat.say(step)
    assert "operator's guard" in json.dumps(_Script.requests[-1])
    assert chat.journal() == [] and not chat.folder.exists() and not scans
    assert chat.sink.asked == []        # the guard is outside the approver
    assert chat.session.undo_turns == {}


def test_an_approver_refusal_captures_nothing(start, repo, scans):
    chat = start(approve="all")
    chat.say(bash("rm gone.txt"), sink=_Sink(answer=""))
    assert chat.sink.asked == ["bash"] and (repo / "gone.txt").exists()
    assert chat.journal() == [] and not chat.folder.exists() and not scans
    chat.say(bash("rm gone.txt"))       # the same call, approved
    assert [r["kind"] for r in chat.journal()] == ["step_open", "step_close"]


# --- when things go wrong ----------------------------------------------------

def test_a_tool_that_raises_halfway_is_closed_and_undoable(start, repo, monkeypatch):
    def _half(args):
        (repo / "keep.txt").write_text("half")
        raise OSError("disk trouble")
    monkeypatch.setattr(fs_mod, "make_prose_aware_write_fns", lambda: {"write_file": _half})
    chat = start()
    chat.say(write("keep.txt", "whole"))
    assert "disk trouble" in json.dumps(_Script.requests[-1])
    assert not chat.store.turns()[0].incomplete
    chat.undo()
    assert (repo / "keep.txt").read_text() == KEEP


def test_a_cancelled_command_is_closed_and_undoable(start, repo):
    chat = start()

    def _esc_once_deleted():
        deadline = time.monotonic() + 15
        while (repo / "gone.txt").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        chat.ctl.cancel.requested = True
    thread = threading.Thread(target=_esc_once_deleted)
    thread.start()
    outcome = chat.say(bash("rm gone.txt; sleep 30"))
    thread.join()
    assert outcome.interrupted and not (repo / "gone.txt").exists()
    assert not chat.store.turns()[0].incomplete
    chat.undo()
    assert (repo / "gone.txt").exists()


def test_a_base_exception_out_of_a_tool_still_closes_the_step(start, repo, monkeypatch):
    def _cut(args):
        (repo / "keep.txt").write_text("half")
        raise ChatCancelled()
    monkeypatch.setattr(fs_mod, "make_prose_aware_write_fns", lambda: {"write_file": _cut})
    chat = start()
    assert chat.say(write("keep.txt", "whole")).interrupted
    assert not chat.store.turns()[0].incomplete
    chat.undo()
    assert (repo / "keep.txt").read_text() == KEEP


def test_a_command_is_not_started_after_esc_during_the_scan(start, repo, monkeypatch):
    chat = start()
    real = UndoStore.open_step

    def _esc(self, *a, **k):
        chat.ctl.cancel.requested = True
        return real(self, *a, **k)
    monkeypatch.setattr(UndoStore, "open_step", _esc)
    outcome = chat.say(bash("rm gone.txt"))
    assert outcome.interrupted and (repo / "gone.txt").exists()
    assert outcome.undo.bash_runs == 0
    assert [r["kind"] for r in chat.journal()] == ["step_open", "step_close"]


@pytest.mark.parametrize("contained", [True, False])
def test_a_backend_error_after_a_call_leaves_it_undoable(start, repo, monkeypatch, contained):
    """Inside the loop (an aborted turn), and out of the turn altogether."""
    chat = start()
    if not contained:
        real = turn_mod.run_single

        def _raises(*a, **k):
            result = real(*a, **k)
            raise BackendError(result.abort_reason)
        monkeypatch.setattr(turn_mod, "run_single", _raises)
    outcome = chat.say(write("keep.txt", "first\n"), BackendError("upstream 502"))
    assert (outcome is None) is not contained
    [row] = chat.store.turns()
    assert chat.session.undo_turns[row.run_id].turn == row.turn
    chat.undo()
    assert (repo / "keep.txt").read_text() == KEEP


def test_a_turn_after_a_crashed_one_is_a_row_of_its_own(start, repo, monkeypatch):
    """A turn that raised never enters the history, so its run id is used again."""
    chat = start()
    real = turn_mod.run_single

    def _raises(*a, **k):
        real(*a, **k)
        raise RuntimeError("boom")
    monkeypatch.setattr(turn_mod, "run_single", _raises)
    chat.say(write("keep.txt", "first\n"))
    monkeypatch.setattr(turn_mod, "run_single", real)
    chat.say(write("keep.txt", "first\nlast\n"))
    newest, oldest = chat.store.turns()
    assert newest.run_id == f"{oldest.run_id}~2"
    chat.undo()
    assert (repo / "keep.txt").read_text() == "first\n"


@pytest.mark.parametrize("where", ["open_step", "close_step"])
def test_a_store_that_raises_does_not_touch_the_call(start, repo, monkeypatch, where):
    def _raise(self, *a, **k):
        raise RuntimeError("store bug")
    monkeypatch.setattr(UndoStore, where, _raise)
    chat = start()
    outcome = chat.say(write("new.txt", "x\n"), bash("touch b.txt"))
    assert outcome.tool_calls == 2 and (repo / "new.txt").exists() and (repo / "b.txt").exists()
    assert chat.sink.notices == [
        "undo does not cover a write_file call of this turn: RuntimeError: store bug"]
    assert len(outcome.undo.uncovered) == 2


def test_a_command_over_a_bound_is_named_once_per_turn(start, monkeypatch):
    chat = start()
    chat.store._shadow.bounds = undostore.Bounds(scan_files=1)
    for _ in range(2):
        outcome = chat.say(bash("touch a"), bash("touch b"))
        assert chat.sink.notices == [
            "undo does not cover a bash call of this turn: more than 1 files"]
        assert outcome.undo.notice == chat.sink.notices[0]
        assert outcome.undo.bash_runs == 2 and len(outcome.undo.uncovered) == 2


def test_a_write_outside_the_project_is_the_tools_refusal_only(start, tmp_path, scans):
    chat = start()
    outcome = chat.say(write("../out.txt", "x\n"), write("", "x\n"))
    assert not (tmp_path / "out.txt").exists()
    assert not chat.sink.notices and outcome.undo.uncovered == [] and not scans


# --- what the model sees -----------------------------------------------------

def test_the_requests_are_the_same_without_capture(tmp_path, start, monkeypatch):
    def _requests(where):
        _Script.requests = []
        chat = start(where)
        chat.say([*write("a.md", "x\n"), *bash("rm gone.txt; echo out; ls nowhere")],
                 [("edit_file", {"path": "keep.txt", "old_string": "no such", "new_string": ""})],
                 write("../out.txt", "x\n"))
        return json.dumps(_Script.requests), chat
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()
    captured, chat = _requests(_make_repo(tmp_path / "one" / "repo"))
    assert chat.journal()
    monkeypatch.setattr(turn_mod._UndoCapture, "wrap", lambda self, fns: fns)
    plain, chat = _requests(_make_repo(tmp_path / "two" / "repo"))
    assert not chat.journal()

    def _neutral(text, folder):
        text = text.replace(str(tmp_path / folder), "ROOT")
        return re.sub(r"\b[0-9a-f]{7,40}\b", "HASH", text)
    assert _neutral(captured, "one") == _neutral(plain, "two")


# --- rows --------------------------------------------------------------------

def test_two_turns_are_two_rows(start, repo):
    chat = start()
    chat.say(write("keep.txt", "first\n"), text="one")
    chat.say(write("keep.txt", "first\nthird\n"), bash("touch b.txt"), text="two")
    assert [(r.turn, r.bash_runs) for r in chat.store.turns()] == [("two", 1), ("one", 0)]
    chat.undo(1)
    assert (repo / "keep.txt").read_text() == "first\n"
    chat.undo(1)
    assert (repo / "keep.txt").read_text() == KEEP


def test_each_goal_round_is_a_row(start, repo):
    chat = start()
    s = chat.session
    s.goal, s.goal_active, s.goal_max_rounds = "write the files", True, 2
    _Script.steps = [write("a.md", "a\n"), [], write("b.md", "b\n"), []]
    chat.ctl.run_goal(_Sink())
    assert [(r.turn, r.files) for r in chat.store.turns()] == [
        ("goal round 2: write the files", ["b.md"]),
        ("goal round 1: write the files", ["a.md"])]
    chat.undo()
    assert (repo / "a.md").exists() and not (repo / "b.md").exists()


def test_a_project_switch_keeps_two_histories(start, repo, tmp_path):
    other = _make_repo(tmp_path / "other")
    chat = start()
    chat.say(write("keep.txt", "first\n"))
    first = chat.store
    chat.command(f"/project {other}")
    chat.say(write("keep.txt", "other\n"), bash("rm gone.txt"))
    assert chat.store is not first and chat.store.root == other.resolve()
    assert [len(s.turns()) for s in (first, chat.store)] == [1, 1]
    assert {r["root"] for r in chat.journal() if r["kind"] == "step_open"} == {
        str(repo.resolve()), str(other.resolve())}
    chat.undo()
    assert (other / "gone.txt").exists() and (other / "keep.txt").read_text() == KEEP
    assert (repo / "keep.txt").read_text() == "first\n"
    chat.command(f"/project {repo}")
    assert chat.store is first
    chat.undo()
    assert (repo / "keep.txt").read_text() == KEEP


# --- where not everything is covered -----------------------------------------

def test_an_ephemeral_session_undoes_writes_from_memory(start, repo, _env, scans):  # noqa: F811
    ephemeral.enable()
    chat = start()
    outcome = chat.say(write("keep.txt", "first\n"), bash("touch b.txt"))
    assert isinstance(chat.store, MemoryUndoStore) and not scans
    told = ("undo covers only write_file and edit_file here, not bash: "
            "bash is not covered in an ephemeral session")
    assert chat.sink.notices == [told]
    assert outcome.undo.ephemeral and outcome.undo.bash_runs == 1
    assert [u.path for u in outcome.undo.uncovered] == [None]
    again = chat.say(bash("touch c.txt"))
    assert chat.sink.notices == [] and len(again.undo.uncovered) == 1   # said once
    assert not [p for p in (_env / ".luxe").rglob("*") if "session" in str(p)]
    chat.undo()
    assert (repo / "keep.txt").read_text() == KEEP


def test_ephemeral_on_and_off_drop_the_history_and_say_so(start, repo):
    chat = start()
    chat.say(write("keep.txt", "first\n"))
    assert chat.folder.is_dir()
    assert chat.command("/ephemeral on").count("undo history is gone") == 1
    assert isinstance(chat.store, MemoryUndoStore) and chat.store.turns() == []
    chat.say(write("keep.txt", "first\nthird\n"))
    assert not chat.folder.exists() and len(chat.store.turns()) == 1
    assert chat.command("/ephemeral off").count("undo history is gone") == 2
    assert not isinstance(chat.store, MemoryUndoStore) and chat.store.turns() == []
    chat.say(write("keep.txt", "x\n"))
    assert chat.folder.is_dir()
    chat.undo()
    assert (repo / "keep.txt").read_text() == "first\nthird\n"


def test_ephemeral_on_says_nothing_about_a_history_there_never_was(start):
    chat = start()
    chat.say(bash("ls"))
    assert "undo history" not in chat.command("/ephemeral on")


def test_without_a_project_only_the_write_tools_are_covered(start, tmp_path, scans):
    plain = tmp_path / "plain"
    plain.mkdir()
    chat = start(plain, project_kind="none")
    outcome = chat.say(write("a.md", "x\n"), bash("touch b.txt"))
    assert outcome.undo.kind == "none" and not scans
    assert chat.sink.notices == [
        "undo covers only write_file and edit_file here, not bash: there is no project"]
    chat.undo()
    assert not (plain / "a.md").exists() and (plain / "b.txt").exists()


def test_mcp_calls_that_ran_are_recorded_and_refused_ones_are_not(start):
    tools = [ToolDef(name=n, description="d", parameters={"type": "object", "properties": {}})
             for n in ("mcp__r__run", "mcp__r__look")]
    mcptools.set_surface(mcptools.MCPSurface(
        gated_defs=tools[:1], always_defs=tools[1:],
        fns={t.name: lambda a: ("ok", None) for t in tools}))
    calls = [("mcp__r__run", {}), ("mcp__r__look", {})]
    chat = start(mcp_approve="ask")
    assert chat.say(calls, sink=_Sink(answer="")).undo.mcp_tools == []
    outcome = chat.say(calls)
    assert outcome.undo.mcp_tools == ["mcp__r__run"]
    assert chat.session.undo_turns[outcome.undo.run_id] is outcome.undo
    chat.session.mcp_mode = "off"       # the gated name holds a refusal stub
    assert chat.say(calls).undo.mcp_tools == []
    assert not chat.folder.exists()


# --- never on the maintain path ----------------------------------------------

def test_maintain_gets_the_unwrapped_tools(tmp_path, monkeypatch):
    from luxe.agents import single
    from luxe.tools import shell

    (tmp_path / "maintain").mkdir()
    h = Harness(tmp_path / "maintain", monkeypatch)
    scripted, calls = single.run_single, []

    def _spy(backend, role_cfg, **kw):
        calls.append(kw)
        return scripted(backend, role_cfg, **kw)
    monkeypatch.setattr(single, "run_single", _spy)
    made = []
    monkeypatch.setattr(turn_mod._UndoCapture, "__init__", lambda self, *a, **k: made.append(1))
    h.script = [Pass(writes={"src/calc.py": "x = 1\n"})]
    h.run()
    assert calls and not made
    touched = {"write_file", "edit_file", "bash"}
    assert all(not touched & set(kw.get("extra_tool_fns") or {}) for kw in calls)
    _, fns = single._build_full_tool_surface(frozenset(), None, task_type="implement")
    assert fns["write_file"] is fs_mod.MUTATION_FNS["write_file"]
    assert fns["edit_file"] is fs_mod.MUTATION_FNS["edit_file"]
    assert fns["bash"] is shell.TOOL_FNS["bash"]
