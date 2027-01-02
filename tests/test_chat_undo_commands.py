"""`/undo` and `/redo` (chat/cmd_undo.py): real turns, real git, a scripted model."""

from __future__ import annotations

import json
import re
import shutil

from luxe import ephemeral
from luxe.backend import BackendError
from luxe.chat import cmd_undo, mcptools
from luxe.chat import commands as cmd
from luxe.tools.base import ToolDef
from tests._git import git
from tests.test_chat_frontend_robustness import _env  # noqa: F401 — autouse
from tests.test_chat_headless_cli import box, server  # noqa: F401 — fixtures
from tests.test_undo_capture import (  # noqa: F401 — _world is autouse
    KEEP,
    _Script,
    _Sink,
    _world,
    bash,
    repo,
    start,
    write,
)

GIT_ID = "-c user.name=t -c user.email=t@example.invalid"


def said(chat, line: str) -> str:
    """What this one command printed, unwrapped."""
    chat.out.seek(0)
    chat.out.truncate()
    return " ".join(re.sub(r"\x1b\[[0-9;]*m", "", chat.command(line)).split())


def request_text() -> str:
    return json.dumps(_Script.requests[-1])


def contents(root) -> dict:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in root.rglob("*") if p.is_file() and ".git" not in p.parts
            and ".luxe" not in p.parts}


def two_writes(chat, text="write two files"):
    return chat.say(write("keep.txt", "agent\n"), write("new.md", "n\n"), text=text)


# --- undo, the note, the carry -------------------------------------------------

def test_undo_restores_clears_the_carry_and_tells_the_model_once(start, repo):
    chat = start()
    two_writes(chat)
    assert chat.session.carry is not None
    out = said(chat, "/undo")
    assert (repo / "keep.txt").read_text() == KEEP and not (repo / "new.md").exists()
    assert "undo: 1 restored, 1 deleted" in out
    assert "will restore: keep.txt" in out and "will delete: new.md" in out
    assert chat.session.carry is None
    assert "<undo_note>" not in request_text()
    chat.say(text="next")
    note = request_text()
    assert note.count("<undo_note>") == 1
    assert "Restored: keep.txt." in note and "Deleted: new.md." in note
    assert chat.session.undo_notes == []
    chat.say(text="after that")
    # The turn carries, so the earlier message is still there, once.
    assert request_text().count("<undo_note>") == 1
    chat.session.carry = None
    chat.say(text="fresh")
    assert _Script.requests[-1][-1]["content"].count("<undo_note>") == 0


def test_a_failed_turn_keeps_the_note_for_the_next_one(start, repo):
    chat = start()
    two_writes(chat)
    said(chat, "/undo")
    _Script.steps = [BackendError("gone")]
    chat.ctl.contain("turn", chat.ctl.run_turn, "next", _Sink(), sink=_Sink())
    assert len(chat.session.undo_notes) == 1
    chat.say(text="again")
    assert "<undo_note>" in request_text() and chat.session.undo_notes == []


def test_no_undo_means_no_note_and_clear_drops_a_pending_one(start, repo):
    chat = start()
    two_writes(chat)
    chat.say(text="next")
    assert "undo_note" not in request_text()
    said(chat, "/undo 1")
    said(chat, "/clear")
    assert chat.session.undo_notes == []


def test_list_undo_n_and_redo(start, repo):
    chat = start()
    assert "there is nothing to undo" in said(chat, "/undo list")
    chat.say(write("keep.txt", "one\n"), text="first change")
    chat.say(bash("rm gone.txt"), text="second change")
    out = said(chat, "/undo list")
    assert "1 second change [1 file(s) +0 -" in out and "bash ran (1)" in out
    assert "2 first change [1 file(s) +1 -2]" in out and "(undone)" not in out
    out = said(chat, "/undo 2")
    assert "2 restored, 0 deleted" in out
    assert (repo / "keep.txt").read_text() == KEEP and (repo / "gone.txt").exists()
    out = said(chat, "/undo list")
    assert out.count("(undone)") == 2 and "bash ran (1)" in out
    out = said(chat, "/redo")
    assert "redo:" in out
    assert (repo / "keep.txt").read_text() == "one\n" and not (repo / "gone.txt").exists()
    assert "(undone)" not in said(chat, "/undo list")
    chat.say(text="next")
    note = request_text()
    assert "The user ran /undo" in note and "The user ran /redo" in note


