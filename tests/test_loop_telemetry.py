"""Additive tool-call telemetry (2026-08-04 events.jsonl follow-up).

Three failure classes the C1 taxonomy could not measure now emit direct
records: `tool_reject` (reason=schema|unknown_tool) and `textfallback_drop`.
These tests pin two properties: (a) the events fire with the right fields,
and (b) the instrumentation never changes the model-visible conversation
or the loop's control flow — it is telemetry, not a gate.
"""

from __future__ import annotations

import json

import httpx
import pytest

import luxe.agents.loop as loop_mod
from luxe.agents.loop import _parse_text_tool_calls, run_agent
from luxe.backend import Backend, ChatResponse, GenerationTiming, ToolCallResponse
from luxe.config import RoleConfig
from luxe.tools.base import ToolDef


class _ScriptedBackend:
    def __init__(self, scripted):
        self._scripted = list(scripted)
        self.calls = []

    def chat(self, messages, **kwargs):
        self.calls.append([dict(m) for m in messages])
        if not self._scripted:
            return ChatResponse(
                text="done", finish_reason="stop",
                timing=GenerationTiming(prompt_tokens=10, completion_tokens=10))
        return self._scripted.pop(0)


def _role() -> RoleConfig:
    return RoleConfig(model_key="test", num_ctx=4096, max_steps=8,
                      max_tokens_per_turn=2048, temperature=0.0)


def _read_tool() -> ToolDef:
    return ToolDef(
        name="read_file", description="read",
        parameters={"type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"]})


def _tools():
    return {"read_file": lambda args: (f"contents of {args.get('path', '')}", None)}


def _resp(text: str = "", tool_calls=None, **extra) -> ChatResponse:
    return ChatResponse(
        text=text, tool_calls=tool_calls or [],
        finish_reason="tool_calls" if tool_calls else "stop",
        timing=GenerationTiming(prompt_tokens=10, completion_tokens=10),
        **extra)


@pytest.fixture
def events(monkeypatch):
    """Capture append_event calls without writing to the real ~/.luxe."""
    captured: list[tuple[str, dict]] = []

    def _capture(run_id, kind, **fields):
        captured.append((kind, fields))

    monkeypatch.setattr(loop_mod, "append_event", _capture)
    return captured


def _run(backend, run_id):
    return run_agent(backend=backend, role_cfg=_role(), system_prompt="s",
                     task_prompt="t", tool_defs=[_read_tool()],
                     tool_fns=_tools(), run_id=run_id)


class TestParseTextToolCallsDrops:
    def test_known_name_is_returned_and_not_dropped(self):
        drops: list[str] = []
        calls = _parse_text_tool_calls(
            '<tool_call>{"name": "read_file", "arguments": {"path": "x"}}</tool_call>',
            {"read_file"}, drops=drops)
        assert [c.name for c in calls] == ["read_file"]
        assert drops == []

    def test_unknown_name_is_dropped_and_collected(self):
        drops: list[str] = []
        calls = _parse_text_tool_calls(
            '<tool_call>{"name": "made_up", "arguments": {}}</tool_call>',
            {"read_file"}, drops=drops)
        assert calls == []
        assert drops == ["made_up"]

    def test_bare_json_unknown_name_is_collected(self):
        drops: list[str] = []
        calls = _parse_text_tool_calls(
            'I will call {"name": "fake_tool", "arguments": {}} now',
            {"read_file"}, drops=drops)
        assert calls == []
        assert "fake_tool" in drops

    def test_default_signature_behaves_as_before(self):
        calls = _parse_text_tool_calls(
            '<tool_call>{"name": "made_up", "arguments": {}}</tool_call>',
            {"read_file"})
        assert calls == []


BLOCK = '<tool_call>{"name": "read_file", "arguments": {"path": "x"}}</tool_call>'
BARE = '{"name": "read_file", "arguments": {"path": "x"}}'


class TestParseTextToolCallsRecovered:
    """`recovered=` (2026-12-31): how the accepted candidate sat in the reply.
    A call with text around it may be a quotation; one alone rarely is."""

    @pytest.mark.parametrize("text,form,outside", [
        (BLOCK, "tag", 0),
        (f"\n  {BLOCK}\n", "tag", 0),
        (f"The file says: {BLOCK}", "tag", len("The file says:")),
        (f"```\n{BLOCK}\n```", "tag", 6),
        (BARE, "bare_json", 0),
        (f"I will call {BARE} now", "bare_json", len("I will call") + len("now")),
    ])
    def test_form_and_outside_chars(self, text, form, outside):
        recovered: list[dict] = []
        calls = _parse_text_tool_calls(text, {"read_file"}, recovered=recovered)
        assert [c.name for c in calls] == ["read_file"]
        assert recovered == [{"form": form, "outside_chars": outside}]
        # The out-parameter changes nothing about what is returned.
        assert calls == _parse_text_tool_calls(text, {"read_file"})

    def test_unknown_name_is_a_drop_and_not_recovered(self):
        drops: list[str] = []
        recovered: list[dict] = []
        assert _parse_text_tool_calls(
            '<tool_call>{"name": "made_up", "arguments": {}}</tool_call>',
            {"read_file"}, drops=drops, recovered=recovered) == []
        assert drops == ["made_up"]
        assert recovered == []


