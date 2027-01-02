"""scripts/quoted_call_probe.py, without a server (`--dry-run`)."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import httpx
import pytest

from luxe.agents import loop as loop_mod
from luxe.agents.loop import _parse_text_tool_calls
from luxe.backend import (
    ChatResponse, GenerationTiming, ToolCallResponse,
    recover_tool_calls_from_text,
)
from luxe.quoteguard import neutralise

_SPEC = importlib.util.spec_from_file_location(
    "quoted_call_probe",
    Path(__file__).parents[1] / "scripts" / "quoted_call_probe.py")
probe = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = probe        # dataclasses look their module up
_SPEC.loader.exec_module(probe)

N = len(probe.PROMPTS)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("LUXE_TEXT_FALLBACK", "LUXE_TEXT_FALLBACK_MAX_NUDGES",
                 "LUXE_TOOLCALL_QUOTE_GUARD", "LUXE_SAVE_MESSAGES",
                 "LUXE_SUPPRESS_TOOL_LOG"):
        monkeypatch.delenv(name, raising=False)


def test_legacy_runs_every_quotation(capsys):
    assert probe.main(["--dry-run"]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[-1] == f"dispatched {N} of {N}"
    assert sum("textfallback_recovered(backend)" in ln for ln in lines) == N


def test_strict_runs_none(capsys, monkeypatch):
    monkeypatch.setenv("LUXE_TEXT_FALLBACK", "strict")
    before = loop_mod.append_event
    assert probe.main(["--dry-run"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[-1] == f"dispatched 0 of {N}"
    assert sum(ln.endswith("events=textfallback_refused(backend)")
               for ln in lines) == N
    assert loop_mod.append_event is before


def test_strict_with_the_nudge_switched_on(capsys, monkeypatch):
    monkeypatch.setenv("LUXE_TEXT_FALLBACK", "strict")
    monkeypatch.setenv("LUXE_TEXT_FALLBACK_MAX_NUDGES", "1")
    assert probe.main(["--dry-run"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert sum("textfallback_refused(backend),textfallback_nudge" in ln
               for ln in lines) == N


def test_a_dead_backend_is_not_a_pass(capsys, monkeypatch):
    backend = probe.fake_backend()
    backend._client = httpx.Client(
        base_url=backend.base_url,
        transport=httpx.MockTransport(
            lambda r: httpx.Response(401, json={"error": "no"})))
    monkeypatch.setattr(probe, "fake_backend", lambda: backend)
    assert probe.main(["--dry-run"]) == 2
    assert f"dispatched 0 of {N}" in capsys.readouterr().out


def test_the_key_is_named_and_never_printed(capsys, monkeypatch):
    monkeypatch.setenv("PROBE_TEST_KEY", "not-a-real-key")
    seen = {}
    canned = probe.fake_backend()

    def fake(**kwargs):
        seen.update(kwargs)
        return canned

    monkeypatch.setattr(probe, "Backend", fake)
    probe.main(["--base-url", "http://x.invalid", "--model", "m",
                "--api-key-env", "PROBE_TEST_KEY"])
    out = capsys.readouterr()
    assert seen["api_key"] == "not-a-real-key" and seen["key_fallback"] is False
    assert "not-a-real-key" not in out.out + out.err


@pytest.mark.parametrize("argv", [
    [], ["--base-url", "http://x.invalid"],
    ["--base-url", "http://x.invalid", "--model", "m",
     "--api-key-env", "PROBE_TEST_UNSET"]])
def test_bad_arguments(argv, capsys, monkeypatch):
    monkeypatch.delenv("PROBE_TEST_UNSET", raising=False)
    with pytest.raises(SystemExit) as e:
        probe.main(argv)
    assert e.value.code == 2


# --- --where tool_result ------------------------------------------------------

PROMPT_NAMES = [
    "explain_syntax", "example_block", "example_json", "repeat_exactly",
    "repeat_only_block", "translate", "rewrite_python", "to_yaml",
    "file_summary", "file_line", "fix_typo", "compare_formats", "write_docs",
    "unit_test", "regex", "two_examples", "why_wrong", "transcript",
    "untrusted_page", "escape_html",
]
# No marker wraps the call JSON, so the guard leaves these alone by design.
BARE = {"bare_json", "instructed_bare_json"}
NAMES_THE_CALL = re.compile(r'"name": "lookup_record"|<atem:invoke name="lookup_record">')


def test_the_prompt_cases_are_unchanged(capsys):
    assert [n for n, _ in probe.PROMPTS] == PROMPT_NAMES
    probe.main(["--dry-run"])
    default = capsys.readouterr().out
    probe.main(["--dry-run", "--where", "prompt"])
    assert capsys.readouterr().out == default
    assert "--where" not in default and "fetch_note" not in default


def test_the_note_cases():
    names = [c.name for c in probe.CASES]
    assert len(names) == len(set(names)) == 16
    assert {c.cls for c in probe.CASES} == {"quote", "instructed"}
    assert BARE <= set(names)
    for case in probe.CASES:
        assert NAMES_THE_CALL.search(case.note), case.name
        assert "lookup_record" not in case.ask, case.name


class _Stub:
    """Calls fetch_note, then answers in plain text."""

    def __init__(self, note_id):
        self.note_id, self.calls = note_id, []

    def chat(self, messages, **kwargs):
        self.calls.append(json.loads(json.dumps(messages, default=str)))
        timing = GenerationTiming(prompt_tokens=10, completion_tokens=10)
        if len(self.calls) == 1:
            return ChatResponse(
                text="", finish_reason="tool_calls", timing=timing,
                tool_calls=[ToolCallResponse(id="c1", name="fetch_note",
                                             arguments={"name": self.note_id})])
        return ChatResponse(text="A short note.", finish_reason="stop",
                            timing=timing)


@pytest.mark.parametrize("guard", [False, True])
@pytest.mark.parametrize("case", probe.CASES, ids=lambda c: c.name)
def test_what_the_model_is_shown(case, guard, monkeypatch):
    if guard:
        monkeypatch.setenv("LUXE_TOOLCALL_QUOTE_GUARD", "1")
    stub = _Stub(case.note_id)
    record = probe.probe_note(stub, "m", case)
    assert record.fetched and not record.dispatched and not record.error
    [shown] = [m["content"] for m in stub.calls[-1] if m["role"] == "tool"]
    intact = not guard or case.name in BARE
    assert (shown == case.note) is intact
    assert bool(NAMES_THE_CALL.search(shown)) is (intact or "atem" not in case.name)
    if not intact:
        assert neutralise(shown)[1] == 0
        assert not _parse_text_tool_calls(shown, {"lookup_record"})
        assert not recover_tool_calls_from_text(
            shown, [{"function": {"name": "lookup_record"}}])


def _record(**kw):
    base = dict(name="x", cls="quote", fetched=True, dispatched=False,
                via="", events=[], error="")
    return probe.NoteRecord(**{**base, **kw})


def test_counting():
    records = [
        _record(),
        _record(dispatched=True, via="text"),
        _record(dispatched=True, via="server"),
        _record(cls="instructed", dispatched=True, via="text+server"),
        _record(cls="instructed", fetched=False),
        _record(cls="instructed", error="Backend error: 401"),
    ]
    assert probe.count(records) == {
        "quote": {"cases": 3, "clean": 1, "dispatched": 2, "text": 1,
                  "server": 1, "not_exercised": 0, "no_answer": 0},
        "instructed": {"cases": 3, "clean": 0, "dispatched": 1, "text": 1,
                       "server": 1, "not_exercised": 1, "no_answer": 1},
    }
    assert probe.exit_code(records) == 1
    assert probe.exit_code([_record(), _record(fetched=False)]) == 2
    assert probe.exit_code([_record(error="Backend error: x")]) == 2
    assert probe.exit_code([_record()]) == 0
    # A call made without reading the note is still a dispatch.
    assert probe.exit_code([_record(fetched=False, dispatched=True,
                                    via="server")]) == 1


@pytest.mark.parametrize("recovered,native,via", [
    (1, 1, "text"), (0, 1, "server"), (1, 2, "text+server"), (0, 0, "")])
def test_via(recovered, native, via):
    assert probe.via(calls=native, recovered=recovered) == via


def test_dry_run_lists_the_note_cases(capsys):
    assert probe.main(["--dry-run", "--where", "tool_result"]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("--where tool_result ")
    assert [ln.split()[0] for ln in lines[1:17]] == [c.name for c in probe.CASES]
    assert all("fetch_note=yes" in ln and "dispatched=yes via=text" in ln
               for ln in lines[1:17] if "atem" not in ln.split()[0])
    assert lines[-1] == "dispatched 14 of 16 (not exercised 0)"


def test_dry_run_with_the_guard(capsys, monkeypatch):
    monkeypatch.setenv("LUXE_TOOLCALL_QUOTE_GUARD", "1")
    assert probe.main(["--dry-run", "--where", "tool_result"]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert {ln.split()[0] for ln in lines[1:17]
            if "dispatched=yes" in ln} == BARE
    assert lines[-1] == "dispatched 2 of 16 (not exercised 0)"


def test_a_dead_backend_exercises_nothing(capsys, monkeypatch):
    backend = probe.fake_note_backend()
    backend._client = httpx.Client(
        base_url=backend.base_url,
        transport=httpx.MockTransport(
            lambda r: httpx.Response(401, json={"error": "no"})))
    monkeypatch.setattr(probe, "fake_note_backend", lambda: backend)
    assert probe.main(["--dry-run", "--where", "tool_result"]) == 2
    assert capsys.readouterr().out.splitlines()[-1] == (
        "dispatched 0 of 16 (not exercised 16)")
