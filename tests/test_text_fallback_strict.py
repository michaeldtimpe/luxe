"""`LUXE_TEXT_FALLBACK=strict`: a call is recovered from a reply's text only when
the reply is nothing but that call.

Without the switch a reply that merely QUOTES a call can be executed: both
recovery sites (`backend.recover_tool_calls_from_text`, the loop's
`_parse_text_tool_calls`) take the first call they find anywhere in the text.
The tables below hold both answers side by side: what legacy does today
(pinned, must not move) and what strict does.
"""

from __future__ import annotations

import json

import httpx
import pytest

import luxe.agents.loop as loop_mod
from luxe.agents import prompts
from luxe.agents.loop import run_agent
from luxe.backend import (
    Backend,
    ChatResponse,
    GenerationTiming,
    ToolCallResponse,
    recover_tool_calls_from_text,
)
from luxe.config import RoleConfig
from luxe.spec import Requirement, Spec
from luxe.tools.base import ToolDef

FLAG = "LUXE_TEXT_FALLBACK"
BOUND = "LUXE_TEXT_FALLBACK_MAX_NUDGES"

CALL = '{"name": "read_file", "arguments": {"path": "x"}}'
OTHER = '{"name": "read_file", "arguments": {"path": "other"}}'
UNKNOWN = '{"name": "not_offered", "arguments": {}}'
BLOCK = f"<tool_call>{CALL}</tool_call>"
FENCED = f"```json\n{CALL}\n```"
STRING_ARGS = '{"name": "read_file", "arguments": "{\\"path\\": \\"x\\"}"}'

X, OTHER_X = {"path": "x"}, {"path": "other"}
YES, NO, REFUSED = "recovered", "nothing", "refused"

# (id, reply, legacy arguments or None, strict verdict)
TABLE = [
    # The whole reply is one call, in every form the parsers accept.
    ("tag", BLOCK, X, YES),
    ("tag_spaced", f"\n <tool_call>\n{CALL}\n</tool_call>\n", X, YES),
    ("tag_in_fence", f"```\n{BLOCK}\n```", X, YES),
    ("tag_without_closer", f"<tool_call>{CALL}", X, YES),
    ("fenced_json", FENCED, X, YES),
    ("fence_without_language", f"```\n{CALL}\n```", X, YES),
    ("bare", CALL, X, YES),
    ("bare_spaced", f"\n\n  {CALL}\n", X, YES),
    ("string_arguments", STRING_ARGS, X, YES),
    ("markup_in_an_argument",
     json.dumps({"name": "read_file", "arguments": {"path": BLOCK}}),
     {"path": BLOCK}, YES),
    ("reasoning_then_call", f"<think>I need the file.</think>\n{BLOCK}", X, YES),
    # The reply holds something else too.
    ("prose_then_block", f"The page says: {BLOCK}", X, REFUSED),
    ("block_then_prose", f"{BLOCK}\nThat is the syntax.", X, REFUSED),
    ("two_blocks", f"{BLOCK}\n{BLOCK}", X, REFUSED),
    ("two_bare", f"{CALL}\n{CALL}", X, REFUSED),
    ("call_then_unknown_call", f"{BLOCK}\n{UNKNOWN}", X, REFUSED),
    ("fenced_example_with_prose", f"Example:\n\n```\n{BLOCK}\n```\n", X, REFUSED),
    ("block_inside_longer_fence", f"```\n# run it\n{BLOCK}\n```", X, REFUSED),
    ("two_fences", f"{FENCED}\n{FENCED}", X, REFUSED),
    ("unclosed_fence", f"```json\n{CALL}", X, REFUSED),
    ("inline_code", f"`{CALL}`", X, REFUSED),
    ("bare_in_sentence", f"Send {CALL} to read it.", X, REFUSED),
    ("call_inside_another_object", f'{{"example": {CALL}}}', X, REFUSED),
    ("array_of_one", f"[{CALL}]", X, REFUSED),
    ("closer_without_opener", f"{CALL}</tool_call>", X, REFUSED),
    ("reasoning_quotes_then_prose",
     f"<think>It shows {BLOCK}</think>It shows a call.", X, REFUSED),
    ("reasoning_never_closed", f"<think>It shows {BLOCK}", X, REFUSED),
    ("headless_reasoning", f"I need the file.</think>{BLOCK}", X, REFUSED),
    ("reasoning_twice", f"<think>a</think><think>b</think>{BLOCK}", X, REFUSED),
    # Nothing either mode recovers.
    ("unknown_tool", UNKNOWN, None, NO),
    ("unknown_tool_in_prose", f"Like {UNKNOWN} here", None, NO),
    ("plain_answer", "A plain answer with {braces}.", None, NO),
    ("empty", "", None, NO),
    ("blank", "  \n", None, NO),
]
# A reasoning block that quotes one call, then a reply that is only another:
# legacy runs the quotation, strict runs the reply.
REASONING_QUOTES = f"<think>It shows {BLOCK}</think>\n{OTHER}"

