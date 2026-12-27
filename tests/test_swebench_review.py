"""Review pass (run.py --review-of): the writer's patch is really in the tree,
the reviewer is told about it, and results cannot mix writers."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from benchmarks.swebench import adapter, run
from benchmarks.swebench.fixtures import SweBenchInstance
from luxe.agents.prompts import get, get_overlay, review_goal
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


def _head(r):
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=r, capture_output=True,
                          text=True, check=True).stdout.strip()


def _patch(r):
    """A writer's patch: one edit and one new file, then the tree restored."""
    (r / "a.py").write_text("x = 2\n")
    (r / "b.py").write_text("y = 1\n")
    p = adapter.extract_diff(r, "HEAD")
    git(r, "reset", "-q", "--hard")
    git(r, "clean", "-fdq")
    assert "a.py" in p and "b.py" in p and (r / "a.py").read_text() == "x = 1\n"
    return p


def test_patch_is_applied_uncommitted_and_can_be_stashed(repo):
    p, before = _patch(repo), _head(repo)
    adapter.apply_patch(repo, p)
    assert (repo / "a.py").read_text() == "x = 2\n" and (repo / "b.py").exists()
    assert _head(repo) == before
    assert subprocess.run(["git", "stash"], cwd=repo, capture_output=True).returncode == 0


def test_bad_patch_is_an_error_not_an_empty_review(repo):
    p = _patch(repo).replace("-x = 1", "-x = 9")
    with pytest.raises(RuntimeError, match="does not apply"):
        adapter.apply_patch(repo, p)


def test_empty_patch_leaves_the_tree_alone(repo):
    adapter.apply_patch(repo, "")
    assert (repo / "a.py").read_text() == "x = 1\n"


def test_same_patch_ignores_blob_ids_only(repo):
    p = _patch(repo)
    assert adapter.same_patch(p, p.replace("index ", "index 0"))
    assert not adapter.same_patch(p, p.replace("x = 2", "x = 3"))


def test_goal_carries_report_and_patch():
    g = review_goal("the bug", "diff --git a/a b/a\n+x")
    assert g.index("the bug") < g.index("+x")
    assert "produced no change" in review_goal("the bug", "\n")
    long = review_goal("r", "+" * 50_000)
    assert "cut here" in long and len(long) < 26_000


def test_prompt_allows_leaving_the_patch_alone():
    assert get_overlay("swebench_review_only").by_task == {"bugfix": "swebench_review_exec"}
    t = get("swebench_review_exec").task_prefix
    assert "change nothing" in t and "ALREADY APPLIED" in t


@pytest.mark.parametrize("edit,changed", [(None, False), ("x = 3\n", True)])
def test_run_instance_starts_from_the_patch(repo, tmp_path, monkeypatch, edit, changed):
    p = _patch(repo)
    seen = {}

    def agent(cmd, cwd=None, env=None, timeout_s=None):
        if "maintain" not in cmd:
            return real(cmd, cwd=cwd, env=env, timeout_s=timeout_s)
        seen["goal"], seen["a"] = cmd[5], (repo / "a.py").read_text()
        if edit:
            (repo / "a.py").write_text(edit)
        return 0, "", ""
    real = adapter._run
    monkeypatch.setattr(adapter, "_run", agent)
    monkeypatch.setattr(adapter, "ensure_repo", lambda i, w: repo)
    inst = SweBenchInstance(instance_id="o__r-1", repo="o/r", base_commit=_head(repo),
                            problem_statement="the bug")
    res = adapter.run_instance(inst, tmp_path / "w", review_patch=p)
    assert seen["a"] == "x = 2\n" and "+x = 2" in seen["goal"]
    assert res.review_changed is changed
    assert adapter.same_patch(res.model_patch, p) is not changed


def test_writer_patches_must_cover_every_instance(tmp_path):
    f = tmp_path / "p.json"
    f.write_text(json.dumps([{"instance_id": "a", "model_patch": ""}]))
    assert run.load_writer_patches(f, ["a"]) == {"a": ""}
    with pytest.raises(ValueError, match="no row"):
        run.load_writer_patches(f, ["a", "b"])


def _main(tmp_path, monkeypatch, *, overlay, review, calls):
    cfg = yaml.safe_load((ROOT / "configs/single_64gb_swebench_exec_60.yaml").read_text())
    cfg["roles"]["monolith"]["task_overlay_id"] = overlay
    (tmp_path / "c.yaml").write_text(yaml.safe_dump(cfg))
    (tmp_path / "d.json").write_text(json.dumps(
        [{"instance_id": "o__r-1", "repo": "o/r", "base_commit": "x"}]))
    monkeypatch.setattr(run, "missing_images", lambda ids: [])
    monkeypatch.setattr(run, "_preflight_check_venv_pollution", lambda: 0)

    def fake(inst, work, **kw):
        calls.append(kw.get("review_patch"))
        return adapter.SweBenchInvocationResult(inst.instance_id, model_patch="new",
                                                review_changed=True)
    monkeypatch.setattr(run, "run_instance", fake)
    argv = ["run", "--dataset", str(tmp_path / "d.json"), "--image-exec", "--config",
            str(tmp_path / "c.yaml"), "--output", str(tmp_path / "out"),
            "--work-dir", str(tmp_path / "w")]
    if review is not None:
        (tmp_path / "p.json").write_text(json.dumps(
            [{"instance_id": "o__r-1", "model_patch": review}]))
        argv += ["--review-of", str(tmp_path / "p.json")]
    monkeypatch.setattr("sys.argv", argv)
    return run.main()


@pytest.mark.parametrize("overlay,review", [("swebench_exec_only", "p"),
                                            ("swebench_review_only", None)])
def test_flag_and_config_go_together(tmp_path, monkeypatch, overlay, review):
    calls: list = []
    assert _main(tmp_path, monkeypatch, overlay=overlay, review=review, calls=calls) == 2
    assert calls == []


def test_resume_refuses_a_result_for_another_patch(tmp_path, monkeypatch):
    calls: list = []
    go = lambda p: _main(tmp_path, monkeypatch, overlay="swebench_review_only",  # noqa: E731
                         review=p, calls=calls)
    assert go("one") == 0 and calls == ["one"]
    assert go("one") == 0 and calls == ["one"]          # resumed
    assert go("two") == 2 and calls == ["one"]
    row = json.loads((tmp_path / "out/o__r-1.json").read_text())
    assert row["review_changed"] is True and row["review_of_sha"] == run.patch_sha("one")