def test_redo_is_gone_after_a_new_writing_turn(start, repo):
    chat = start()
    chat.say(write("keep.txt", "one\n"), text="first change")
    said(chat, "/undo")
    chat.say(write("new.md", "n\n"), text="another")
    out = said(chat, "/redo")
    assert "there is nothing to redo: files have changed since the last undo" in out
    assert (repo / "keep.txt").read_text() == KEEP
    out = said(chat, "/undo list")
    assert "1 another" in out and "- first change" in out and "(undone)" in out


def test_usage_and_too_many(start, repo):
    chat = start()
    for line in ("/undo x", "/undo 0", "/undo 1 2", "/undo --all", "/undo list --force"):
        assert "Usage: /undo" in said(chat, line), line
    assert "Usage: /redo" in said(chat, "/redo 2")
    assert "there is nothing to redo" in said(chat, "/redo")
    chat.say(write("keep.txt", "one\n"))
    assert "there are only 1 turns to undo" in said(chat, "/undo 3")
    assert (repo / "keep.txt").read_text() == "one\n"


def test_undo_works_when_the_session_is_read_only(start, repo):
    chat = start()
    two_writes(chat)
    chat.session.write_enabled = False
    said(chat, "/undo")
    assert (repo / "keep.txt").read_text() == KEEP


# --- conflicts -------------------------------------------------------------------

def test_a_conflict_refuses_then_skip_leaves_the_file(start, repo):
    chat = start()
    two_writes(chat)
    (repo / "keep.txt").write_text("mine\n")
    before = contents(repo)
    out = said(chat, "/undo")
    assert "undo refused, nothing was changed" in out
    assert "keep.txt: changed since the agent's edit" in out
    assert "/undo --skip" in out and "/undo --force" in out
    assert contents(repo) == before
    assert chat.session.carry is not None and chat.session.undo_notes == []
    out = said(chat, "/undo --skip")
    assert "left as it is: keep.txt" in out
    assert (repo / "keep.txt").read_text() == "mine\n" and not (repo / "new.md").exists()
    assert "Restored:" not in chat.session.undo_notes[0]


def test_force_says_so_first_and_redo_returns_the_users_content(start, repo):
    chat = start()
    two_writes(chat)
    (repo / "keep.txt").write_text("mine\n")
    out = said(chat, "/undo --force")
    warning = out.index("--force overwrites changes made after")
    assert warning < out.index("keep.txt: changed since") < out.index("1 restored")
    assert (repo / "keep.txt").read_text() == KEEP
    said(chat, "/redo")
    assert (repo / "keep.txt").read_text() == "mine\n"


def test_a_partial_undo_says_so_and_the_next_run_finishes_it(start, repo, monkeypatch):
    chat = start()
    two_writes(chat)
    store = chat.store

    def fail(*a):
        raise OSError("disk full")
    monkeypatch.setattr(store, "_put", fail)
    out = said(chat, "/undo")
    assert "restored 1 of 2; these 1 failed: keep.txt" in out and "run /undo again" in out
    assert chat.session.carry is None and "Deleted: new.md." in chat.session.undo_notes[0]
    monkeypatch.undo()
    out = said(chat, "/undo")
    assert "the last undo was cut short; this finishes it" in out
    assert (repo / "keep.txt").read_text() == KEEP
    assert "(undone)" in said(chat, "/undo list")


# --- what the user is told ---------------------------------------------------------

TABLE = ("Ran ", "Not covered by undo", "The agent committed", "git switch",
         "Staging is not restored", "MCP tools ran", "MCP calls of a resumed",
         "Only write_file/edit_file")