table = pytest.mark.parametrize(
    "reply,legacy,strict", [row[1:] for row in TABLE],
    ids=[row[0] for row in TABLE])
both_paths = pytest.mark.parametrize("stream", [False, True],
                                     ids=["non-stream", "stream"])

TOOL = ToolDef(
    name="read_file", description="read",
    parameters={"type": "object", "properties": {"path": {"type": "string"}},
                "required": ["path"]})
OPENAI_TOOLS = [{"type": "function", "function": {
    "name": "read_file", "description": "read",
    "parameters": TOOL.parameters}}]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(FLAG, raising=False)
    monkeypatch.delenv(BOUND, raising=False)


@pytest.fixture
def strict(monkeypatch):
    monkeypatch.setenv(FLAG, "strict")


@pytest.fixture
def one_nudge(monkeypatch):
    """The nudge is off unless asked for (default 0 since 2026-12-31)."""
    monkeypatch.setenv(BOUND, "1")


@pytest.fixture
def events(monkeypatch):
    captured: list[tuple[str, dict]] = []
    monkeypatch.setattr(loop_mod, "append_event",
                        lambda run_id, kind, **f: captured.append((kind, f)))
    return captured


def _real(*replies: str, finish: str = "stop"):
    """The real Backend over a stubbed transport, one reply per request (then
    "done"). Serves both paths. Returns (backend, sent request bodies)."""
    sent: list[dict] = []

    def reply(request):
        body = json.loads(request.content)
        sent.append(body)
        n = len(sent) - 1
        text = replies[n] if n < len(replies) else "done"
        end = finish if n < len(replies) else "stop"
        if not body.get("stream"):
            return httpx.Response(200, json={"choices": [
                {"message": {"content": text}, "finish_reason": end}]})
        half = len(text) // 2
        chunks = [{"choices": [{"index": 0, "delta": {"content": part}}]}
                  for part in (text[:half], text[half:])]
        chunks.append({"choices": [{"delta": {}, "finish_reason": end}]})
        return httpx.Response(200, content=b"".join(
            b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks))

    backend = Backend(model="m", base_url="http://test")
    backend._client = httpx.Client(transport=httpx.MockTransport(reply),
                                   base_url="http://test")
    return backend, sent


def _chat(stream: bool, text: str) -> ChatResponse:
    kwargs = {"stream": True, "on_token": lambda s: None} if stream else {}
    return _real(text)[0].chat([{"role": "user", "content": "hi"}],
                               tools=OPENAI_TOOLS, **kwargs)


class _TextOnly:
    """A backend that recovers nothing itself: the loop's own site decides."""

    def __init__(self, *replies: str, finish: str = "stop"):
        self.replies, self.finish = list(replies), finish
        self.calls: list[list[dict]] = []

    def chat(self, messages, **_kwargs):
        self.calls.append([dict(m) for m in messages])
        more = bool(self.replies)
        return ChatResponse(
            text=self.replies.pop(0) if more else "done",
            finish_reason=self.finish if more else "stop",
            timing=GenerationTiming(prompt_tokens=10, completion_tokens=10))


def _run(backend, *, ran: list | None = None, max_steps: int = 8, **kwargs):
    def read(args):
        if ran is not None:
            ran.append(args)
        return f"contents of {args.get('path', '')}", None
    return run_agent(
        backend=backend, system_prompt="s", task_prompt="t",
        role_cfg=RoleConfig(model_key="test", num_ctx=4096,
                            max_steps=max_steps, max_tokens_per_turn=2048,
                            temperature=0.0),
        tool_defs=[TOOL], tool_fns={"read_file": read}, run_id="tfs", **kwargs)


def _of(events, kind):
    return [f for k, f in events if k == kind]


def _nudges(messages):
    return [m for m in messages
            if m.get("_luxe_nudge_type") == "text_fallback_refused"]


# --- the backend site --------------------------------------------------------

