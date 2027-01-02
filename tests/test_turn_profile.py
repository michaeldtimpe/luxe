"""`scripts/turn_profile.py` on synthetic event trees."""

from __future__ import annotations

import builtins
import importlib.util
import json
import os
import time
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "turn_profile",
    Path(__file__).resolve().parent.parent / "scripts" / "turn_profile.py")
tp = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(tp)

T0 = 1_000_000.0


def _usage(ts, step, phase="chat", **extra):
    return {"kind": "step_usage", "ts": T0 + ts, "run_id": "r", "phase": phase,
            "step": step, "prompt_tokens": 1000 + step * 500,
            "cached_tokens": 800, "completion_tokens": 100, "prefill_s": 2.0,
            "decode_s": 4.0, "reasoning_chars": 10, **extra}


def _call(ts, step, phase="chat", **extra):
    return {"kind": "tool_call", "ts": T0 + ts, "run_id": "r", "phase": phase,
            "step": step, "name": "grep", **extra}


def _write(home: Path, run_id: str, records: list, tail: str = "") -> Path:
    d = home / "runs" / run_id
    d.mkdir(parents=True)
    p = d / "events.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in records) + tail)
    return p


def _collect(home: Path, **kw):
    return tp.collect(str(home), kw.pop("roots", []), **kw)


def _old_run():
    return [_usage(6, 0), _call(7, 0), _usage(20, 1)]


def _new_run():
    return [_usage(6, 0, request_s=6.5), _call(8, 0, wall_s=1.5),
            _usage(20, 1, request_s=7.0)]


def test_old_records_print_not_recorded(tmp_path):
    _write(tmp_path, "a", _old_run())
    data = _collect(tmp_path)
    (row,) = data["rows"]
    # The first request (6 s) precedes the first record.
    assert (row["wall_s"], row["model_s"], row["gap_s"]) == (20.0, 12.0, 8.0)
    assert row["tool_s"] is row["other_s"] is row["request_overhead_s"] is None
    assert row["first_prompt_tokens"] == 1000
    assert row["cached_share"] == pytest.approx(1600 / 2500)
    assert row["prefill_tok_s"] == pytest.approx(900 / 4)
    assert row["model"] == tp.NO_MODEL
    text = tp.render(data, "x")
    assert "| tool s | not recorded |" in text
    assert "| request overhead s | not recorded |" in text
    assert "Tool time recorded for 0/1 runs" in text


def test_new_records_split_adds_up(tmp_path):
    _write(tmp_path, "a", _new_run())
    (row,) = _collect(tmp_path)["rows"]
    assert row["wall_s"] == pytest.approx(20.5)
    assert row["tool_s"] + row["other_s"] == pytest.approx(row["gap_s"])
    assert row["tool_s"] == 1.5
    assert row["request_overhead_s"] == pytest.approx(1.5)
    assert row["tool_time"] == {"grep": 1.5}


def test_no_backend_timing_is_not_zero_model_time(tmp_path):
    _write(tmp_path, "a", [_usage(6, 0, prefill_s=0.0, decode_s=0.0)])
    (row,) = _collect(tmp_path)["rows"]
    assert row["model_s"] is row["gap_s"] is None
    # Wall is then the timestamps alone, and flagged as short.
    assert row["wall_s"] == 0.0 and not row["wall_has_first_request"]
    assert "in 1 of 1 runs; their wall is a lower bound" in tp.render(
        _collect(tmp_path), "x")


def test_bad_lines_are_counted(tmp_path):
    good = json.dumps(_usage(6, 0))
    p = _write(tmp_path, "a", [], tail=good + "\nnot json\n" + good[:20])
    assert p.exists()
    data = _collect(tmp_path)
    assert len(data["rows"]) == 1
    assert data["skipped"]["undecodable lines"] == 1
    assert data["skipped"]["truncated last lines"] == 1
    assert "undecodable lines 1, truncated last lines 1" in tp.render(data, "x")


def test_empty_and_usage_free_runs_are_left_out(tmp_path):
    _write(tmp_path, "empty", [])
    _write(tmp_path, "tools-only", [_call(1, 0)])
    data = _collect(tmp_path)
    assert data["rows"] == []
    assert sum(data["no_usage"].values()) == 2


def test_days_filters_on_mtime(tmp_path):
    old = _write(tmp_path, "old", _old_run())
    _write(tmp_path, "new", _old_run())
    then = time.time() - 10 * 86400
    os.utime(old, (then, then))
    assert len(_collect(tmp_path, days=5)["rows"]) == 1
    assert len(_collect(tmp_path)["rows"]) == 2


