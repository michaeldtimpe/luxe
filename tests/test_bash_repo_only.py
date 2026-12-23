"""Repo-only shell (tools/pathguard.py, 2026-12-22): a SWE-bench run read the
upstream fix from the host pip's vendored `requests`."""

from __future__ import annotations


import pytest

from luxe.tools import fs, pathguard, shell


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("x = '/usr'\n")
    out = tmp_path / "outside"
    out.mkdir()
    (out / "secret.py").write_text("ANSWER\n")
    (root / "link").symlink_to(out)
    monkeypatch.setattr(fs, "_REPO_ROOT", root)
    monkeypatch.setattr(shell, "_repo_only", True)
    monkeypatch.setattr(shell, "_image_exec", None)
    monkeypatch.setattr(shell, "_noop_mode", None)
    monkeypatch.setenv("OUTDIR", str(out))
    return root


@pytest.mark.parametrize("cmd", [
    "cat {out}/secret.py",
    "cat ../outside/secret.py",
    "cat src/../../outside/secret.py",
    "cat link/secret.py",
    "cat $OUTDIR/secret.py",
    "cat ${{OUTDIR}}/secret.py",
    "cat {out}/*.py",
    "cat {{{out}/secret.py,src/a.py}}",
    "grep -n ANSWER {out}/secret.py",
    "grep -rn -e ANSWER {out}",
    "grep -f{out}/secret.py src/a.py",
    "sed -n 1,5p {out}/secret.py",
    "sed -n -e 1,5p {out}/secret.py",
    "sed 'r {out}/secret.py' src/a.py",
    "find {out} -name '*.py'",
    "find / -maxdepth 1",
    "ls ~",
    "git -C {out} status",
    "git diff --no-index src/a.py {out}/secret.py",
    "git clone https://example.invalid/x.git",
    "git -c core.pager=cat fetch origin",
    "git remote update",
    "git -c alias.x=!ls x",
])
def test_outside_is_refused(repo, tmp_path, cmd):
    out, err = shell._bash({"command": cmd.format(out=tmp_path / "outside")})
    assert out == "" and err
    assert "outside the repository" in err or "is not available" in err


@pytest.mark.parametrize("cmd", [
    "cat src/a.py",
    "cat {root}/src/a.py",
    "ls src/..",
    "ls .",
    "grep -rn /usr src",
    "grep -rn -e /usr src",
    "grep -rn --include=*.py /usr .",
    "sed -n '/usr/p' src/a.py",
    "sed -n 1,5p src/a.py",
    "find . -path '/usr*' -o -name a.py",
    "cat /dev/null",
])
def test_inside_still_runs(repo, cmd):
    _, err = shell._bash({"command": cmd.format(root=repo)})
    assert err is None


def test_local_git_is_allowed(repo):
    for cmd in ("git log -S /usr", "git remote -v", "git log --grep=/usr",
                "git show HEAD:src/a.py"):
        assert pathguard.host_refusal(cmd.split(), repo, repo, {}) is None


def test_missing_path_keeps_its_own_error(repo):
    _, err = shell._bash({"command": "cat /no/such/file"})
    assert err == "exit code 1"


def test_off_is_unchanged(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(shell, "_repo_only", False)
    out, err = shell._bash({"command": f"cat {tmp_path}/outside/secret.py"})
    assert (out, err) == ("ANSWER\n", None)


def test_image_commands_cannot_name_bundled_copies(repo, monkeypatch):
    ran = []
    monkeypatch.setattr(shell, "_image_exec", ("img", "base"))
    monkeypatch.setattr(shell, "_run_in_image",
                        lambda c, *a: (ran.append(c), ("ok", None))[1])
    for bad in ("python -c 'import pip._vendor.requests'",
                "python /opt/miniconda3/pkgs/x.py"):
        assert shell._bash({"command": bad})[1]
    assert ran == []
    # /testbed exists only in the image, so host path rules must not apply.
    assert shell._bash({"command": "python /testbed/src/a.py"}) == ("ok", None)
    assert ran == ["python /testbed/src/a.py"]
