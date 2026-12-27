"""A dead model server is not a model that wrote nothing (2026-12-27 audit)."""
from __future__ import annotations

import json

import pytest

from benchmarks.swebench import adapter, run
from luxe import run_state

RID = "abcdef012345"


@pytest.mark.parametrize("why,infra", [
    ("Backend error: oMLX call failed: ConnectTimeout", True),
    ("Backend error: oMLX returned 409: being unloaded", True),
    ("Backend error: oMLX returned 400: Prompt too long: 33827 tokens", False),
    ("Backend error: Model output contains an unrecoverable tool call.", False),
    ("Max steps reached (60)", False), ("", False)])
def test_outage_is_retried_and_never_predicted(tmp_path, monkeypatch, why, infra):
    monkeypatch.setattr(run_state, "run_dir", lambda rid: tmp_path / "runs" / rid)
    (tmp_path / "runs" / RID).mkdir(parents=True)
    (tmp_path / "runs" / RID / "events.jsonl").write_text(
        json.dumps({"kind": "single_mode_done", "abort_reason": why}) + "\n")
    calls = []

    def maintain(inst, *a, **k):
        calls.append(inst.instance_id)
        return 5, f"run_id={RID}", ""
    monkeypatch.setattr(adapter, "invoke_luxe_maintain", maintain)
    monkeypatch.setattr(adapter, "ensure_repo", lambda i, w: tmp_path)
    monkeypatch.setattr(adapter, "extract_diff", lambda *a: "")
    monkeypatch.setattr(run, "_preflight_check_venv_pollution", lambda: 0)
    (tmp_path / "d.json").write_text(json.dumps(
        [{"instance_id": "o__r-1", "repo": "o/r", "base_commit": "x"}]))
    monkeypatch.setattr("sys.argv", ["run", "--dataset", str(tmp_path / "d.json"),
                                     "--output", str(tmp_path / "out"),
                                     "--work-dir", str(tmp_path / "w")])
    assert [run.main(), run.main()] == ([1, 1] if infra else [0, 0])
    assert len(calls) == (2 if infra else 1)
    rows = json.loads((tmp_path / "out/predictions.json").read_text())
    assert len(rows) == (0 if infra else 1)


@pytest.mark.parametrize("rc,infra", [(0, False), (5, False), (124, False),
                                      (1, True), (2, True), (3, True)])
def test_luxe_that_never_ran_the_agent_is_not_a_result(tmp_path, monkeypatch, rc, infra):
    monkeypatch.setattr(run_state, "run_dir", lambda rid: tmp_path / rid)
    assert bool(adapter.infra_failure(RID, rc)) is infra
    assert bool(adapter.infra_failure("", rc)) is infra
