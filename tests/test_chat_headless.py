"""`chat/headless.py`: one turn as an event stream (headless mode, slice 3).

The turns are real: `run_headless` drives the controller, `prepare_turn` and
the agent loop. Only the model server is a script. No network, HOME is a tmp
dir, and every secret is FAKE.

Regenerate the golden after an intended change:
    LUXE_UPDATE_GOLDEN=1 python -m pytest tests/test_chat_headless.py -k golden
"""

from __future__ import annotations

import base64
import inspect
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from rich.panel import Panel

import luxe.secrets as secrets
from luxe import ephemeral
from luxe.backend import BackendError, ChatResponse, GenerationTiming, ToolCallResponse
from luxe.chat import controller as controller_mod
from luxe.chat import cost as cost_mod
from luxe.chat import headless, mcptools
from luxe.chat import notes as notes_mod
from luxe.chat import slots as slots_mod
from luxe.chat import turn as turn_mod
from luxe.chat.controller import StartupFlags
from luxe.chat.events import EventWriter
from luxe.chat.headless import HeadlessSink, plain_text, run_headless
from luxe.tools.base import ToolDef
from luxe.tools.fs import set_repo_root
from tests.test_chat_frontend_robustness import (  # noqa: F401 — _env is autouse
    FakeBackend,
    _cfg,
    _env,
)
from tests.test_maintain_pipeline import Harness, Pass

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = Path(__file__).parent / "golden" / "headless_stream.jsonl"
SECRET = "abcdef1234567890-fake"
IMAGE = base64.b64encode(b"\x89PNG not a real image " * 8).decode()
PROMPT = "Please check the notes file"
MCP_TOOL = "mcp__relay__run"


class _Script(FakeBackend):
    """`steps`: one entry per model call, each a list of text pieces to stream
    and the tool calls to make, or an exception to raise."""
    steps: list = []
    reasoning: tuple = ()

    def chat(self, messages, on_token=None, **kwargs):
        step = type(self).steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        pieces, calls = step
        for thought in type(self).reasoning:
            self.on_reasoning(thought)
        for piece in pieces:
            on_token(piece)
        return ChatResponse(
            text="".join(pieces),
            tool_calls=[ToolCallResponse(id=f"c{i}", name=n, arguments=a)
                        for i, (n, a) in enumerate(calls)],
            finish_reason="tool_calls" if calls else "stop",
            timing=GenerationTiming(prompt_tokens=100, completion_tokens=10))


@pytest.fixture(autouse=True)
def _world(_env, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(secrets, "SECRETS_PATH", tmp_path / "absent.env")
    for k in [k for k in os.environ if secrets.is_secret_name(k)]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("FAKE_TEST_TOKEN", SECRET)
    secrets.clear_cache()
    monkeypatch.setattr(slots_mod, "Backend", _Script)
    monkeypatch.setattr("luxe.buildinfo.version_string", lambda: "BUILD")
    monkeypatch.setattr(_Script, "steps", [(["fine"], [])])
    monkeypatch.setattr(_Script, "reasoning", ())
    monkeypatch.setattr(controller_mod, "start_session_gc", lambda: None)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "notes.txt").write_text(f"token {SECRET}\nimage {IMAGE}\n")
    set_repo_root(repo)
    mcptools.clear()
    yield
    mcptools.clear()
    secrets.clear_cache()


def _relay(ran: list, *, always_ask=False, result=("ran", None), **extra):
    """One gated MCP tool, as `--mcp` publishes it."""
    tool = ToolDef(name=MCP_TOOL, description="run a command on the relay",
                   parameters={"type": "object", "required": ["command"],
                               "properties": {"command": {"type": "string"}, **extra}})
    mcptools.set_surface(mcptools.MCPSurface(
        gated_defs=[tool], fns={MCP_TOOL: lambda a: ran.append(a) or result},
        always_ask=frozenset([MCP_TOOL] if always_ask else ()),
        status_fn=lambda: [{"name": "relay", "down": False, "down_reason": ""},
                           {"name": "spare", "down": True, "down_reason": "refused"}]))