@both_paths
@table
def test_backend_legacy_is_todays_behaviour(stream, reply, legacy, strict):
    resp = _chat(stream, reply)
    assert [c.arguments for c in resp.tool_calls] == ([legacy] if legacy else [])
    assert resp.text == ("" if legacy else reply)
    assert bool(resp.text_recovery) is bool(legacy)
    assert getattr(resp, "text_refusal", None) is None


@both_paths
@table
def test_backend_strict(stream, reply, legacy, strict, monkeypatch):
    monkeypatch.setenv(FLAG, "strict")
    resp = _chat(stream, reply)
    if strict == YES:
        assert [c.arguments for c in resp.tool_calls] == [legacy]
        assert resp.text == "" and resp.text_recovery
        assert resp.text_refusal is None
        return
    assert resp.tool_calls == [] and resp.text == reply
    assert resp.text_recovery is None
    if strict == NO:
        assert resp.text_refusal is None
    else:
        assert set(resp.text_refusal) == {
            "name", "form", "calls", "outside_chars", "reply_chars"}
        assert resp.text_refusal["name"] == "read_file"
        assert resp.text_refusal["reply_chars"] == len(reply)


@both_paths
def test_backend_reasoning_that_quotes_a_call(stream, monkeypatch):
    assert _chat(stream, REASONING_QUOTES).tool_calls[0].arguments == X
    monkeypatch.setenv(FLAG, "strict")
    resp = _chat(stream, REASONING_QUOTES)
    assert [c.arguments for c in resp.tool_calls] == [OTHER_X]
    assert resp.text_refusal is None


@pytest.mark.parametrize("value", ["", "1", "Strict", "STRICT", " strict", "on"])
def test_only_the_exact_word_enables_it(value, monkeypatch):
    monkeypatch.setenv(FLAG, value)
    assert _chat(False, f"See {BLOCK}").tool_calls


def test_a_direct_caller_chooses_the_mode_without_the_environment(strict):
    """The function is pure: the mode is an argument, legacy by default."""
    text = f"See {BLOCK}"
    assert len(recover_tool_calls_from_text(text, OPENAI_TOOLS)) == 1
    refusal: dict = {}
    assert recover_tool_calls_from_text(text, OPENAI_TOOLS, strict=True,
                                        refusal=refusal) == []
    assert refusal == {"name": "read_file", "form": "tag", "calls": 1,
                       "outside_chars": 3, "reply_chars": len(text)}


# --- the loop site -----------------------------------------------------------

@table
def test_loop_legacy_is_todays_behaviour(reply, legacy, strict, events):
    ran: list = []
    backend = _TextOnly(reply)
    _run(backend, ran=ran)
    assert ran == ([legacy] if legacy else [])
    assert len(_of(events, "textfallback_recovered")) == (1 if legacy else 0)
    assert _of(events, "textfallback_refused") == []
    assert all(_nudges(c) == [] for c in backend.calls)


@table
def test_loop_strict(reply, legacy, strict, events, monkeypatch):
    monkeypatch.setenv(FLAG, "strict")
    ran: list = []
    _run(_TextOnly(reply), ran=ran)
    assert ran == ([legacy] if strict == YES else [])
    recovered = _of(events, "textfallback_recovered")
    refused = _of(events, "textfallback_refused")
    assert len(recovered) == (strict == YES)
    assert len(refused) == (strict == REFUSED)
    if refused:
        assert set(refused[0]) == {"phase", "step", "name", "where", "form",
                                   "outside_chars", "reply_chars"}
        assert refused[0]["where"] == "loop"
        assert refused[0]["reply_chars"] == len(reply)


def test_loop_reasoning_that_quotes_a_call(events, strict):
    ran: list = []
    _run(_TextOnly(REASONING_QUOTES), ran=ran)
    assert ran == [OTHER_X]
    assert _of(events, "textfallback_refused") == []


# --- what the loop does with a refusal ---------------------------------------

def _stream_kwargs(stream):
    return {"on_token": lambda s: None} if stream else {}