def only(out: str, *expected: str) -> None:
    """Each expected row once, no other row of the table."""
    for key in TABLE:
        assert out.count(key) == (1 if key in expected else 0), (key, out)


def test_a_plain_write_turn_is_told_nothing_more(start, repo):
    chat = start()
    two_writes(chat)
    only(said(chat, "/undo"))


def test_bash_ran_is_counted(start, repo):
    chat = start()
    chat.say(bash("touch a.txt"), bash("touch b.txt"))
    out = said(chat, "/undo")
    only(out, "Ran ")
    assert "Ran 2 command(s). Changes outside" in out and "to ignored files" in out


def test_a_file_over_the_bound_is_named(start, repo):
    chat = start()
    chat.say(bash("head -c 11000000 /dev/zero > big.bin; touch a.txt"))
    out = said(chat, "/undo")
    only(out, "Ran ", "Not covered by undo")
    assert "Not covered by undo: big.bin (10.5 MB):" in out
    assert (repo / "big.bin").exists() and not (repo / "a.txt").exists()


def test_a_nested_repo_is_named(start, repo):
    (repo / "sub").mkdir()
    git(repo / "sub", "init", "-q")
    chat = start()
    chat.say(bash("echo x > sub/f.txt; touch a.txt"))
    out = said(chat, "/undo")
    only(out, "Ran ", "Not covered by undo")
    assert "sub" in out and "nested repo or submodule is not covered" in out


def test_the_agent_committed(start, repo):
    chat = start()
    old = git(repo, "rev-parse", "HEAD").strip()
    chat.say(bash(f"echo a > a.txt && git add a.txt && git {GIT_ID} commit -qm agent"))
    head = git(repo, "rev-parse", "HEAD").strip()
    assert head != old
    out = said(chat, "/undo")
    only(out, "Ran ", "The agent committed", "Staging is not restored")
    assert f"git reset {old}" in out
    assert git(repo, "rev-parse", "HEAD").strip() == head and not (repo / "a.txt").exists()


def test_the_agent_switched_branch(start, repo):
    chat = start()
    old = git(repo, "branch", "--show-current").strip()
    chat.say(bash("git switch -q -c other && echo a > a.txt"))
    out = said(chat, "/undo")
    assert "undo refused, nothing was changed: the agent switched branch" in out
    assert out.count(f"git switch {old}") == 1 and "/undo --force" in out
    assert (repo / "a.txt").exists()
    out = said(chat, "/undo --force")
    only(out, "Ran ", "git switch")
    assert f"git switch {old}" in out and not (repo / "a.txt").exists()


def test_staging_changed(start, repo):
    chat = start()
    chat.say(bash("echo a > a.txt && git add a.txt"))
    only(said(chat, "/undo"), "Ran ", "Staging is not restored")


def test_mcp_tools_ran(start, repo):
    tools = [ToolDef(name="mcp__r__run", description="d",
                     parameters={"type": "object", "properties": {}})]
    mcptools.set_surface(mcptools.MCPSurface(
        gated_defs=tools, fns={"mcp__r__run": lambda a: ("ok", None)}))
    chat = start(mcp_approve="ask")
    chat.say([("mcp__r__run", {})], write("keep.txt", "x\n"))
    out = said(chat, "/undo")
    only(out, "MCP tools ran")
    assert "MCP tools ran (mcp__r__run). Their effects are not covered." in out