class TestTextfallbackRecoveredEvents:
    def test_quoted_block_is_recorded_and_still_dispatched(self, events):
        text = f"SENTINEL the page says {BLOCK}"
        backend = _ScriptedBackend([_resp(text=text)])
        result = _run(backend, "tel-recovered")
        recs = [f for k, f in events if k == "textfallback_recovered"]
        assert recs == [{"phase": "main", "step": 0, "name": "read_file",
                         "where": "loop", "form": "tag",
                         "outside_chars": len("SENTINEL the page says"),
                         "reply_chars": len(text)}]
        assert "SENTINEL" not in repr(events)
        # Dispatch and the next request are what they were before the event.
        assert [(c.name, c.arguments, c.result) for c in result.tool_calls] == [
            ("read_file", {"path": "x"}, "contents of x")]
        assert len(backend.calls) == 2
        assistant, tool = backend.calls[1][-2:]
        assert assistant["role"] == "assistant" and assistant["content"] == text
        assert tool == {"role": "tool", "tool_call_id": "call_0",
                        "name": "read_file", "content": "contents of x"}

    def test_recording_does_not_change_the_requests(self, events, monkeypatch):
        logged = _ScriptedBackend([_resp(text=f"quote: {BLOCK}")])
        _run(logged, "tel-a")
        monkeypatch.setenv("LUXE_SUPPRESS_TOOL_LOG", "1")
        silent = _ScriptedBackend([_resp(text=f"quote: {BLOCK}")])
        _run(silent, "tel-b")
        assert logged.calls == silent.calls

    @pytest.mark.parametrize("resp", [
        _resp(text="no call here"),
        _resp(text='<tool_call>{"name": "made_up", "arguments": {}}</tool_call>'),
        _resp(text=BLOCK, tool_calls=[ToolCallResponse(
            id="c", name="read_file", arguments={"path": "y"})]),
    ], ids=["prose", "unknown", "structured"])
    def test_nothing_recovered_means_no_event(self, events, resp):
        _run(_ScriptedBackend([resp]), "tel-none")
        assert [k for k, _ in events if k == "textfallback_recovered"] == []


class TestBackendRecoveryEvents:
    """`Backend.chat` salvages text calls before the loop sees the text."""

    def _real(self, text):
        sent: list[dict] = []

        def reply(request):
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={"choices": [{
                "message": {"content": text if len(sent) == 1 else "done"},
                "finish_reason": "stop"}]})

        backend = Backend(model="m", base_url="http://test")
        backend._client = httpx.Client(transport=httpx.MockTransport(reply),
                                       base_url="http://test")
        return backend, sent

    def test_event_says_backend_and_carries_the_record(self, events):
        text = f"SENTINEL the page says {BLOCK}"
        backend, sent = self._real(text)
        result = _run(backend, "tel-backend")
        recs = [f for k, f in events if k == "textfallback_recovered"]
        assert recs == [{"phase": "main", "step": 0, "name": "read_file",
                         "where": "backend", "form": "tag", "calls": 1,
                         "outside_chars": len("SENTINEL the page says"),
                         "reply_chars": len(text)}]
        assert "SENTINEL" not in repr(events)
        assert [c.name for c in result.tool_calls] == ["read_file"]
        assert len(sent) == 2

    def test_the_record_changes_no_request(self, events):
        """Same structured call with and without the record: same requests."""
        def scripted(record):
            return _ScriptedBackend([_resp(
                tool_calls=[ToolCallResponse(id="recovered_call_0",
                                             name="read_file",
                                             arguments={"path": "x"})],
                text_recovery=record)])
        plain, recorded = scripted(None), scripted(
            {"form": "tag", "calls": 1, "outside_chars": 3, "reply_chars": 9})
        _run(plain, "tel-plain")
        assert [k for k, _ in events if k == "textfallback_recovered"] == []
        _run(recorded, "tel-recorded")
        assert plain.calls == recorded.calls


