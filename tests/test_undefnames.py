"""Undefined-name check (luxe/undefnames.py, 2026-12-22), against real ruff."""

from __future__ import annotations

import pytest

from luxe import undefnames as un
from tests._git import git


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "old.py").write_text("def f():\n    return legacy\n")
    (tmp_path / "ok.py").write_text("import os\nprint(os.sep)\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-qm", "base")
    return tmp_path


def _names(res):
    assert res.error is None
    return [(f.path, f.line, f.name) for f in res.found]


def test_missing_import_in_edited_and_new_files(repo):
    (repo / "ok.py").write_text("import os\nprint(pathlib.Path(os.sep))\n")
    (repo / "new.py").write_text("x = posixpath.join('a')\n")
    assert _names(un.check(repo, "HEAD")) == [
        ("new.py", 1, "posixpath"), ("ok.py", 2, "pathlib")]


def test_old_findings_are_ignored_even_when_moved(repo):
    (repo / "old.py").write_text("# new line\n\ndef f():\n    return legacy\n")
    res = un.check(repo, "HEAD")
    assert _names(res) == [] and res.files == 1


def test_repo_config_cannot_hide_it(repo):
    (repo / "ruff.toml").write_text('[lint]\nignore = ["F821"]\n')
    (repo / "ok.py").write_text("print(missing)\n")
    assert _names(un.check(repo, "HEAD")) == [("ok.py", 1, "missing")]


def test_deleted_and_non_python_files_are_skipped(repo):
    (repo / "ok.py").unlink()
    (repo / "note.txt").write_text("missing\n")
    res = un.check(repo, "HEAD")
    assert _names(res) == [] and res.files == 0


def test_failures_are_reported_not_clean(repo, monkeypatch):
    (repo / "bad.py").write_text("def (\n")
    (repo / "ok.py").write_text("print(missing)\n")
    res = un.check(repo, "HEAD")
    assert "bad.py" in res.error and [f.name for f in res.found] == ["missing"]
    monkeypatch.setattr(un, "_ruff", lambda: "/no/such/ruff")
    assert un.check(repo, "HEAD").error
    assert un.check(repo, "no-such-ref").error


def test_opt_in_exact_string(monkeypatch):
    monkeypatch.delenv("LUXE_UNDEFINED_NAMES", raising=False)
    assert not un.enabled()
    monkeypatch.setenv("LUXE_UNDEFINED_NAMES", "true")
    assert not un.enabled()
    monkeypatch.setenv("LUXE_UNDEFINED_NAMES", "1")
    assert un.enabled()