def test_without_a_project(start, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    chat = start(plain, project_kind="none")
    chat.say(write("a.md", "x\n"), bash("touch b.txt"))
    out = said(chat, "/undo")
    only(out, "Ran ", "Only write_file/edit_file")
    assert "Nothing they changed is undone" in out
    assert not (plain / "a.md").exists() and (plain / "b.txt").exists()


# --- later turns with nothing to undo ---------------------------------------------

LATER = "a later turn has no file changes to undo"


def test_a_later_bash_turn_with_no_changes_is_named(start, repo):
    chat = start()
    chat.say(write("keep.txt", "one\n"), text="change it")
    chat.say(bash("true"), text="run it")
    out = said(chat, "/undo list")
    assert "- run it [ran 1 bash command(s)] (nothing to undo)" in out
    assert out.index("run it") < out.index("1 change it")
    out = said(chat, "/undo")
    line = f'{LATER} ("run it": ran 1 bash command(s)); its effects stay'
    assert out.count(line) == 1 and out.index(line) < out.index("will restore")
    assert (repo / "keep.txt").read_text() == KEEP


def test_a_later_mcp_turn_is_named(start, repo):
    tools = [ToolDef(name="mcp__r__run", description="d",
                     parameters={"type": "object", "properties": {}})]
    mcptools.set_surface(mcptools.MCPSurface(
        gated_defs=tools, fns={"mcp__r__run": lambda a: ("ok", None)}))
    chat = start(mcp_approve="ask")
    chat.say(write("keep.txt", "one\n"), text="change it")
    chat.say([("mcp__r__run", {})], text="call it")
    out = said(chat, "/undo")
    assert f'{LATER} ("call it": ran MCP tools: mcp__r__run); its effects stay' in out


def test_a_later_talk_turn_and_an_undone_one_are_not_named(start, repo):
    chat = start()
    chat.say(write("keep.txt", "one\n"), text="first change")
    chat.say(bash("touch a.txt"), text="second change")
    chat.say(text="just talk")
    assert LATER not in said(chat, "/undo")
    assert LATER not in said(chat, "/undo")
    assert "(nothing to undo)" not in said(chat, "/undo list")


# --- ephemeral -----------------------------------------------------------------

def test_an_ephemeral_session_undoes_from_memory(start, repo, _env):  # noqa: F811
    assert "/undo" not in ephemeral.startup_notice()
    ephemeral.enable()
    assert ("/undo works for write_file and edit_file from memory; bash is not "
            "covered.") in ephemeral.startup_notice()
    chat = start()
    chat.say(write("keep.txt", "x\n"), bash("touch b.txt"))
    out = said(chat, "/undo")
    only(out, "Ran ", "Only write_file/edit_file")
    assert "(ephemeral session)" in out
    assert (repo / "keep.txt").read_text() == KEEP and (repo / "b.txt").exists()
    assert not [p for p in (_env / ".luxe").rglob("*") if "session" in str(p)]


# --- resume ----------------------------------------------------------------------

def test_a_resumed_session_can_undo_the_old_ones_turns(start, repo):
    old = start()
    two_writes(old)
    chat = start()
    said(chat, f"/resume {old.session.session_id}")
    assert "1 write two files" in said(chat, "/undo list")
    out = said(chat, "/undo")
    only(out, "MCP calls of a resumed")
    assert "are not recorded" in out
    assert (repo / "keep.txt").read_text() == KEEP and not (repo / "new.md").exists()


def test_a_deleted_old_undo_folder_is_not_an_error(start, repo):
    old = start()
    two_writes(old)
    early, late = start(), start()
    said(late, f"/resume {old.session.session_id}")
    shutil.rmtree(old.folder)
    said(early, f"/resume {old.session.session_id}")
    for chat in (early, late):
        assert "there is nothing to undo" in said(chat, "/undo")
    assert (repo / "keep.txt").read_text() == "agent\n"


# --- the command surface ---------------------------------------------------------

def test_the_commands_are_registered_and_documented():
    rows = {name for name, _, _ in cmd._HELP_ROWS}
    assert {"/undo", "/redo"} <= rows and "/rewind" not in rows
    assert cmd._build_handlers()["/undo"] is cmd_undo._undo
    assert cmd._build_handlers()["/redo"] is cmd_undo._redo


def test_a_one_shot_run_refuses_undo(tmp_path_factory, server):  # noqa: F811
    # Its own folder: `box` and `_env` both make `<tmp_path>/home`.
    one_shot = box.__wrapped__(tmp_path_factory.mktemp("one_shot"), server)
    for line in ("/undo", "/redo"):
        res = one_shot.run("chat", "-p", line)
        assert res.returncode == 2, res.stderr
        assert f"not a slash command: {line}" in res.stderr
    assert not server.requests