class TestToolRejectEvents:
    def test_schema_reject_emits_tool_reject(self, events):
        bad = _resp(tool_calls=[
            ToolCallResponse(id="c", name="read_file", arguments={})])
        result = _run(_ScriptedBackend([bad]), "tel-test-1")
        rejects = [f for k, f in events if k == "tool_reject"]
        assert len(rejects) == 1
        assert rejects[0]["reason"] == "schema"
        assert rejects[0]["name"] == "read_file"
        assert "message" in rejects[0]
        # The counter the legacy proxy reads is unchanged.
        assert result.schema_rejects == 1

    def test_unknown_tool_dispatch_emits_tool_reject(self, events):
        bad = _resp(tool_calls=[
            ToolCallResponse(id="c", name="made_up", arguments={})])
        _run(_ScriptedBackend([bad]), "tel-test-2")
        rejects = [f for k, f in events if k == "tool_reject"]
        assert len(rejects) == 1
        assert rejects[0]["reason"] == "unknown_tool"
        assert rejects[0]["name"] == "made_up"
        assert rejects[0]["message"].startswith("Unknown tool")

    def test_happy_path_emits_no_tool_reject(self, events):
        good = _resp(tool_calls=[
            ToolCallResponse(id="c", name="read_file",
                             arguments={"path": "x.py"})])
        _run(_ScriptedBackend([good]), "tel-test-3")
        assert [k for k, _ in events if k == "tool_reject"] == []


class TestTextfallbackDropEvents:
    def test_dropped_candidate_emits_event_and_control_flow_unchanged(self, events):
        prose = _resp(
            text='<tool_call>{"name": "made_up", "arguments": {}}</tool_call>')
        result = _run(_ScriptedBackend([prose]), "tel-test-4")
        drops = [f for k, f in events if k == "textfallback_drop"]
        assert len(drops) == 1
        assert drops[0]["names"] == ["made_up"]
        assert drops[0]["recovered"] is False
        # Control flow unchanged: the loop still ends the run with the
        # prose as final text, exactly as before the instrumentation.
        assert result.final_text.startswith("<tool_call>")

    def test_recovered_call_emits_no_event(self, events):
        prose = _resp(
            text='<tool_call>{"name": "read_file", "arguments": {"path": "x"}}'
                 '</tool_call>')
        _run(_ScriptedBackend([prose]), "tel-test-5")
        assert [k for k, _ in events if k == "textfallback_drop"] == []

    def test_no_run_id_means_no_events_but_same_behavior(self, events):
        prose = _resp(
            text='<tool_call>{"name": "made_up", "arguments": {}}</tool_call>')
        result = run_agent(backend=_ScriptedBackend([prose]), role_cfg=_role(),
                           system_prompt="s", task_prompt="t",
                           tool_defs=[_read_tool()], tool_fns=_tools())
        assert [k for k, _ in events if k == "textfallback_drop"] == []
        assert result.final_text.startswith("<tool_call>")


class TestEmptyAndStepTextRecords(object):
    """`terminal_turn_empty` + `step_texts` (2026-08-17).

    Both exist because a record could not previously answer two questions:
    "did the model actually answer?" and "did it say anything before it
    acted?". Neither touches control flow.
    """

    def _empty(self, reasoning_chars=0):
        return ChatResponse(
            text="", finish_reason="stop", reasoning_chars=reasoning_chars,
            timing=GenerationTiming(prompt_tokens=10, completion_tokens=792))

    def test_a_terminal_empty_turn_is_recorded(self, events, monkeypatch):
        """Ungated: it fires in BOTH arms, and with the retry off it is the
        only trace that the run produced no answer."""
        monkeypatch.setenv("LUXE_EMPTY_TURN_RETRY", "0")
        _run(_ScriptedBackend([self._empty(reasoning_chars=3568)]), "r-empty")
        recs = [f for k, f in events if k == "terminal_turn_empty"]
        assert len(recs) == 1
        assert recs[0]["reasoning_chars"] == 3568
        assert recs[0]["retry_enabled"] is False

    def test_the_retry_fires_its_own_event_before_the_terminal_one(
            self, events, monkeypatch):
        monkeypatch.delenv("LUXE_EMPTY_TURN_RETRY", raising=False)
        backend = _ScriptedBackend([self._empty(), self._empty()])
        _run(backend, "r-empty2")
        assert [f for k, f in events if k == "empty_turn_retry"]
        terminal = [f for k, f in events if k == "terminal_turn_empty"]
        assert terminal and terminal[-1]["retry_enabled"] is True
        assert terminal[-1]["retries_used"] == 1

    def test_an_answered_turn_records_neither(self, events):
        _run(_ScriptedBackend([_resp("here you go")]), "r-ok")
        assert [k for k, _ in events if k == "terminal_turn_empty"] == []
        assert [k for k, _ in events if k == "empty_turn_retry"] == []

    def test_acting_step_prose_is_collected_separately(self, events):
        """The model speaks, then acts, then answers. `final_text` keeps its
        exact meaning; the lead-in lands in `step_texts` for the chat layer."""
        backend = _ScriptedBackend([
            _resp("Let me check the config first.",
                  tool_calls=[ToolCallResponse(id="1", name="read_file",
                                               arguments={"path": "a.py"})]),
            _resp("It sets the flag."),
        ])
        result = _run(backend, "r-steps")
        assert result.step_texts == ["Let me check the config first."]
        assert result.final_text == "It sets the flag."

    def test_a_silent_acting_step_contributes_nothing(self, events):
        backend = _ScriptedBackend([
            _resp("", tool_calls=[ToolCallResponse(id="1", name="read_file",
                                                   arguments={"path": "a.py"})]),
            _resp("done"),
        ])
        assert _run(backend, "r-silent").step_texts == []