def _run(tmp_path, *, prompt=PROMPT, mode="stream-json", cfg=None, echo=None, **flags):
    """(exit code, parsed events, raw bytes). Every run checks the contract."""
    out = tmp_path / "stream.jsonl"
    writer = EventWriter(os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC), mode,
                         coalesce_s=3600)
    flags.setdefault("keep_loaded", True)
    try:
        code = run_headless(cfg or _cfg(), str(tmp_path / "repo"), frozenset(),
                            flags=StartupFlags(**flags), prompt=prompt,
                            writer=writer, echo=echo)
    finally:
        writer.close()
    assert writer.dropped == 0, writer.last_error
    raw = out.read_text()
    if mode != "stream-json":
        return code, [], raw
    events = [json.loads(line) for line in raw.splitlines()]
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert [e["type"] for e in events].count("session.result") == 1
    assert events[-1]["type"] == "session.result"
    assert events[-1]["exit_code"] == code
    done = _of(events, "turn.completed")
    assert len(done) <= 1
    for event in done:      # session.result repeats the turn's payload
        shared = {k: v for k, v in event.items() if k not in ("seq", "ts", "type")}
        assert shared.items() <= events[-1].items()
    assert SECRET not in raw and IMAGE[:24] not in raw and PROMPT not in raw
    return code, events, raw


def _of(events, type_):
    return [e for e in events if e["type"] == type_]


def _end(events):
    last = events[-1]
    return last["status"], (last["error"] or {}).get("kind")


# --- the golden stream -------------------------------------------------------

def _normalised(events, tmp_path) -> str:
    """Values that differ per run replaced, one event per line."""
    session_id, seen = events[0]["session_id"], {}
    lines = []
    for event in events:
        # ctx_pressure moves with every prompt or tool-schema edit.
        for key in ("ts", "wall_s", "ctx_pressure"):
            if key in event:
                event[key] = 0
        if "request_id" in event:
            rid = event["request_id"]
            event["request_id"] = seen.setdefault(rid, f"REQUEST-{len(seen) + 1}")
        line = json.dumps(event)
        lines.append(line.replace(str(tmp_path), "TMP").replace(session_id, "SESSION"))
    return "\n".join(lines) + "\n"


def test_golden_stream(tmp_path, monkeypatch):
    ran: list = []
    _relay(ran)
    monkeypatch.setattr(_Script, "steps", [
        (["Let me ", "look."], [("bash", {"command": "cat notes.txt"})]),
        ([], [(MCP_TOOL, {"command": "restart web"})]),
        # The model quotes the secret, split over two tokens.
        (["The token is ", SECRET[:9], SECRET[9:], ". Not restarted."], []),
    ])
    code, events, _ = _run(tmp_path, start_write=True, mcp_approve="ask")
    assert code == 0 and ran == []
    bash = _of(events, "tool.completed")[0]
    assert bash["ok"] and bash["bytes_out"] > len(IMAGE)    # the body did exist
    got = _normalised(events, tmp_path)
    if os.environ.get("LUXE_UPDATE_GOLDEN") == "1":
        GOLDEN.write_text(got)
    assert got.splitlines() == GOLDEN.read_text().splitlines()


# --- approvals ---------------------------------------------------------------

def test_a_refused_approval_still_completes_with_exit_0(tmp_path, monkeypatch):
    monkeypatch.setattr(_Script, "steps", [
        ([], [("bash", {"command": "touch made.txt"})]), (["could not"], [])])
    code, events, _ = _run(tmp_path, dev_mode=True)
    asked, answered = _of(events, "approval.requested"), _of(events, "approval.resolved")
    assert len(asked) == len(answered) == 1
    assert asked[0]["request_id"] == answered[0]["request_id"]
    assert asked[0]["body"] == "touch made.txt"
    assert asked[0]["choices"] == ["once", "turn", "no"]
    assert (answered[0]["decision"], answered[0]["reason"]) == ("refused", "no_channel")
    call = _of(events, "tool.completed")[0]
    assert call["call"] == asked[0]["call"] == 1 and not call["ok"]
    assert "nobody could be asked" in call["error"]
    assert not _of(events, "tool.started")
    assert not (tmp_path / "repo" / "made.txt").exists()
    assert code == 0 and _end(events) == ("completed", None)
    assert events[-1]["approvals_refused"] == 1


def test_calls_are_numbered_over_the_turn(tmp_path, monkeypatch):
    (tmp_path / "repo" / "b.txt").write_text("b")
    monkeypatch.setattr(_Script, "steps", [
        ([], [("read_file", {"path": "b.txt"}), ("bash", {"command": "ls"})]),
        ([], [("bash", {"command": "pwd"})]), (["done"], [])])
    _, events, _ = _run(tmp_path, start_write=True)
    assert [(e["type"], e["call"], e["name"]) for e in events if "call" in e] == [
        ("tool.completed", 1, "read_file"),
        ("tool.started", 2, "bash"), ("tool.completed", 2, "bash"),
        ("tool.started", 3, "bash"), ("tool.completed", 3, "bash")]
    assert events[-1]["tool_calls"] == 3