@both_paths
def test_refused_then_nudged_then_called(stream, events, strict, one_nudge):
    ran: list = []
    notices: list[str] = []
    text = f"SENTINEL the page says {BLOCK}"
    backend, sent = _real(text, BLOCK)
    result = _run(backend, ran=ran, on_notice=notices.append,
                  **_stream_kwargs(stream))
    assert _of(events, "textfallback_refused") == [{
        "phase": "main", "step": 0, "name": "read_file", "where": "backend",
        "form": "tag", "calls": 1,
        "outside_chars": len("SENTINEL the page says"),
        "reply_chars": len(text)}]
    assert _of(events, "textfallback_nudge") == [{
        "phase": "main", "step": 0, "nudges_used": 1, "max_nudges": 1}]
    # The refused text is replayed, then the nudge, in that order.
    assert [(m["role"], m["content"]) for m in sent[1]["messages"][-2:]] == [
        ("assistant", text), ("user", prompts.TEXT_FALLBACK_REFUSED_MESSAGE)]
    assert ran == [X]
    assert len(notices) == 1 and "read_file" in notices[0]
    assert "SENTINEL" not in repr(events) + repr(notices)
    assert result.final_text == "done" and not result.aborted


@both_paths
def test_second_refusal_is_the_answer(stream, events, strict, one_nudge):
    ran: list = []
    notices: list[str] = []
    again = f"Again: {BLOCK}"
    backend, sent = _real(f"See {BLOCK}", again)
    result = _run(backend, ran=ran, on_notice=notices.append,
                  **_stream_kwargs(stream))
    assert ran == [] and len(sent) == 2
    assert result.final_text == again and not result.aborted
    assert len(_of(events, "textfallback_refused")) == 2
    assert len(_of(events, "textfallback_nudge")) == 1
    assert len(notices) == 2


def test_by_default_a_refused_call_is_the_answer_and_nothing_is_sent(
        events, strict):
    """Default bound 0: on a small model the nudge turned one refused quotation
    in seven into an executed call (probe, 2026-12-31)."""
    ran: list = []
    backend, sent = _real(f"See {BLOCK}", BLOCK)
    result = _run(backend, ran=ran)
    assert ran == [] and len(sent) == 1
    assert result.final_text == f"See {BLOCK}" and not result.aborted
    assert len(_of(events, "textfallback_refused")) == 1
    assert _of(events, "textfallback_nudge") == []


@pytest.mark.parametrize("bound,requests", [
    ("0", 1), ("1", 2), ("3", 4), ("lots", 1), ("-1", 1), ("", 1)])
def test_the_bound(bound, requests, events, strict, monkeypatch):
    monkeypatch.setenv(BOUND, bound)
    backend, sent = _real(*[f"See {BLOCK}"] * 6)
    result = _run(backend)
    assert len(sent) == requests
    assert len(_of(events, "textfallback_refused")) == requests
    assert result.final_text == f"See {BLOCK}"


def test_flag_unset_says_and_sends_nothing(events):
    notices: list[str] = []
    backend, sent = _real(f"See {BLOCK}")
    _run(backend, on_notice=notices.append)
    assert notices == []
    kinds = {k for k, _ in events}
    assert not kinds & {"textfallback_refused", "textfallback_nudge"}
    assert prompts.TEXT_FALLBACK_REFUSED_MESSAGE not in json.dumps(sent)


@pytest.mark.parametrize("replies", [
    ("A plain answer.",), (BLOCK, "ok"), (UNKNOWN,), ("", "ok")])
def test_requests_are_identical_when_nothing_is_refused(
        replies, events, monkeypatch):
    plain, sent_plain = _real(*replies)
    _run(plain)
    monkeypatch.setenv(FLAG, "strict")
    strict_backend, sent_strict = _real(*replies)
    _run(strict_backend)
    assert sent_plain == sent_strict


def test_a_native_call_beside_a_quoted_block_is_untouched(events, strict):
    native = ChatResponse(
        text=f"Reading. {BLOCK}", finish_reason="tool_calls",
        tool_calls=[ToolCallResponse(id="c", name="read_file",
                                     arguments={"path": "native"})],
        timing=GenerationTiming())
    backend = _TextOnly()
    first = [native]
    fallback = backend.chat
    backend.chat = lambda m, **k: first.pop() if first else fallback(m, **k)
    ran: list = []
    _run(backend, ran=ran)
    assert ran == [{"path": "native"}]
    assert _of(events, "textfallback_refused") == []


# --- interplay ---------------------------------------------------------------

def test_a_cut_off_reply_belongs_to_the_truncated_turn_retry(events, strict):
    """finish_reason=length: refused and recorded, but the truncated-turn
    gate answers it; the refusal nudge is not spent and not added."""
    backend, sent = _real(f"See {BLOCK}", finish="length")
    _run(backend)
    assert len(_of(events, "textfallback_refused")) == 1
    assert len(_of(events, "truncated_turn_retry")) == 1
    assert _of(events, "textfallback_nudge") == []
    assert sent[1]["messages"][-1]["content"] != (
        prompts.TEXT_FALLBACK_REFUSED_MESSAGE)


