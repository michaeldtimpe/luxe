"""Text-channel tool-call recovery (backend.recover_tool_calls_from_text).

Qwen2.5-Coder models emit tool calls as fenced ```json blocks in `content`
instead of the chat template's native wrapper, so the server reports
`tool_calls: null` and the call arrives as prose. Recovery salvages exactly
that shape — and nothing looser. See the 2026-08-03 bake-off root-cause note
in backend.py.
"""

import json

import httpx
import pytest

from luxe.backend import Backend, ChatResponse, recover_tool_calls_from_text

TOOLS = [
    {"type": "function", "function": {
        "name": "read_file",
        "description": "Read a file",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}}, "required": ["path"]},
    }},
    {"type": "function", "function": {
        "name": "edit_file",
        "description": "Edit a file",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}}, "required": ["path"]},
    }},
]


def test_recovers_fenced_json_block():
    # The exact Qwen2.5-Coder-3B shape observed against llama-server, temp 0.
    text = '```json\n{\n  "name": "read_file",\n  "arguments": {\n    "path": "notes.txt"\n  }\n}\n```'
    calls = recover_tool_calls_from_text(text, TOOLS)
    assert len(calls) == 1
    assert calls[0].name == "read_file"
    assert calls[0].arguments == {"path": "notes.txt"}


def test_recovers_tool_call_tagged_json():
    text = '<tool_call>{"name": "edit_file", "arguments": {"path": "a.py"}}</tool_call>'
    calls = recover_tool_calls_from_text(text, TOOLS)
    assert len(calls) == 1
    assert calls[0].name == "edit_file"


def test_recovers_bare_json():
    text = '{"name": "read_file", "arguments": {"path": "x"}}'
    assert len(recover_tool_calls_from_text(text, TOOLS)) == 1


def test_recovers_json_with_prose_preamble():
    text = 'Sure — I will read the file:\n\n{"name": "read_file", "arguments": {"path": "x"}}'
    assert len(recover_tool_calls_from_text(text, TOOLS)) == 1


def test_string_arguments_parsed():
    text = '{"name": "read_file", "arguments": "{\\"path\\": \\"x\\"}"}'
    calls = recover_tool_calls_from_text(text, TOOLS)
    assert calls[0].arguments == {"path": "x"}


def test_unoffered_tool_not_recovered():
    # A model naming a tool we never offered must not be "recovered" into
    # calling it.
    text = '{"name": "delete_everything", "arguments": {}}'
    assert recover_tool_calls_from_text(text, TOOLS) == []


def test_prose_with_braces_not_recovered():
    text = "In Python, dicts look like {'a': 1} and that is not a tool call."
    assert recover_tool_calls_from_text(text, TOOLS) == []


def test_no_tools_offered_no_recovery():
    text = '{"name": "read_file", "arguments": {"path": "x"}}'
    assert recover_tool_calls_from_text(text, None) == []
    assert recover_tool_calls_from_text(text, []) == []


def test_empty_text_no_recovery():
    assert recover_tool_calls_from_text("", TOOLS) == []


def test_single_call_only():
    # Two calls in prose: only the first is acted on (single-action bias).
    text = ('{"name": "read_file", "arguments": {"path": "a"}}\n'
            '{"name": "edit_file", "arguments": {"path": "a"}}')
    calls = recover_tool_calls_from_text(text, TOOLS)
    assert len(calls) == 1
    assert calls[0].name == "read_file"


def test_braces_inside_strings_do_not_confuse_extractor():
    text = '{"name": "read_file", "arguments": {"path": "we{ird}.txt"}}'
    calls = recover_tool_calls_from_text(text, TOOLS)
    assert calls[0].arguments == {"path": "we{ird}.txt"}


# --- ChatResponse.text_recovery (2026-12-31) --------------------------------
# What the salvage did, in sizes only. The loop turns it into the
# `textfallback_recovered` event; nothing about the response itself changes.

CALL = '{"name": "read_file", "arguments": {"path": "x"}}'
BLOCK = f"<tool_call>{CALL}</tool_call>"
FENCED = f"```json\n{CALL}\n```"


def _chat(stream: bool, message: dict) -> ChatResponse:
    """One reply of the REAL Backend over a stubbed transport."""
    def reply(_request):
        if not stream:
            return httpx.Response(200, json={"choices": [
                {"message": message, "finish_reason": "stop"}]})
        text = message.get("content") or ""
        half = len(text) // 2
        deltas = [{"content": text[:half]}, {"content": text[half:]}]
        if message.get("tool_calls"):
            deltas.append({"tool_calls": [
                {"index": i, **tc}
                for i, tc in enumerate(message["tool_calls"])]})
        chunks = [{"choices": [{"index": 0, "delta": d}]} for d in deltas]
        chunks.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        return httpx.Response(200, content=b"".join(
            b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks))

    backend = Backend(model="m", base_url="http://test")
    backend._client = httpx.Client(transport=httpx.MockTransport(reply),
                                   base_url="http://test")
    kwargs = {"stream": True, "on_token": lambda s: None} if stream else {}
    return backend.chat([{"role": "user", "content": "hi"}], tools=TOOLS,
                        **kwargs)


both_paths = pytest.mark.parametrize("stream", [False, True],
                                     ids=["non-stream", "stream"])


@both_paths
@pytest.mark.parametrize("text,form,outside", [
    (BLOCK, "tag", 0),
    (f"\n <tool_call>\n{CALL}\n</tool_call>\n", "tag", 0),
    (f"The page says: {BLOCK} there.", "tag",
     len("The page says:") + len("there.")),
    (f"```\n{BLOCK}\n```", "tag", 6),
    (FENCED, "fenced_json", 0),
    (f"Example:\n{FENCED}", "fenced_json", len("Example:")),
    (CALL, "bare_json", 0),
    (f"Sure. {CALL}", "bare_json", len("Sure.")),
    (f"<tool_call>{CALL}", "bare_json", len("<tool_call>")),
    (f"{CALL}\n{CALL}", "bare_json", len(CALL)),
])
def test_recovery_is_recorded(stream, text, form, outside):
    resp = _chat(stream, {"content": text})
    assert resp.text_recovery == {"form": form, "calls": 1,
                                  "outside_chars": outside,
                                  "reply_chars": len(text)}
    # The response is otherwise what it was before the record existed.
    assert resp.text == ""
    assert [(c.id, c.name, c.arguments) for c in resp.tool_calls] == [
        ("recovered_call_0", "read_file", {"path": "x"})]


@both_paths
def test_native_call_beside_a_quoted_block_has_no_record(stream):
    resp = _chat(stream, {"content": BLOCK, "tool_calls": [
        {"id": "c0", "function": {"name": "edit_file",
                                  "arguments": '{"path": "a"}'}}]})
    assert resp.text_recovery is None
    assert resp.text == BLOCK
    assert [c.name for c in resp.tool_calls] == ["edit_file"]


@both_paths
@pytest.mark.parametrize("text", [
    "A plain answer.", "", '{"name": "not_offered", "arguments": {}}'])
def test_nothing_recovered_has_no_record(stream, text):
    resp = _chat(stream, {"content": text})
    assert resp.text_recovery is None
    assert resp.text == text and resp.tool_calls == []


def test_the_record_defaults_to_none():
    assert ChatResponse(text="x").text_recovery is None
