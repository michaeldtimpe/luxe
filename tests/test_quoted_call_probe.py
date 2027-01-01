"""scripts/quoted_call_probe.py, without a server (`--dry-run`)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import httpx
import pytest

from luxe.agents import loop as loop_mod

_SPEC = importlib.util.spec_from_file_location(
    "quoted_call_probe",
    Path(__file__).parents[1] / "scripts" / "quoted_call_probe.py")
probe = importlib.util.module_from_spec(_SPEC)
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