def test_mcp_all_runs_a_gated_tool_but_never_an_always_ask_one(tmp_path, monkeypatch):
    ran: list = []
    for always in (False, True):
        _relay(ran, always_ask=always)
        monkeypatch.setattr(_Script, "steps", [
            ([], [(MCP_TOOL, {"command": "restart web"})]), (["ok"], [])])
        _, events, _ = _run(tmp_path, mcp_approve="all")
        assert [e["always_asks"] for e in _of(events, "approval.requested")] == (
            [True] if always else [])
        assert events[-1]["approvals_refused"] == int(always)
    assert len(ran) == 1


def test_credential_named_arguments_are_masked(tmp_path, monkeypatch):
    """Refused, so the relay's token is still good when the event goes out."""
    ran: list = []
    _relay(ran, exec_token={"type": "string"}, options={"type": "object"})
    args = {"command": "restart web", "exec_token": "unspent-1",
            "options": {"path": "/srv", "hosts": [{"name": "web", "api_key": "k-2"}]}}
    sent = json.dumps(args)
    monkeypatch.setattr(_Script, "steps", [([], [(MCP_TOOL, args)]), (["ok"], [])])
    _, events, raw = _run(tmp_path, mcp_approve="ask")
    done = _of(events, "tool.completed")[0]
    assert ran == [] and done["ok"] is False
    assert done["args"] == {
        "command": "restart web", "exec_token": "[masked]",
        "options": {"path": "/srv", "hosts": [{"name": "web", "api_key": "[masked]"}]}}
    assert "unspent-1" not in raw
    # The approver still sees the whole request, and the call is not altered.
    assert "k-2" in _of(events, "approval.requested")[0]["body"]
    assert json.dumps(args) == sent


def test_an_mcp_error_body_is_cut(tmp_path, monkeypatch):
    """An MCP tool that reports an error returns its whole body as the error."""
    _relay([], result=("", "disk full " + "body " * 500))
    monkeypatch.setattr(_Script, "steps", [
        ([], [(MCP_TOOL, {"command": "df"})]), (["ok"], [])])
    _, events, _ = _run(tmp_path, mcp_approve="all")
    error = _of(events, "tool.completed")[0]["error"]
    assert error.startswith("disk full") and len(error) <= headless.ERROR_CAP + 1


def test_a_tool_error_is_short_and_redacted_before_the_cut():
    cut_inside = "x" * (headless.ERROR_CAP - 5) + SECRET
    for error in (cut_inside, f"first line\n{'body ' * 500}"):
        short = headless._short_error(error)
        assert len(short) <= headless.ERROR_CAP + 1 and "\n" not in short
        assert SECRET[:5] not in short
    assert headless._short_error(None) is None


# --- how a turn can end ------------------------------------------------------

def test_max_steps_is_a_failed_turn(tmp_path, monkeypatch):
    cfg = _cfg()
    cfg.roles["monolith"].max_steps = 1
    monkeypatch.setattr(_Script, "steps",
                        [(["looking"], [("bash", {"command": "ls"})])] * 1)
    code, events, _ = _run(tmp_path, cfg=cfg, start_write=True)
    assert code == 1 and _end(events) == ("failed", "max_steps")
    assert events[-2]["type"] == "turn.completed"
    assert events[-1]["resumable"] is True


def test_a_backend_error_inside_the_loop_has_its_hint(tmp_path, monkeypatch):
    monkeypatch.setattr(_Script, "steps", [BackendError("upstream 502")])
    monkeypatch.setattr(turn_mod, "recover_backend_failure",
                        lambda slots, text: "try /backend local")
    code, events, _ = _run(tmp_path)
    assert code == 1 and _end(events) == ("failed", "backend_error")
    assert "upstream 502" in events[-1]["error"]["message"]
    assert events[-1]["error"]["hint"] == "try /backend local"


@pytest.mark.parametrize("exc, kind", [(BackendError("no server"), "backend_error"),
                                       (OSError("disk gone"), "crash")])
def test_an_exception_out_of_the_turn(tmp_path, monkeypatch, exc, kind):
    def _raise(*a, **k):
        raise exc
    monkeypatch.setattr(turn_mod, "run_single", _raise)
    monkeypatch.setattr(turn_mod, "recover_backend_failure", lambda slots, text: None)
    code, events, _ = _run(tmp_path)
    assert code == 1 and _end(events) == ("failed", kind)
    assert str(exc) in events[-1]["error"]["message"]