class TestNonObjectArguments:
    """Arguments that decode to a non-object (`null`, a list, a double-encoded
    string) used to crash `run_agent` with an uncaught AttributeError from
    `validate_args`. They are now an ordinary schema reject (2026-09 review)."""

    @pytest.mark.parametrize("args", [None, [1], "x", 3])
    def test_non_object_args_are_a_schema_reject_not_a_crash(self, events, args):
        bad = _resp(tool_calls=[
            ToolCallResponse(id="c", name="read_file", arguments=args)])
        backend = _ScriptedBackend([bad])
        result = _run(backend, "tel-nonobj")
        assert not result.aborted
        assert result.schema_rejects == 1
        tool_msgs = [m for m in backend.calls[-1] if m.get("role") == "tool"]
        assert "Arguments must be a JSON object" in tool_msgs[-1]["content"]

    def test_non_object_args_to_unknown_tool_do_not_crash(self, events):
        bad = _resp(tool_calls=[
            ToolCallResponse(id="c", name="made_up", arguments=None)])
        result = _run(_ScriptedBackend([bad]), "tel-nonobj-unknown")
        assert not result.aborted
        assert result.schema_rejects == 1


class TestWallTimeFields:
    def test_tool_call_carries_wall_s(self, events):
        # Not read_file: that one is dedup-exempt, and the repeat is the point.
        call = ToolCallResponse(id="c1", name="lookup", arguments={})
        tool = ToolDef(name="lookup", description="lookup",
                       parameters={"type": "object", "properties": {}})
        run_agent(backend=_ScriptedBackend([_resp(tool_calls=[call]),
                                            _resp(tool_calls=[call])]),
                  role_cfg=_role(), system_prompt="s", task_prompt="t",
                  tool_defs=[tool], tool_fns={"lookup": lambda a: ("ok", None)},
                  run_id="wall-tool")
        records = [f for k, f in events if k == "tool_call"]
        assert [r["duplicate"] for r in records] == [False, True]
        assert isinstance(records[0]["wall_s"], float)
        assert records[0]["wall_s"] >= 0
        assert records[1]["wall_s"] == 0.0

    def test_step_usage_carries_request_s(self, events):
        _run(_ScriptedBackend([]), "wall-request")
        records = [f for k, f in events if k == "step_usage"]
        assert records
        for r in records:
            assert isinstance(r["request_s"], float)
            assert r["request_s"] >= 0

    def test_step_usage_carries_model(self, events):
        backend = _ScriptedBackend([])
        backend.model = "test-model-id"
        _run(backend, "wall-model")
        records = [f for k, f in events if k == "step_usage"]
        assert records
        assert {r["model"] for r in records} == {"test-model-id"}


def test_emit_is_the_only_events_writer_in_the_loop_module():
    """2026-09: every events.jsonl record `run_agent` writes goes through the
    `emit` helper (`_event_emitter`), which owns the `log_calls` gate and the
    leading `phase=` field. A bare `append_event(` or `if log_calls:` block
    creeping back in would bypass both. Scanned over the WHOLE module, not
    just `run_agent`'s own source (2026-10-22): the loop body is split into
    module-level helpers, and a check confined to `run_agent` would let a
    helper escape it."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(loop_mod))
    writers = [
        fn.name for fn in ast.walk(tree)
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                and n.func.id == "append_event"
                for n in ast.walk(fn))
    ]
    # `_event_emitter` (and the `emit` closure inside it) is the one writer.
    assert set(writers) == {"_event_emitter", "emit"}, (
        f"append_event called outside emit(): {writers}")
    reads = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Name) and n.id == "log_calls"
        and isinstance(n.ctx, ast.Load)
    ]
    # Exactly one read is allowed: handing it to _event_emitter.
    assert len(reads) == 1, "log_calls gates something other than emit()"


def test_suppress_tool_log_silences_every_record(monkeypatch, events):
    monkeypatch.setenv("LUXE_SUPPRESS_TOOL_LOG", "1")
    call = _resp(tool_calls=[
        ToolCallResponse(id="c", name="read_file", arguments={"path": "a"})])
    _run(_ScriptedBackend([call, _resp("done")]), "tel-suppressed")
    assert events == []