def test_a_cut_off_reply_is_not_nudged_when_that_gate_is_off(
        events, strict, monkeypatch):
    monkeypatch.setenv("LUXE_TRUNCATED_TURN_RETRY", "0")
    backend, sent = _real(f"See {BLOCK}", finish="length")
    _run(backend)
    assert len(sent) == 1
    assert _of(events, "textfallback_nudge") == []


def test_no_nudge_on_the_last_step(events, strict):
    """Nudging with no step left would turn an answer into a max-steps abort."""
    backend, sent = _real(f"See {BLOCK}")
    result = _run(backend, max_steps=1)
    assert len(sent) == 1 and not result.aborted
    assert result.final_text == f"See {BLOCK}"
    assert len(_of(events, "textfallback_refused")) == 1


def test_no_nudge_when_the_spec_wants_zero_calls(events, strict):
    """The nudge offers "reply with only the call": wrong where none may run."""
    spec = Spec(goal="g", requirements=[Requirement(
        id="R1", must="decline", done_when="no tool call",
        kind="expects_zero_calls")])
    backend, sent = _real(f"See {BLOCK}")
    _run(backend, spec=spec)
    assert len(_of(events, "textfallback_refused")) == 1
    assert _of(events, "textfallback_nudge") == []
    assert prompts.TEXT_FALLBACK_REFUSED_MESSAGE not in json.dumps(sent)


def test_refusal_and_drop_are_separate_records(events, strict):
    """An unknown name next to a refused call: one drop, one refusal."""
    unknown = f"<tool_call>{UNKNOWN}</tool_call>"
    _run(_TextOnly(f"{unknown} or {BLOCK}"))
    drops = _of(events, "textfallback_drop")
    assert [(d["names"], d["recovered"]) for d in drops] == [
        (["not_offered"], False)]
    assert len(_of(events, "textfallback_refused")) == 1


def test_a_backend_refusal_is_not_parsed_again(events, strict):
    """The loop's site must neither recover nor record a second time."""
    unknown = f"<tool_call>{UNKNOWN}</tool_call>"
    backend, _ = _real(f"{unknown} or {BLOCK}")
    _run(backend)
    assert len(_of(events, "textfallback_refused")) == 1
    assert _of(events, "textfallback_drop") == []
    assert _of(events, "textfallback_recovered") == []


def test_refused_calls_never_reach_dispatch(events, strict, monkeypatch):
    """Redaction, egress refusal and the quote guard live in `_dispatch_one`:
    a refused call does not get that far, a recovered one goes through it."""
    seen: list[str] = []
    real = loop_mod._dispatch_one
    monkeypatch.setattr(
        loop_mod, "_dispatch_one",
        lambda run, st, result, tc, *a, **k: (
            seen.append(tc.name), real(run, st, result, tc, *a, **k))[1])
    _run(_real(f"See {BLOCK}")[0])
    assert seen == []
    _run(_real(BLOCK)[0])
    assert seen == ["read_file"]


def test_the_quote_guard_still_covers_a_recovered_calls_result(
        events, strict, monkeypatch):
    monkeypatch.setenv("LUXE_TOOLCALL_QUOTE_GUARD", "1")
    backend, sent = _real(json.dumps(
        {"name": "read_file", "arguments": {"path": BLOCK}}))
    _run(backend)
    tool_msgs = [m for m in sent[1]["messages"]
                 if m["role"] != "assistant" and "contents of" in
                 str(m.get("content"))]
    assert tool_msgs and "<tool_call>" not in tool_msgs[0]["content"]


def test_the_nudge_carries_the_compaction_marker(events, strict, one_nudge):
    backend = _TextOnly(f"See {BLOCK}")
    _run(backend)
    assert len(_nudges(backend.calls[1])) == 1


# --- the golden request ------------------------------------------------------

@pytest.mark.parametrize("value", [None, "strict"])
def test_golden_request_does_not_move(value, tmp_path, monkeypatch):
    """`test_golden_request` with the switch exported: same bytes."""
    from tests import test_golden_request as golden
    monkeypatch.setattr(golden, "_GATED_ENV",
                        [n for n in golden._GATED_ENV if n != FLAG])
    if value:
        monkeypatch.setenv(FLAG, value)
    body = golden._capture_request_body(tmp_path, monkeypatch)
    assert body == json.loads(golden.REQUEST_GOLDEN.read_text())
