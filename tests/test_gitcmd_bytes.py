"""`gitcmd.run_bytes`: raw content in and out, scrubbed environment."""

from __future__ import annotations

import os
import subprocess

import pytest

from luxe import gitcmd
from tests._git import git

RAW = bytes(range(256)) + b"\r\n\x00\xff\xfe no newline at end"


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    return tmp_path


def test_binary_round_trip_and_why_the_text_runner_cannot(repo):
    put = gitcmd.run_bytes("hash-object", "-w", "--no-filters", "--stdin", cwd=repo, input=RAW)
    oid = put.stdout.decode().strip()
    got = gitcmd.run_bytes("cat-file", "blob", oid, cwd=repo)
    assert got.returncode == 0 and got.stdout == RAW
    # The reason this runner exists: the text one loses bytes.
    text = gitcmd.run(repo, "cat-file", "blob", oid).stdout
    assert text.encode("utf-8", "surrogateescape") != RAW


def _alias(repo, script):
    git(repo, "config", "alias.probe", "!" + script)


def test_secrets_are_absent_and_extra_env_is_added(repo, monkeypatch):
    monkeypatch.setenv("FAKE_TEST_TOKEN", "fake-value-1234567890")
    _alias(repo, "env")
    out = gitcmd.run_bytes("probe", cwd=repo, extra_env={"UNDO_PROBE": "yes"}).stdout
    assert b"FAKE_TEST_TOKEN" not in out and b"fake-value" not in out
    assert b"UNDO_PROBE=yes" in out
    assert "UNDO_PROBE" not in os.environ


def test_none_removes_an_inherited_variable(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "nowhere"))
    assert gitcmd.run_bytes("rev-parse", "--git-dir", cwd=repo).returncode != 0
    ok = gitcmd.run_bytes("rev-parse", "--git-dir", cwd=repo, extra_env={"GIT_DIR": None})
    assert ok.returncode == 0 and ok.stdout.strip() == b".git"


def test_stdin_is_never_inherited(repo, monkeypatch):
    seen = []
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (seen.append(k), real(*a, **k))[1])
    gitcmd.run_bytes("version")
    gitcmd.run_bytes("version", input=b"")
    assert seen[0]["stdin"] is subprocess.DEVNULL
    assert seen[1]["input"] == b"" and "stdin" not in seen[1]


def test_timeout_raises(repo):
    _alias(repo, "sleep 5")
    with pytest.raises(subprocess.TimeoutExpired):
        gitcmd.run_bytes("probe", cwd=repo, timeout=0.2)


def test_config_pins_apply(repo):
    (repo / "f").write_text("x\n")
    git(repo, "config", "color.ui", "always")
    assert b"\x1b[" not in gitcmd.run_bytes("status", cwd=repo).stdout