def test_loops_in_one_file_and_phase_filter(tmp_path):
    records = [
        _usage(6, 0, "main"), _usage(16, 1, "main"),
        _usage(506, 0, "main"),                  # the id used again
        _usage(606, 0, "reprompt"),
        {"kind": "pr_step_end", "ts": T0 + 9999, "run_id": "r"},
    ]
    _write(tmp_path, "a", records)
    rows = _collect(tmp_path)["rows"]
    assert [(r["phase"], r["steps"]) for r in rows] == [
        ("main", 2), ("main", 1), ("reprompt", 1)]
    assert [r["wall_s"] for r in rows] == [16.0, 6.0, 6.0]
    assert rows[-1]["other_kinds"] == {"pr_step_end": 1}
    only = _collect(tmp_path, phase="reprompt")["rows"]
    assert [r["phase"] for r in only] == ["reprompt"]


def test_grouping_by_phase_and_recorded_model(tmp_path):
    _write(tmp_path, "a", _old_run())
    _write(tmp_path, "b", _old_run())
    # A multi-pass run: the model sits in the parent's run.json.
    _write(tmp_path, "kit/pass-1", _old_run())
    (tmp_path / "runs" / "kit" / "run.json").write_text('{"model": "Big-7B"}')
    text = tp.render(_collect(tmp_path), "x")
    assert "## phase `chat` x model not recorded (n=2)" in text
    assert "## phase `chat` x Big-7B (n=1)" in text
    assert len(_collect(tmp_path, model="Big")["rows"]) == 1


def test_root_walk_and_no_double_count(tmp_path):
    _write(tmp_path / "bench" / "rep1" / "home", "a", _old_run())
    (tmp_path / "bench" / "events.jsonl").write_text("not under runs\n")
    data = _collect(tmp_path / "bench" / "rep1" / "home",
                    roots=[str(tmp_path / "bench")])
    assert len(data["rows"]) == 1
    assert data["skipped"]["undecodable lines"] == 0


def test_writes_only_out_and_json(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    _write(home, "a", _new_run())
    out, rows = tmp_path / "r.md", tmp_path / "r.json"
    written = []
    real_open = builtins.open

    def spy(file, mode="r", *a, **kw):
        if set(mode) & set("wax+"):
            written.append(str(file))
        return real_open(file, mode, *a, **kw)

    monkeypatch.setattr(builtins, "open", spy)
    assert tp.main(["--home", str(home), "--out", str(out),
                    "--json", str(rows)]) == 0
    assert written == [str(out), str(rows)]
    assert tp.main(["--home", str(home)]) == 0
    assert written == [str(out), str(rows)]
    assert "# Turn profile" in capsys.readouterr().out
    assert json.loads(rows.read_text())[0]["events"].endswith("events.jsonl")


def test_model_from_step_usage_then_run_json(tmp_path):
    _write(tmp_path, "a", [_usage(6, 0, model="Small-3B"),
                           _usage(20, 1, model="Big-7B"),
                           _usage(30, 2, model="Big-7B")])
    _write(tmp_path, "b", _old_run())
    _write(tmp_path, "c", _old_run())
    # step_usage wins over run.json; run.json covers records without a model.
    for run in ("a", "b"):
        (tmp_path / "runs" / run / "run.json").write_text('{"model": "Json-1B"}')
    data = _collect(tmp_path)
    assert sorted(r["model"] for r in data["rows"]) == [
        "Big-7B", "Json-1B", tp.NO_MODEL]
    assert "under the most frequent): 1." in tp.render(data, "x")
    for wanted in ("Big", "Json"):
        assert len(_collect(tmp_path, model=wanted)["rows"]) == 1
    assert _collect(tmp_path, model="Small")["rows"] == []


def test_apparatus_is_left_out_by_default(tmp_path, capsys):
    drill = [{**r, "run_id": "smoke-chat"} for r in _old_run()]
    _write(tmp_path, "smoke-chat", drill + drill)
    _write(tmp_path, "a", _old_run())
    data = _collect(tmp_path)
    assert len(data["rows"]) == 1 and data["apparatus"] == 2
    assert "run ids): 2 loops left out" in tp.render(data, "x")
    assert len(_collect(tmp_path, include_apparatus=True)["rows"]) == 3
    assert tp.main(["--home", str(tmp_path), "--include-apparatus"]) == 0
    assert "run ids): included" in capsys.readouterr().out
