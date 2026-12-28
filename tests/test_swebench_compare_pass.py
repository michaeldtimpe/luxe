"""Compare pass (run.py --compare-of): both patches are on offer, neither is
applied, and the result is exactly the patch the model picked."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from benchmarks.swebench import adapter, run
from benchmarks.swebench.fixtures import SweBenchInstance
from luxe.agents.prompts import COMPARE_FILES, compare_goal, get, get_overlay
from tests._git import git

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    (r / "a.py").write_text("x = 1\n")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "base")
    return r


def _patch(r, text):
    (r / "a.py").write_text(text)
    p = adapter.extract_diff(r, "HEAD")
    git(r, "reset", "-q", "--hard")
    return p


@pytest.fixture
def pair(repo):
    return _patch(repo, "x = 2\n"), _patch(repo, "x = 3\n")


def test_candidates_are_files_git_ignores_and_apply_both_ways(repo, pair):
    adapter.write_candidates(repo, pair)
    assert (repo / "a.py").read_text() == "x = 1\n"
    assert subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True,
                          text=True).stdout == ""
    for name, want in zip(COMPARE_FILES, ("x = 2\n", "x = 3\n")):
        git(repo, "apply", name)
        assert (repo / "a.py").read_text() == want
        git(repo, "apply", "-R", name)
    assert (repo / "a.py").read_text() == "x = 1\n"


@pytest.mark.parametrize("bad,why", [("", "empty"), ("x", "does not apply")])
def test_unusable_candidate_is_an_error(repo, pair, bad, why):
    with pytest.raises(RuntimeError, match=why):
        adapter.write_candidates(repo, (pair[0], bad))


@pytest.mark.parametrize("report,want", [
    ("why\nCHOICE: 2", 2), ("**CHOICE: 1**\n", 1), ("`CHOICE: 2`", 2),
    ("CHOICE: 1\nno, wait\nCHOICE: 2\n", 2),
    ("I would write CHOICE: 1 or CHOICE: 2 here", None), ("CHOICE: 3", None), ("", None),
])
def test_choice_line(pair, report, want):
    assert adapter.read_choice(report, "", pair) == (want, "report" if want else "")


def test_choice_falls_back_to_the_tree(pair):
    assert adapter.read_choice("patch two is right", pair[1], pair) == (2, "tree")
    assert adapter.read_choice("CHOICE: 1", pair[1], pair) == (1, "report")


def test_goal_and_prompt(pair):
    g = compare_goal("the bug", pair)
    assert g.index("the bug") < g.index("+x = 2") < g.index("+x = 3")
    assert "cut here" in compare_goal("r", ("+" * 50_000, "+y"))
    assert get_overlay("swebench_compare_only").by_task == {"bugfix": "swebench_compare_exec"}
    t = get("swebench_compare_exec").task_prefix
    assert all(n in t for n in COMPARE_FILES) and "`CHOICE: 1`" in t


@pytest.mark.parametrize("report,want", [("CHOICE: 2", 2), ("no idea", None)])
def test_result_is_the_picked_patch_whatever_the_tree_holds(repo, pair, tmp_path, monkeypatch,
                                                            report, want):
    seen = {}

    def agent(cmd, cwd=None, env=None, timeout_s=None):
        if "maintain" not in cmd:
            return real(cmd, cwd=cwd, env=env, timeout_s=timeout_s)
        seen["goal"], seen["a"] = cmd[5], (repo / "a.py").read_text()
        (repo / "a.py").write_text("x = 9\n")
        return 0, "", ""
    real = adapter._run
    monkeypatch.setattr(adapter, "_run", agent)
    monkeypatch.setattr(adapter, "ensure_repo", lambda i, w: repo)
    monkeypatch.setattr(adapter, "final_report", lambda run_id: report)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                          text=True).stdout.strip()
    inst = SweBenchInstance(instance_id="o__r-1", repo="o/r", base_commit=head,
                            problem_statement="the bug")
    res = adapter.run_instance(inst, tmp_path / "w", compare_patches=pair)
    assert seen["a"] == "x = 1\n" and "+x = 3" in seen["goal"]
    assert res.choice == want and res.model_patch == (pair[1] if want else "")


def test_pairs_must_be_two_different_patches(tmp_path):
    f = tmp_path / "p.json"
    for rows in ({}, {"a": ["p"]}, {"a": ["p", ""]}, {"a": ["p", "p"]}):
        f.write_text(json.dumps(rows))
        with pytest.raises(ValueError):
            run.load_pairs(f, ["a"])
    f.write_text(json.dumps({"a": ["p", "q"], "b": []}))
    assert run.load_pairs(f, ["a"]) == {"a": ("p", "q")}


def _main(tmp_path, monkeypatch, *, overlay, pair, calls):
    cfg = yaml.safe_load((ROOT / "configs/single_64gb_swebench_exec_60.yaml").read_text())
    cfg["roles"]["monolith"]["task_overlay_id"] = overlay
    (tmp_path / "c.yaml").write_text(yaml.safe_dump(cfg))
    (tmp_path / "d.json").write_text(json.dumps(
        [{"instance_id": "o__r-1", "repo": "o/r", "base_commit": "x"}]))
    monkeypatch.setattr(run, "missing_images", lambda ids: [])
    monkeypatch.setattr(run, "_preflight_check_venv_pollution", lambda: 0)

    def fake(inst, work, **kw):
        calls.append(kw.get("compare_patches"))
        return adapter.SweBenchInvocationResult(inst.instance_id, model_patch="q",
                                                choice=2, choice_from="report")
    monkeypatch.setattr(run, "run_instance", fake)
    argv = ["run", "--dataset", str(tmp_path / "d.json"), "--image-exec", "--config",
            str(tmp_path / "c.yaml"), "--output", str(tmp_path / "out"),
            "--work-dir", str(tmp_path / "w")]
    if pair is not None:
        (tmp_path / "p.json").write_text(json.dumps({"o__r-1": pair}))
        argv += ["--compare-of", str(tmp_path / "p.json")]
    monkeypatch.setattr("sys.argv", argv)
    return run.main()


@pytest.mark.parametrize("overlay,pair", [("swebench_exec_only", ["p", "q"]),
                                          ("swebench_compare_only", None)])
def test_flag_and_config_go_together(tmp_path, monkeypatch, overlay, pair):
    calls: list = []
    assert _main(tmp_path, monkeypatch, overlay=overlay, pair=pair, calls=calls) == 2
    assert calls == []


def test_resume_refuses_a_result_for_another_pair(tmp_path, monkeypatch):
    calls: list = []
    go = lambda *p: _main(tmp_path, monkeypatch, overlay="swebench_compare_only",  # noqa: E731
                          pair=list(p), calls=calls)
    assert go("p", "q") == 0 and calls == [("p", "q")]
    assert go("p", "q") == 0 and len(calls) == 1        # resumed
    assert go("q", "p") == 2 and len(calls) == 1        # order matters too
    row = json.loads((tmp_path / "out/o__r-1.json").read_text())
    assert row["choice"] == 2 and row["choice_from"] == "report"
