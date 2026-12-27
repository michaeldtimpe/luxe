"""The SWE-bench clone must not carry the upstream fix (seal_repo)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from benchmarks.swebench import adapter as adapter_mod
from benchmarks.swebench.fixtures import SweBenchInstance


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, body: str) -> str:
    (repo / "f.py").write_text(body)
    _git(repo, "add", "f.py")
    _git(repo, "commit", "-qm", body)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def upstream(tmp_path):
    """old -> base -> fix on trunk, a release tag each side, a side branch."""
    up = tmp_path / "up"
    up.mkdir()
    _git(up, "init", "-q", "-b", "trunk")
    old = _commit(up, "old")
    _git(up, "tag", "v1")
    base = _commit(up, "base")
    fix = _commit(up, "fix")
    _git(up, "tag", "-a", "v2", "-m", "has the fix")
    _git(up, "checkout", "-q", "-b", "backport", base)
    side = _commit(up, "backported fix")
    _git(up, "checkout", "-q", "trunk")
    return {"path": up, "old": old, "base": base, "fix": fix, "side": side}


def _ensure(upstream, work: Path, monkeypatch) -> Path:
    monkeypatch.setattr(SweBenchInstance, "repo_url",
                        property(lambda self: str(upstream["path"])))
    inst = SweBenchInstance(instance_id="a__b-1", repo="a/b",
                            base_commit=upstream["base"], problem_statement="p")
    return adapter_mod.ensure_repo(inst, work)


def _has(repo: Path, sha: str) -> bool:
    return subprocess.run(["git", "cat-file", "-e", sha], cwd=repo,
                          capture_output=True).returncode == 0


def test_fix_is_gone_and_history_is_kept(upstream, tmp_path, monkeypatch):
    repo = _ensure(upstream, tmp_path / "w", monkeypatch)
    assert not _has(repo, upstream["fix"]) and not _has(repo, upstream["side"])
    assert _git(repo, "log", "--all", "--format=%s").splitlines() == ["base", "old"]
    assert _git(repo, "tag") == "v1"
    assert _git(repo, "rev-parse", "HEAD") == upstream["base"]
    assert _git(repo, "branch", "--show-current") == "trunk"
    assert _git(repo, "status", "--porcelain") == ""
    assert str(upstream["path"]) not in _git(repo, "remote", "-v")


def test_an_earlier_attempt_is_gone_on_reuse(upstream, tmp_path, monkeypatch):
    repo = _ensure(upstream, tmp_path / "w", monkeypatch)
    _git(repo, "checkout", "-q", "-b", "luxe/attempt")
    attempt = _commit(repo, "earlier model's patch")
    again = _ensure(upstream, tmp_path / "w", monkeypatch)
    assert again == repo and not _has(repo, attempt)
    assert _git(repo, "rev-parse", "HEAD") == upstream["base"]


def test_no_word_of_an_earlier_attempt_is_left(upstream, tmp_path, monkeypatch):
    """The last run's commit body stayed in .git/COMMIT_EDITMSG and 15 of 450
    runs read it (2026-12-27)."""
    repo = _ensure(upstream, tmp_path / "w", monkeypatch)
    _git(repo, "config", "core.logAllRefUpdates", "true")
    _git(repo, "checkout", "-q", "-b", "luxe/attempt")
    (repo / "f.py").write_text("LEAKMARK")
    _git(repo, "commit", "-qam", "LEAKMARK report")
    (repo / ".git" / "SOMETHING_NEW").write_text("LEAKMARK")
    (repo / "f.py").write_text("LEAKMARK 2")
    _git(repo, "stash")
    nested = repo / "attempt"
    nested.mkdir()
    _git(nested, "init", "-q")
    _commit(nested, "LEAKMARK")
    _ensure(upstream, tmp_path / "w", monkeypatch)
    left = [f for f in (repo / ".git").rglob("*")
            if f.is_file() and b"LEAKMARK" in f.read_bytes()]
    assert left == [] and not nested.exists()
    assert _git(repo, "status", "--porcelain") == "" == _git(repo, "stash", "list")


@pytest.mark.parametrize("later,want,left", [
    (None, "fixed", "restored"), ("another fix", "another fix", "ignored")])
def test_a_fix_left_in_the_stash_is_submitted(upstream, tmp_path, monkeypatch,
                                              later, want, left):
    def agent(inst, repo, *a, **k):
        (repo / "f.py").write_text("fixed\n")
        _git(repo, "stash")
        if later:
            (repo / "f.py").write_text(later + "\n")
        return 5, "", ""
    monkeypatch.setattr(adapter_mod, "invoke_luxe_maintain", agent)
    repo = _ensure(upstream, tmp_path / "w", monkeypatch)
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@example.com")
    inst = SweBenchInstance(instance_id="a__b-1", repo="a/b",
                            base_commit=upstream["base"], problem_statement="p")
    res = adapter_mod.run_instance(inst, tmp_path / "w")
    assert f"+{want}" in res.model_patch and res.stash_left == left


def test_a_commit_that_survives_is_an_error(upstream, tmp_path, monkeypatch):
    real = adapter_mod._run

    def no_prune(cmd, **kw):
        return (0, "", "") if cmd[1] in ("prune", "gc") else real(cmd, **kw)
    monkeypatch.setattr(adapter_mod, "_run", no_prune)
    with pytest.raises(RuntimeError, match="still in the clone"):
        _ensure(upstream, tmp_path / "w", monkeypatch)


def test_agent_run_has_no_network_git(tmp_path, monkeypatch):
    seen: dict[str, str] = {}

    def fake_invoke(*a, **kw):
        seen.update(kw.get("extra_env") or {})
        raise RuntimeError("stop here")
    monkeypatch.setattr(adapter_mod, "ensure_repo", lambda i, w: tmp_path)
    monkeypatch.setattr(adapter_mod, "invoke_luxe_maintain", fake_invoke)
    inst = SweBenchInstance(instance_id="a__b-1", repo="a/b",
                            base_commit="0" * 40, problem_statement="p")
    try:
        adapter_mod.run_instance(inst, tmp_path, inject_sdd=False)
    except RuntimeError:
        pass
    assert seen["GIT_ALLOW_PROTOCOL"] == "none"
