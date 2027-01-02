"""The undo store: capture, journal, restore (`luxe.chat.undostore`).

Real git in throwaway repos. The first class proves the git behaviour the
design took from knowledge, on the installed git, without the store.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from luxe import gitcmd
from tests._git import git

BINARY = bytes(range(256)) * 3 + b"\r\n\x00tail"
LFS = (b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"a" * 64 + b"\nsize 12345\n")


def fingerprint(folder: Path) -> dict[str, str]:
    """Every entry below `folder`: type, mode and content."""
    out = {}
    for base, dirs, files in os.walk(folder):
        for name in dirs + files:
            p = Path(base, name)
            st = p.lstat()
            if stat.S_ISLNK(st.st_mode):
                body = os.readlink(p)
            elif stat.S_ISREG(st.st_mode):
                body = hashlib.sha256(p.read_bytes()).hexdigest()
            else:
                body = "dir"
            out[str(p.relative_to(folder))] = f"{stat.S_IMODE(st.st_mode):o} {body}"
    return out


@pytest.fixture
def repo(tmp_path):
    """A repo whose config, attributes, hooks and filter would all show."""
    root = tmp_path / "proj"
    root.mkdir()
    git(root, "init", "-q")
    (root / "a.txt").write_bytes(b"one\ntwo\n")
    (root / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
    (root / "bin.dat").write_bytes(BINARY)
    (root / "model.lfs").write_bytes(LFS)
    (root / "run.sh").write_bytes(b"#!/bin/sh\n")
    (root / "run.sh").chmod(0o755)
    (root / "link").symlink_to("a.txt")
    (root / ".gitignore").write_text("*.log\nbuild/\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    # From here on anything of the user's that runs leaves a marker.
    marker = tmp_path / "RAN"
    (root / ".gitattributes").write_text("* text=auto eol=lf filter=evil ident\n")
    git(root, "config", "filter.evil.clean", f"touch '{marker}'; cat")
    git(root, "config", "filter.evil.smudge", f"touch '{marker}'; cat")
    git(root, "config", "filter.evil.required", "true")
    git(root, "config", "core.autocrlf", "true")
    for hook in ("post-index-change", "pre-commit", "post-checkout", "reference-transaction",
                 "fsmonitor-watchman"):
        h = root / ".git" / "hooks" / hook
        h.parent.mkdir(exist_ok=True)
        h.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        h.chmod(0o755)
    git(root, "config", "core.fsmonitor", str(root / ".git/hooks/fsmonitor-watchman"))
    assert not marker.exists()
    return root


class TestGitFacts:
    """Marked with a dagger in the design."""

    def _shadow(self, tmp_path, repo, attributes=True):
        shadow = tmp_path / "shadow.git"
        gitcmd.run_bytes("init", "-q", "--bare", "--template=", str(shadow))
        (shadow / "config").write_text("[core]\n\trepositoryformatversion = 0\n\tbare = false\n")
        (shadow / "info").mkdir(exist_ok=True)
        (shadow / "objects/info").mkdir(exist_ok=True)
        (shadow / "objects/info/alternates").write_text(f"{repo}/.git/objects\n")
        if attributes:
            (shadow / "info/attributes").write_text(
                "* -text -filter -ident -working-tree-encoding\n")
        env = {"GIT_INDEX_FILE": str(shadow / "private"), "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_CONFIG_NOSYSTEM": "1"}

        def run(*args, input=None):
            proc = gitcmd.run_bytes(f"--git-dir={shadow}", f"--work-tree={repo}", *args,
                                    cwd=repo, input=input, extra_env=env)
            assert proc.returncode == 0, proc.stderr
            return proc.stdout
        return shadow, run

    def test_alternates_lend_objects_and_nothing_is_copied(self, tmp_path, repo):
        shadow, run = self._shadow(tmp_path, repo)
        oid = git(repo, "rev-parse", "HEAD:bin.dat")
        assert run("cat-file", "blob", oid) == BINARY
        run("update-index", "--add", "-z", "--stdin", input=b"bin.dat\0")
        assert oid.encode() in run("ls-files", "-s")
        assert not (shadow / "objects" / oid[:2] / oid[2:]).exists()

    def test_attributes_switch_off_conversion_and_filters(self, tmp_path, repo):
        _, run = self._shadow(tmp_path, repo)
        raw = b"$Id$\r\nx\r\n"
        (repo / "crlf.txt").write_bytes(raw)
        run("update-index", "--add", "-z", "--stdin", input=b"crlf.txt\0")
        oid = run("ls-files", "-s", "crlf.txt").split()[1].decode()
        assert run("cat-file", "blob", oid) == raw
        assert not (tmp_path / "RAN").exists()

    def test_without_the_attributes_the_bytes_change(self, tmp_path, repo):
        """The control: the line above is what protects the content."""
        _, run = self._shadow(tmp_path, repo, attributes=False)
        (repo / "crlf.txt").write_bytes(b"x\r\n")
        run("update-index", "--add", "-z", "--stdin", input=b"crlf.txt\0")
        oid = run("ls-files", "-s", "crlf.txt").split()[1].decode()
        assert run("cat-file", "blob", oid) == b"x\n"

    def test_private_index_leaves_the_users_git_dir_alone(self, tmp_path, repo):
        _, run = self._shadow(tmp_path, repo)
        (repo / "new.txt").write_bytes(b"new\n")
        before = fingerprint(repo / ".git")
        run("update-index", "--add", "--remove", "-z", "--stdin", input=b"new.txt\0a.txt\0")
        run("write-tree")
        assert fingerprint(repo / ".git") == before

    def test_the_fingerprint_sees_a_naive_implementation(self, repo):
        """RED half of the byte-identity tests: `git add -A` in the user's
        repo (the filter dropped, or it would refuse) does change `.git`."""
        (repo / "new.txt").write_bytes(b"new\n")
        before = fingerprint(repo / ".git")
        git(repo, "-c", "filter.evil.clean=cat", "add", "-A")
        assert fingerprint(repo / ".git") != before


# --- the store ---------------------------------------------------------------

from luxe.chat import undostore  # noqa: E402  (after the proofs it rests on)
from luxe.chat.undostore import Bounds, MemoryUndoStore, UndoStore  # noqa: E402


@pytest.fixture
def session(tmp_path):
    return tmp_path / "sessions" / "s1"


@pytest.fixture
def store(repo, session):
    return UndoStore(session / "undo", repo)


def bash(store, command, run="r1", cwd=None):
    """A bash tool call, captured. Commands are ours, so a shell is fine."""
    step = store.open_step("bash", run_id=run, turn=run)
    subprocess.run(["bash", "-c", command], cwd=cwd or store.root, check=True,
                   capture_output=True)
    return store.close_step(step)


def write(store, path, data: bytes, run="r1", tool="write_file"):
    step = store.open_step(tool, run_id=run, turn=run, path=path)
    target = store.root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return store.close_step(step)


def undo(store, n=1, **how):
    return store.apply(store.plan(n, **how))


def redo(store, **how):
    return store.apply(store.plan_redo(**how))


def tree(root):
    """The work tree, without `.git`."""
    return {k: v for k, v in fingerprint(root).items()
            if k != ".git" and not k.startswith(".git/")}


def case_insensitive(folder):
    probe = folder / "CaseProbe"
    probe.write_text("")
    try:
        return (folder / "caseprobe").exists()
    finally:
        probe.unlink()


class TestUsersRepo:
    def test_git_dir_is_byte_identical_and_nothing_of_the_users_runs(self, repo, store, tmp_path):
        before = fingerprint(repo / ".git")
        for i in range(3):
            bash(store, f"echo {i} >> a.txt; echo n > new{i}.txt; rm -f bin.dat", run=f"b{i}")
            write(store, "a.txt", b"w%d\r\n" % i, run=f"w{i}")
        assert undo(store, 2).ok and redo(store).ok and undo(store, 6).ok
        store.turns()
        assert fingerprint(repo / ".git") == before
        assert not (tmp_path / "RAN").exists()

    def test_stash_and_staged_files_survive(self, repo, store):
        git(repo, "config", "--unset", "filter.evil.clean")
        git(repo, "config", "--unset", "filter.evil.smudge")
        git(repo, "config", "--unset", "filter.evil.required")
        (repo / "a.txt").write_bytes(b"stashed\n")
        git(repo, "stash")
        (repo / "staged.txt").write_bytes(b"s\n")
        git(repo, "add", "staged.txt")
        before = fingerprint(repo / ".git")
        assert "logs/refs/stash" in before
        bash(store, "rm staged.txt a.txt")
        assert undo(store).ok
        assert fingerprint(repo / ".git") == before

    def test_shadow_lives_in_the_session_folder(self, repo, session, store):
        bash(store, "echo x > n.txt")
        names = sorted(p.name for p in (session / "undo").iterdir())
        assert [n.endswith(".git") for n in names] == [True, False]
        assert stat.S_IMODE((session / "undo").stat().st_mode) == 0o700
        shadow = next(p for p in (session / "undo").iterdir() if p.name.endswith(".git"))
        assert (shadow / "objects/info/alternates").read_text() == f"{repo.resolve()}/.git/objects\n"
        assert not (shadow / "hooks").exists()

    def test_committed_content_is_borrowed_not_copied(self, repo, session, store):
        objects = git(repo, "ls-files", "-s").splitlines()
        bash(store, "echo only-here > n.txt")
        shadow = store._shadow.dir
        own = gitcmd.run_bytes(f"--git-dir={shadow}", "cat-file", "--batch-all-objects",
                               "--batch-check", extra_env={"GIT_DIR": None}).stdout.decode()
        assert undostore.blob_id(b"only-here\n") in own
        (shadow / "objects/info/alternates").unlink()
        own = gitcmd.run_bytes(f"--git-dir={shadow}", "cat-file", "--batch-all-objects",
                               "--batch-check").stdout.decode()
        assert undostore.blob_id(b"only-here\n") in own
        assert not [ln for ln in objects if ln.split()[1] in own]

    def test_inherited_git_variables_do_not_redirect(self, repo, store, tmp_path, monkeypatch):
        other = tmp_path / "other"
        other.mkdir()
        git(other, "init", "-q")
        before = fingerprint(other)
        monkeypatch.setenv("GIT_DIR", str(other / ".git"))
        monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git/index"))
        assert write(store, "n.txt", b"1").changed == ["n.txt"]
        step = store.open_step("bash", run_id="r", turn=1)
        (repo / "a.txt").write_bytes(b"z")
        assert store.close_step(step).changed == ["a.txt"]
        assert undo(store, 2).ok
        assert fingerprint(other) == before


CONTENT = {"crlf.txt": b"changed\n", "bin.dat": b"\x00\xff", "model.lfs": b"real content"}


class TestExactBytes:
    @pytest.mark.parametrize("name", CONTENT)
    @pytest.mark.parametrize("how", ["bash", "write"])
    def test_content(self, repo, store, tmp_path, name, how):
        before = tree(repo)
        (tmp_path / "src").write_bytes(CONTENT[name])
        if how == "bash":
            bash(store, f"cat '{tmp_path}/src' > {name}")
        else:
            write(store, name, CONTENT[name])
        after = tree(repo)
        assert after != before
        assert undo(store).ok and tree(repo) == before
        assert redo(store).ok and tree(repo) == after

    @pytest.mark.parametrize("command", [
        "ln -sfn bin.dat link", "rm link", "rm link; echo file > link",
        "chmod -x run.sh", "chmod +x a.txt", "rm run.sh",
        "rm a.txt; ln -s crlf.txt a.txt",
        "rm a.txt; mkdir a.txt; echo in > a.txt/inner",
        "mkdir d; echo 1 > d/x; ln -s ../a.txt d/l",
        "mv a.txt 'sp ace'; printf 'x' > $'new\\nline'",
    ])
    def test_shapes(self, repo, store, command):
        before = tree(repo)
        bash(store, command)
        after = tree(repo)
        assert after != before
        result = undo(store)
        assert result.ok, result.message
        back = tree(repo)
        back.pop("d", None)     # bash made the folder: left, empty
        assert back == before
        assert redo(store).ok and tree(repo) == after

    def test_folder_replaced_by_a_file_and_by_a_symlink(self, repo, store):
        (repo / "d").mkdir()
        (repo / "d/one").write_bytes(b"1")
        before = tree(repo)
        bash(store, "rm -r d; echo f > d", run="r1")
        bash(store, "rm d; ln -s / d", run="r2")
        assert undo(store, 2).ok and tree(repo) == before

    @pytest.mark.parametrize("moves", [
        "mv a.txt A.txt", "mv dir tmp && mv tmp Dir", "mv a.txt A.TXT; echo more >> A.TXT"])
    def test_rename_that_differs_only_in_case(self, repo, store, moves):
        """Both kinds of volume: on a case-insensitive one the two names are
        one file, on a case-sensitive one an ordinary rename."""
        (repo / "dir").mkdir()
        (repo / "dir/x").write_bytes(b"x")
        before = tree(repo)
        bash(store, moves)
        after = tree(repo)
        assert after != before
        assert undo(store).ok
        back = {k: v for k, v in tree(repo).items() if k != "Dir"}
        assert back == before
        assert redo(store).ok
        assert {k: v for k, v in tree(repo).items() if k != "dir" or k in after} == after

    def test_write_tool_in_another_spelling(self, repo, store):
        if not case_insensitive(repo):
            pytest.skip("case-sensitive volume: another spelling is another file")
        before = tree(repo)
        assert write(store, "A.TXT", b"new").changed == ["a.txt"]
        assert undo(store).ok and tree(repo) == before

    def test_private_mode_of_a_deleted_file_comes_back(self, repo, store):
        (repo / "key.txt").write_bytes(b"k")
        (repo / "key.txt").chmod(0o600)
        bash(store, "rm key.txt")
        assert undo(store).ok
        assert stat.S_IMODE((repo / "key.txt").stat().st_mode) == 0o600


class TestJournal:
    def _lines(self, session):
        return (session / "undo/journal.jsonl").read_bytes().split(b"\n")

    def test_step_open_is_on_disk_before_the_call(self, repo, session, store):
        step = store.open_step("edit_file", run_id="r1", turn=4, path="a.txt")
        rec = json.loads(self._lines(session)[0])
        assert (rec["kind"], rec["run"], rec["turn"], rec["tool"]) == (
            "step_open", "r1", "4", "edit_file")
        assert rec["pre"]["kind"] == "file"
        assert (session / "undo/blobs" / rec["pre"]["oid"]).read_bytes() == b"one\ntwo\n"
        store.close_step(step)

    def test_kinds_and_fsync(self, repo, session, store, monkeypatch):
        synced = []
        real = os.fsync
        monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(fd), real(fd))[1])
        store._storage.append({"kind": "parent", "folder": "/nowhere"})
        assert synced
        write(store, "a.txt", b"x")
        undo(store)
        kinds = [json.loads(ln)["kind"] for ln in self._lines(session) if ln]
        assert kinds == ["parent", "step_open", "step_close", "undo_begin", "undo_end"]

    def test_truncated_last_line(self, repo, session, store):
        write(store, "a.txt", b"x")
        journal = session / "undo/journal.jsonl"
        with journal.open("ab") as f:
            f.write(b'{"kind":"step_op')
        assert len(store.turns()) == 1
        write(store, "b.txt", b"y", run="r2")       # must start a new line
        assert [r.files for r in store.turns()] == [["b.txt"], ["a.txt"]]
        plan = store.plan(2)
        assert plan.ok and any("unreadable" in n for n in plan.notes)

    def test_journal_that_cannot_be_written_is_reported(self, repo, store, monkeypatch):
        def full(record):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(store._storage, "append", full)
        done = write(store, "a.txt", b"x")
        assert done.changed == [] and "No space" in done.uncovered[0].reason
        monkeypatch.undo()
        assert any("No space" in n for n in store.plan().notes)


class TestRestore:
    def test_two_steps_on_one_file(self, repo, store):
        write(store, "a.txt", b"first")
        bash(store, "echo second >> a.txt", run="r2")
        last = (repo / "a.txt").read_bytes()
        assert undo(store, 2).restored == ["a.txt"]
        assert (repo / "a.txt").read_bytes() == b"one\ntwo\n"
        assert redo(store).ok and (repo / "a.txt").read_bytes() == last

    def test_one_turn_at_a_time(self, repo, store):
        for i in range(3):
            write(store, "a.txt", b"%d" % i, run=f"r{i}")
        assert [r.n for r in store.turns()] == [1, 2, 3]
        undo(store)
        assert (repo / "a.txt").read_bytes() == b"1"
        undo(store)
        assert (repo / "a.txt").read_bytes() == b"0"
        assert redo(store).ok and redo(store).ok
        assert (repo / "a.txt").read_bytes() == b"2"

    def test_created_file_and_its_folders_go(self, repo, store):
        before = tree(repo)
        write(store, "new/deep/f.py", b"x = 1\n")
        row = store.turns()[0]
        assert (row.files, row.added, row.deleted, row.bash_runs) == (["new/deep/f.py"], 1, 0, 0)
        result = undo(store)
        assert result.deleted == ["new/deep/f.py"] and tree(repo) == before

    def test_untracked_file_deleted_by_bash(self, repo, store):
        (repo / "notes.txt").write_bytes(b"mine\r\n")
        assert bash(store, "rm notes.txt").changed == ["notes.txt"]
        assert undo(store).restored == ["notes.txt"]
        assert (repo / "notes.txt").read_bytes() == b"mine\r\n"

    def test_user_edit_is_a_conflict_and_the_whole_undo_is_refused(self, repo, store):
        write(store, "a.txt", b"agent")
        write(store, "b.txt", b"agent")
        (repo / "a.txt").write_bytes(b"user")
        before = tree(repo)
        plan = store.plan()
        assert not plan.ok and [c.path for c in plan.conflicts] == ["a.txt"]
        assert not store.apply(plan).ok
        assert tree(repo) == before
        assert len(store.turns()) == 1

    def test_skip_leaves_it(self, repo, store):
        write(store, "a.txt", b"agent")
        write(store, "b.txt", b"agent")
        (repo / "a.txt").write_bytes(b"user")
        result = undo(store, skip=True)
        assert result.ok and result.skipped == ["a.txt"] and result.deleted == ["b.txt"]
        assert (repo / "a.txt").read_bytes() == b"user"
        assert redo(store).ok
        assert (repo / "a.txt").read_bytes() == b"user" and (repo / "b.txt").exists()

    def test_force_saves_it_for_redo(self, repo, store):
        write(store, "a.txt", b"agent")
        (repo / "a.txt").write_bytes(b"user")
        assert undo(store, force=True).ok
        assert (repo / "a.txt").read_bytes() == b"one\ntwo\n"
        assert redo(store).ok
        assert (repo / "a.txt").read_bytes() == b"user"

    def test_edit_between_two_steps_is_a_conflict(self, repo, store):
        write(store, "a.txt", b"agent 1")
        (repo / "a.txt").write_bytes(b"user")
        write(store, "a.txt", b"agent 2")
        plan = store.plan()
        assert "between" in plan.conflicts[0].reason

    def test_plan_writes_nothing(self, repo, session, store):
        write(store, "a.txt", b"agent")
        bash(store, "rm crlf.txt")
        before = tree(repo), fingerprint(session)
        store.plan(), store.plan(force=True), store.plan_redo(), store.turns()
        assert (tree(repo), fingerprint(session)) == before

    def test_already_restored_by_hand(self, repo, store):
        write(store, "a.txt", b"agent")
        (repo / "a.txt").write_bytes(b"one\ntwo\n")
        result = undo(store)
        assert result.ok and result.already == ["a.txt"] and result.restored == []

    def test_symlinked_parent_leading_out(self, repo, store, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        (repo / "d").mkdir()
        (repo / "d/f").write_bytes(b"old")
        write(store, "d/f", b"new")
        (repo / "d/f").unlink()
        (repo / "d").rmdir()
        (repo / "d").symlink_to(outside)
        (outside / "f").write_bytes(b"new")
        for how in ({}, {"force": True}):
            plan = store.plan(**how)
            assert not plan.ok and plan.conflicts[0].path == "d/f"
            assert not store.apply(plan).ok
        assert (outside / "f").read_bytes() == b"new"

    @pytest.mark.parametrize("rel", ["../x", "/etc/x", "a/../../x", ".git/config", "s/.GIT/x", ""])
    def test_bad_path_in_the_journal(self, repo, store, rel):
        write(store, "a.txt", b"agent")
        records, _ = store._storage.records()
        records[1]["changes"][0]["path"] = rel
        (store._storage.journal).write_text("".join(json.dumps(r) + "\n" for r in records))
        before = fingerprint(repo)
        plan = store.plan(force=True)
        assert not plan.ok and not plan.conflicts[0].forceable
        assert not store.apply(plan).ok and fingerprint(repo) == before

    def test_write_tool_paths_outside_or_in_git_are_not_captured(self, repo, store):
        for path in ("../x", ".git/config"):
            step = store.open_step("write_file", run_id="r", turn=1, path=path)
            assert step.problem
            assert store.close_step(step).uncovered
        assert store.turns() == []

    def test_users_files_in_a_folder_that_was_a_file(self, repo, store):
        bash(store, "rm a.txt; mkdir a.txt; echo 1 > a.txt/one")
        (repo / "a.txt/mine").write_bytes(b"mine")
        plan = store.plan(force=True)
        assert not plan.ok and "a.txt/mine" in plan.conflicts[0].reason
        assert undo(store, skip=True).ok
        assert (repo / "a.txt/mine").read_bytes() == b"mine"

    def test_failure_is_counted_and_a_second_run_finishes(self, repo, store, monkeypatch):
        write(store, "a.txt", b"1")
        write(store, "crlf.txt", b"2")
        real = os.replace

        def refuse(src, dst):
            if str(dst).endswith("crlf.txt"):
                raise PermissionError(13, "Permission denied")
            real(src, dst)
        monkeypatch.setattr(os, "replace", refuse)
        result = undo(store)
        assert not result.ok and "restored 1 of 2" in result.message
        assert result.failed == [("crlf.txt", "Permission denied")]
        monkeypatch.undo()
        again = undo(store)
        assert again.ok and again.resumed and again.restored == ["crlf.txt"]
        assert not [n for n in os.listdir(repo) if n.startswith(undostore.TEMP_PREFIX)]


class TestRedo:
    def test_gone_after_a_step_that_changes_files(self, repo, store):
        write(store, "a.txt", b"1")
        undo(store)
        bash(store, "true", run="r2")               # changes nothing
        assert store.plan_redo().ok
        write(store, "b.txt", b"2", run="r3")
        plan = store.plan_redo()
        assert not plan.ok and "nothing to redo" in plan.refusal
        assert not store.apply(plan).ok

    def test_nothing_yet(self, store):
        assert not store.plan_redo().ok and not store.plan().ok


class Died(BaseException):
    """Not an Exception, as a kill is not."""


COMPLEX = ("rm a.txt; mkdir a.txt; echo 1 > a.txt/inner; echo 2 >> crlf.txt; rm bin.dat link; "
           "chmod -x run.sh; mv keep KEEP; mv box tmp; mv tmp Box; echo n > n1; echo n > n2")


class TestKilled:
    """The process dies after each single thing a restore does."""

    def _build(self, repo, store):
        (repo / "keep").write_bytes(b"k")
        (repo / "box").mkdir()
        (repo / "box/x").write_bytes(b"x")
        before = tree(repo)
        bash(store, COMPLEX)
        write(store, "made/f", b"f")
        return before

    @pytest.mark.parametrize("op", ["undo", "redo"])
    @pytest.mark.parametrize("how", [{}, {"force": True}])
    def test_rerun_finishes(self, tmp_path, op, how):
        live = tmp_path / "live"
        root, folder = live / "proj", live / "s1/undo"
        root.mkdir(parents=True)
        git(root, "init", "-q")
        for name, data in (("a.txt", b"a\r\n"), ("crlf.txt", b"c\r\n"), ("bin.dat", BINARY),
                           ("run.sh", b"#!")):
            (root / name).write_bytes(data)
        (root / "run.sh").chmod(0o755)
        (root / "link").symlink_to("a.txt")
        store = UndoStore(folder, root)
        want = self._build(root, store)
        act, back = undo, redo
        if op == "redo":
            want = tree(root)
            assert undo(store).ok
            act, back = redo, undo
        shutil.copytree(live, tmp_path / "saved", symlinks=True)

        points: list[str] = []
        while True:
            shutil.rmtree(live)
            shutil.copytree(tmp_path / "saved", live, symlinks=True)
            left = len(points)

            def die(what, name):
                nonlocal left
                if left == 0:
                    points.append(what)
                    raise Died
                left -= 1
            store = UndoStore(folder, root)
            store.after_step = die
            try:
                assert act(store, **how).ok
                break                               # past the last step
            except Died:
                store = UndoStore(folder, root)     # a new process
            if points[-1] != "end":
                begun = points[-1] != "save"
                plan = store.plan(**how) if op == "undo" else store.plan_redo(**how)
                assert plan.resuming is begun
                result = store.apply(plan)
                assert result.ok, (points[-1], result.message)
                assert result.resumed is begun
                assert ("cut short" in result.message) is begun
            got = tree(root)
            # Folders bash made or emptied by a rename are left behind, empty.
            assert ({k: v for k, v in got.items() if k not in ("Box", "box")}
                    == {k: v for k, v in want.items() if k not in ("Box", "box")}), points[-1]
            assert not [n for n in os.listdir(root) if n.startswith(undostore.TEMP_PREFIX)]
            reverse = back(store)
            assert reverse.ok, reverse.message      # and it can still be reversed
        assert {"begin", "temp", "replace", "delete", "verify", "end"} <= set(points)
        assert ("save" in points) is bool(how)
        assert len(points) > 15


class TestLoud:
    def test_object_pruned_from_the_users_repo(self, repo, store):
        oid = git(repo, "rev-parse", "HEAD:bin.dat")
        bash(store, "rm bin.dat; echo x > a.txt")
        (repo / ".git/objects" / oid[:2] / oid[2:]).unlink()
        plan = store.plan()
        assert not plan.ok and plan.conflicts[0].path == "bin.dat"
        assert "gone" in plan.conflicts[0].reason
        assert not store.plan(force=True).ok
        assert undo(store, skip=True).restored == ["a.txt"]

    def test_damaged_blob(self, repo, session, store):
        write(store, "a.txt", b"x")
        for blob in (session / "undo/blobs").iterdir():
            blob.write_bytes(b"rubbish")
        assert "gone" in store.plan().conflicts[0].reason

    @pytest.mark.parametrize("tool", ["bash", "write_file"])
    def test_step_with_no_close(self, repo, session, store, tool):
        store.open_step(tool, run_id="r1", turn=1, path=None if tool == "bash" else "a.txt")
        (repo / "a.txt").write_bytes(b"half")
        fresh = UndoStore(session / "undo", repo)
        assert fresh.turns()[0].incomplete
        plan = fresh.plan()
        assert not plan.ok and [c.path for c in plan.conflicts] == ["a.txt"]
        assert "no recorded end" in plan.conflicts[0].reason
        assert undo(fresh, force=True).ok
        assert (repo / "a.txt").read_bytes() == b"one\ntwo\n"
        assert redo(fresh).ok and (repo / "a.txt").read_bytes() == b"half"

    def test_file_over_the_bound(self, repo, session):
        store = UndoStore(session / "undo", repo, bounds=Bounds(file_bytes=1000))
        (repo / "big").write_bytes(b"x" * 2000)
        (repo / "big2").write_bytes(b"x" * 2000)
        assert bash(store, "echo 1 > a.txt").uncovered == []        # untouched: no noise
        done = bash(store, "echo y >> big; rm big2; echo 2 > a.txt; head -c 3000 /dev/zero > big3")
        assert done.changed == ["a.txt"]
        assert [(u.path, u.reason.split(";")[0], u.size) for u in done.uncovered] == [
            ("big", "changed", 2002), ("big2", "deleted", 2000), ("big3", "created", 3000)]
        plan = store.plan()
        assert [u.path for u in plan.uncovered] == ["big", "big2", "big3"]
        assert store.apply(plan).ok and (repo / "big3").exists()

    def test_file_that_crosses_the_bound_is_never_deleted(self, repo, session):
        store = UndoStore(session / "undo", repo, bounds=Bounds(file_bytes=1000))
        (repo / "big").write_bytes(b"x" * 2000)
        done = bash(store, "echo small > big")
        assert done.changed == [] and done.uncovered[0].path == "big"

    @pytest.mark.parametrize("bounds, words", [
        (Bounds(scan_files=3), "more than 3 files"), (Bounds(scan_bytes=100), "more than 100 bytes"),
        (Bounds(seconds=0.0001), "took more than")])
    def test_scan_over_a_bound(self, repo, session, bounds, words):
        store = UndoStore(session / "undo", repo, bounds=bounds)
        step = store.open_step("bash", run_id="r1", turn=1)
        assert words in step.problem
        (repo / "a.txt").write_bytes(b"x")
        assert words in store.close_step(step).uncovered[0].reason
        plan = store.plan()
        assert not plan.ok and words in plan.uncovered[0].reason
        # A write-tool edit in the same turn can still be undone, and says so.
        write(store, "crlf.txt", b"x")
        plan = store.plan()
        assert plan.ok and words in plan.uncovered[0].reason

    def test_unreadable_file(self, repo, store):
        if os.geteuid() == 0:
            pytest.skip("root reads everything")
        (repo / "locked").write_bytes(b"x")
        (repo / "locked").chmod(0)
        done = bash(store, "echo 1 > a.txt; rm -f locked")
        assert done.changed == ["a.txt"]
        assert [(u.path, u.reason) for u in done.uncovered] == [("locked", "deleted; not readable")]


class TestScope:
    def test_ignored_files_are_never_scanned_or_touched(self, repo, session, store):
        (repo / "secret.log").write_bytes(b"ignored-content")
        (repo / "build").mkdir()
        (repo / "build/o").write_bytes(b"ignored-content")
        bash(store, "echo more >> secret.log; rm build/o; echo 1 > a.txt")
        assert store.turns()[0].files == ["a.txt"]
        oid = undostore.blob_id(b"ignored-content")
        assert store._shadow.sizes([oid]) == {}
        assert undo(store).ok
        assert (repo / "secret.log").read_bytes() == b"ignored-contentmore\n"

    def test_the_users_other_exclude_rules_count(self, repo, store, tmp_path):
        (repo / ".git/info/exclude").write_bytes(b"private.env")      # no newline at end
        (tmp_path / "global").write_text("*.key\n")
        git(repo, "config", "core.excludesFile", str(tmp_path / "global"))
        assert bash(store, "echo s > private.env; echo s > x.key; echo s > seen").changed == ["seen"]

    def test_files_that_only_come_into_view_are_not_created(self, repo, store):
        (repo / "old.log").write_bytes(b"mine")
        (repo / "build").mkdir()
        (repo / "build/o").write_bytes(b"mine")
        done = bash(store, "echo '# none' > .gitignore; echo n > fresh.txt")
        assert sorted(done.changed) == [".gitignore", "fresh.txt"]
        assert {u.path for u in done.uncovered} == {"old.log", "build/o"}
        assert undo(store).ok
        assert (repo / "old.log").exists() and (repo / "build/o").exists()

    def test_file_that_becomes_ignored_is_not_deleted(self, repo, store):
        (repo / "notes.txt").write_bytes(b"mine")
        done = bash(store, "echo notes.txt >> .gitignore; echo more >> notes.txt")
        assert sorted(done.changed) == [".gitignore", "notes.txt"]
        assert undo(store).ok and (repo / "notes.txt").read_bytes() == b"mine"

    def test_tracked_though_ignored(self, repo, store):
        (repo / "kept.log").write_bytes(b"tracked")
        git(repo, "-c", "filter.evil.clean=cat", "add", "-f", "kept.log")
        assert bash(store, "rm kept.log").changed == ["kept.log"]
        assert undo(store).ok and (repo / "kept.log").read_bytes() == b"tracked"

    def test_nested_repo(self, repo, store):
        sub = repo / "sub"
        sub.mkdir()
        git(sub, "init", "-q")
        (sub / "f").write_bytes(b"1")
        git(sub, "add", "f")
        git(sub, "commit", "-qm", "s")
        assert bash(store, "true").uncovered == []
        done = bash(store, "echo 2 > sub/f")
        assert done.changed == [] and done.uncovered[0].path == "sub/"
        # losing its .git does not make its files the agent's
        done = bash(store, "rm -rf sub/.git")
        assert done.changed == [] and "sub/f" in {u.path for u in done.uncovered}
        # a write tool is covered in there
        write(store, "sub/f", b"3", run="r9")
        assert undo(store).ok and (sub / "f").read_bytes() == b"2\n"

    def test_write_tool_covers_ignored_and_oversized(self, repo, session):
        store = UndoStore(session / "undo", repo, bounds=Bounds(file_bytes=10))
        (repo / "x.log").write_bytes(b"o" * 50)
        write(store, "x.log", b"n" * 50)
        assert undo(store).ok and (repo / "x.log").read_bytes() == b"o" * 50

    def test_dir_project(self, tmp_path, session):
        root = tmp_path / "plain"
        root.mkdir()
        (root / "f").write_bytes(b"1\r\n")
        store = UndoStore(session / "undo", root, "dir")
        before = tree(root)
        bash(store, "rm f; echo 2 > g")
        assert undo(store).ok and tree(root) == before
        assert not list((session / "undo").glob("*.git/objects/info/alternates"))

    def test_no_project(self, tmp_path, session):
        root = tmp_path / "plain"
        root.mkdir()
        (root / "f").write_bytes(b"1")
        store = UndoStore(session / "undo", root, "none")
        assert store.open_step("bash", run_id="r", turn=1).problem == "there is no project"
        write(store, "f", b"2", run="r2")
        assert undo(store).ok and (root / "f").read_bytes() == b"1"

    def test_subfolder_of_a_repo(self, repo, session):
        (repo / "sub").mkdir()
        (repo / "sub/f").write_bytes(b"1")
        store = UndoStore(session / "undo", repo / "sub")
        done = bash(store, "echo 2 > f; echo s > x.log; echo out >> ../a.txt; rm -f ../crlf.txt")
        assert done.changed == ["f"]            # the parent's rules hold, and only this folder
        assert undo(store).ok and (repo / "sub/f").read_bytes() == b"1"

    def test_linked_worktree(self, repo, session, tmp_path):
        git(repo, "-c", "filter.evil.smudge=cat", "-c", "filter.evil.clean=cat",
            "worktree", "add", "-q", str(tmp_path / "wt"))
        before = fingerprint(repo / ".git")
        store = UndoStore(session / "undo", tmp_path / "wt")
        bash(store, "rm bin.dat")
        assert undo(store).ok and (tmp_path / "wt/bin.dat").read_bytes() == BINARY
        assert fingerprint(repo / ".git") == before

    def test_sha256_repo(self, tmp_path, session):
        root = tmp_path / "p256"
        root.mkdir()
        git(root, "init", "-q", "--object-format=sha256")
        (root / "f").write_bytes(b"1")
        git(root, "add", "f")
        git(root, "commit", "-qm", "c")
        store = UndoStore(session / "undo", root)
        write(store, "f", b"2")
        bash(store, "rm f")
        assert undo(store).ok and (root / "f").read_bytes() == b"1"

    def test_split_index(self, repo, store):
        git(repo, "-c", "filter.evil.clean=cat", "update-index", "--split-index")
        before = fingerprint(repo / ".git")
        assert bash(store, "rm bin.dat").changed == ["bin.dat"]
        assert undo(store).ok and fingerprint(repo / ".git") == before

    def test_session_folder_inside_the_project(self, repo):
        store = UndoStore(repo / "home/sessions/s1/undo", repo)
        assert bash(store, "echo 1 > a.txt").changed == ["a.txt"]

    def test_commit_switch_and_staging_are_reported(self, repo, store):
        (repo / ".gitattributes").unlink()
        head, branch = git(repo, "rev-parse", "HEAD"), git(repo, "symbolic-ref", "--short", "HEAD")
        bash(store, "echo 1 > a.txt; git add a.txt; git commit -qm agent --no-verify")
        plan = store.plan()
        assert plan.ok and plan.committed_from == head and plan.index_changed
        bash(store, "git status", run="r2")
        assert not store.plan().switched_from
        bash(store, "git switch -qc other; echo 2 > a.txt", run="r3")
        plan = store.plan()
        assert plan.switched_from == branch and branch in plan.refusal
        assert undo(store, force=True).ok
        git(repo, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
        assert (repo / "a.txt").read_bytes() == b"1\n"


class TestSessions:
    def test_project_switch_keeps_two_histories(self, repo, tmp_path, session):
        other = tmp_path / "other"
        other.mkdir()
        git(other, "init", "-q")
        (other / "f").write_bytes(b"o")
        one, two = UndoStore(session / "undo", repo), UndoStore(session / "undo", other)
        bash(one, "rm a.txt", run="r1")
        bash(two, "rm f", run="r2")
        assert len(list((session / "undo").glob("*.git"))) == 2
        assert [r.run_id for r in one.turns()] == ["r1"]
        assert undo(one).ok and (repo / "a.txt").exists() and not (other / "f").exists()
        assert undo(two).ok and (other / "f").exists()

    def test_resumed_session_undoes_its_parents_turns(self, repo, store, tmp_path, session):
        bash(store, "rm a.txt")
        write(store, "crlf.txt", b"x", run="r2")
        child = UndoStore(tmp_path / "sessions/s2/undo", repo)
        child.add_parent(session / "undo")
        write(child, "n", b"n", run="r3")
        assert [r.run_id for r in child.turns()] == ["r3", "r2", "r1"]
        before = fingerprint(session)
        assert undo(child, 3).ok
        assert (repo / "a.txt").exists() and not (repo / "n").exists()
        assert child.turns() == [] and fingerprint(session) == before


class TestEphemeral:
    def test_undo_without_a_file_or_folder(self, repo, tmp_path):
        store = MemoryUndoStore(repo)
        everything = set(fingerprint(tmp_path))
        write(store, "a.txt", b"1")
        write(store, "x.log", b"2")
        made = set(fingerprint(tmp_path)) - everything
        assert made == {"proj/x.log"}                       # the tool's own write
        store.turns(), store.plan(force=True)
        assert undo(store).ok and set(fingerprint(tmp_path)) == everything
        assert (repo / "a.txt").read_bytes() == b"one\ntwo\n"
        assert redo(store).ok and (repo / "x.log").read_bytes() == b"2"
        assert set(fingerprint(tmp_path)) - everything == {"proj/x.log"}

    def test_bash_is_not_covered_and_says_so(self, repo, tmp_path):
        store = MemoryUndoStore(repo)
        before = set(fingerprint(tmp_path))
        done = bash(store, "echo 1 > a.txt")
        assert "ephemeral" in done.uncovered[0].reason
        assert set(fingerprint(tmp_path)) == before


@pytest.mark.skipif(not os.environ.get("LUXE_UNDO_TIMING"), reason="set LUXE_UNDO_TIMING=<repo>")
def test_scan_timing(session):
    import time
    store = UndoStore(session / "undo", os.environ["LUXE_UNDO_TIMING"])
    for label in ("first", "second", "third"):
        start = time.perf_counter()
        scan = store._shadow.scan()
        print(f"\n{label} scan: {time.perf_counter() - start:.3f} s, {len(scan.perms)} files, "
              f"error={scan.error}")