def test_the_spend_cap_refuses_before_dispatch(tmp_path, monkeypatch):
    monkeypatch.setattr(cost_mod, "refusal", lambda session, slots: "spend cap reached")
    code, events, _ = _run(tmp_path)
    assert code == headless.EXIT_REFUSED == 4
    assert _end(events) == ("refused", "spend_cap")
    assert events[-1]["error"]["message"] == "spend cap reached"
    assert not _of(events, "turn.started")
    assert len(_Script.steps) == 1              # the model was not called
    assert events[-1]["resumable"] is False     # and nothing was recorded


def test_an_interrupt_keeps_the_partial_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(_Script, "steps", [
        (["half an answer"], [("bash", {"command": "ls"})]), KeyboardInterrupt()])
    code, events, _ = _run(tmp_path, start_write=True)
    assert code == 130 and _end(events) == ("interrupted", None)
    assert events[-1]["text"] == "half an answer"
    assert (events[-1]["steps"], events[-1]["tool_calls"]) == (2, 1)


def test_a_cancel_during_turn_setup_is_not_lost(tmp_path, monkeypatch):
    real = controller_mod.prepare_turn

    def _prepare(*a, cancel, **k):
        prep = real(*a, cancel=cancel, **k)
        cancel.requested = True
        return prep
    monkeypatch.setattr(controller_mod, "prepare_turn", _prepare)
    code, events, _ = _run(tmp_path)
    assert code == 130 and _end(events) == ("interrupted", None)
    assert not _of(events, "text.delta")


def test_a_reader_that_left_stops_the_turn_with_exit_5(tmp_path):
    r, w = os.pipe()
    os.close(r)
    writer = EventWriter(w, "stream-json")
    try:
        code = run_headless(_cfg(), str(tmp_path / "repo"), frozenset(),
                            flags=StartupFlags(keep_loaded=True), prompt=PROMPT,
                            writer=writer)
    finally:
        writer.close()
    assert code == headless.EXIT_CONSUMER_GONE == 5
    assert len(_Script.steps) == 1              # the model was not called


# --- the session around the turn ---------------------------------------------

def test_a_failed_resume_exits_2_with_a_result(tmp_path):
    code, events, _ = _run(tmp_path, resume_session_id="no-such-session")
    assert code == 2 and _end(events) == ("failed", "bad_resume")
    assert "no-such-session" in events[-1]["error"]["message"]
    assert events[0]["type"] == "session.started" and events[0]["resumed_from"] is None
    assert not _of(events, "turn.completed") and len(_Script.steps) == 1
    assert events[-1]["turn"] is None


def test_the_result_id_resumes_without_replaying_history(tmp_path, monkeypatch):
    monkeypatch.setattr(_Script, "steps", [(["blue heron"], [])])
    _, events, _ = _run(tmp_path)
    first = events[-1]
    assert first["resumable"] is True
    monkeypatch.setattr(_Script, "steps", [(["again"], [])])
    monkeypatch.setattr(notes_mod, "run_session_notes",
                        lambda *a, **k: pytest.fail("notes ran"))
    code, events, raw = _run(tmp_path, prompt="and now",
                             resume_session_id=first["session_id"])
    assert code == 0 and events[0]["resumed_from"] == first["session_id"]
    assert events[0]["session_id"] != first["session_id"]
    assert "blue heron" not in raw


def test_a_startup_crash_still_writes_a_result(tmp_path, monkeypatch):
    def _raise(self):
        raise OSError("disk full")
    monkeypatch.setattr(controller_mod.ChatController, "start", _raise)
    code, events, _ = _run(tmp_path)
    assert code == 1 and _end(events) == ("failed", "crash")
    assert events[-1]["session_id"] is None and events[-1]["resumable"] is False


def test_ephemeral_writes_nothing_under_the_luxe_home(tmp_path, monkeypatch, _env):  # noqa: F811
    monkeypatch.setattr(_Script, "steps", [
        ([], [("bash", {"command": "ls"})]), (["done"], [])])
    ephemeral.enable()
    code, events, _ = _run(tmp_path, start_write=True)
    assert code == 0 and events[0]["ephemeral"] is True
    assert events[-1]["resumable"] is False
    assert not (_env / ".luxe").exists()
    assert not (tmp_path / "repo" / ".luxe").exists()


def test_a_normal_run_does_write_there(tmp_path, _env):  # noqa: F811
    """Keeps the ephemeral test honest."""
    _run(tmp_path)
    assert list((_env / ".luxe").rglob("transcript.jsonl"))


def test_the_turn_updates_the_status(tmp_path, monkeypatch):
    """`outcome_lines` does it for the other front ends."""
    seen: list = []
    real = controller_mod.ChatController.apply_turn_status

    def _apply(self, outcome):
        real(self, outcome)
        seen.append((self.status.has_turn, self.status.session_prompt_tokens))
    monkeypatch.setattr(controller_mod.ChatController, "apply_turn_status", _apply)
    _run(tmp_path)
    assert seen == [(True, 100)]


def test_keep_loaded_decides_the_unload(tmp_path, monkeypatch):
    unloaded: list = []
    monkeypatch.setattr(slots_mod.SlotManager, "unload_all",
                        lambda self: unloaded.append(True) or [])
    _run(tmp_path, keep_loaded=True)
    assert unloaded == []
    monkeypatch.setattr(_Script, "steps", [(["fine"], [])])
    _run(tmp_path, keep_loaded=False)
    assert unloaded == [True]


def test_text_and_json_modes_and_the_echo(tmp_path, monkeypatch):
    lines: list = []
    code, _, raw = _run(tmp_path, mode="text", echo=lines.append)
    assert (code, raw) == (0, "fine\n")
    assert any("Champ" in line for line in lines)       # the model notice
    monkeypatch.setattr(_Script, "steps", [BackendError(f"bad key {SECRET}")])
    lines.clear()
    code, _, raw = _run(tmp_path, mode="json", echo=lines.append)
    assert code == 1 and json.loads(raw)["type"] == "session.result"
    assert any("bad key [REDACTED:FAKE_TEST_TOKEN]" in line for line in lines)


# --- the sink alone ----------------------------------------------------------

def test_reasoning_is_a_count_at_most_once_a_second(tmp_path, monkeypatch):
    monkeypatch.setattr(_Script, "reasoning", ("secret thought",) * 50)
    _, events, raw = _run(tmp_path)
    assert [e["chars"] for e in _of(events, "reasoning.progress")] == [14]
    assert "secret thought" not in raw


def test_choose_discards_and_never_saves():
    sink = HeadlessSink(writer=None)
    assert sink.choose(("s", "e", "b", "d"), "s") == "d"


def test_plain_text():
    assert plain_text("[bold red]hot[/] :smile:") == "hot :smile:"
    assert plain_text("bad [/nope] markup") == "bad [/nope] markup"
    assert plain_text("x " * 200).count("\n") == 0
    panel = plain_text(Panel("inside"))
    assert "inside" in panel and "\x1b" not in panel


def test_the_benchmark_path_does_not_load_the_headless_modules():
    code = ("import sys, luxe.maintain\n"
            "print([m for m in ('luxe.chat.headless', 'luxe.chat.events')"
            " if m in sys.modules])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                         text=True, timeout=120,
                         env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]"


def test_maintain_gives_run_single_no_display_hooks(tmp_path, monkeypatch):
    """Every `on_*` parameter, so a hook added later is covered too."""
    from luxe.agents import single
    hooks = {n for n in inspect.signature(single.run_single).parameters
             if n.startswith("on_")}
    assert {"on_token", "on_tool_event", "on_notice", "on_progress"} <= hooks
    # This module's `_env` moves HOME again, past the ~/.gitconfig conftest
    # writes, and git on Linux does not invent an identity for the commit.
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "luxe-test")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "luxe-test@example.invalid")
    (tmp_path / "maintain").mkdir()
    h = Harness(tmp_path / "maintain", monkeypatch)
    scripted, calls = single.run_single, []

    def spy(backend, role_cfg, **kw):
        calls.append((backend, kw))
        return scripted(backend, role_cfg, **kw)

    monkeypatch.setattr(single, "run_single", spy)
    monkeypatch.setenv("LUXE_STEP_LIMIT_FINISH", "1")
    h.script = [Pass(aborted=True, reason="Max steps reached (30)",
                     writes={"src/calc.py": "half\n"}), Pass()]
    h.run()
    assert [kw["phase"] for _, kw in calls] == ["main", "step_limit_finish"]
    for backend, kw in calls:
        assert {n for n in hooks if kw.get(n) is not None} == set()
        assert getattr(backend, "on_reasoning", None) is None
