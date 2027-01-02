"""`luxe chat --web-owner`: the operator's own session, served to a browser.

An ordinary session in which nothing that writes or runs can be turned on.
The table is chat/posture.py; the helpers are the guest posture's.
"""

from __future__ import annotations

import itertools
import json
import re
from pathlib import Path

import pytest

from luxe import ephemeral
from luxe.backend import BackendError
from luxe.chat import commands as cmd
from luxe.chat import mcptools, posture
from luxe.chat.session import ChatSession
from luxe.memory.session import session_dir
from luxe.web import fetch
from tests.test_guest_posture import (  # noqa: F401 — _clean, _env are autouse
    MCP_TOOL,
    STALE,
    WIDE,
    _Chat,
    _clean,
    _cli,
    _env,
    _everything_on,
    _owner_cfg,
    _plant_mcp,
    _plant_owner_text,
    _run_plan,
    _Script,
    _typed,
    _watch_recovery,
    started,
)
from tests.test_media_tools import programs  # noqa: F401

OFF = ("write_file", "edit_file", "bash", "web_download", MCP_TOOL)
ALL_COMMANDS = sorted(cmd._handlers())


@pytest.fixture()
def owner(monkeypatch, tmp_path):
    folder = tmp_path / "project"
    folder.mkdir()
    return _Chat(monkeypatch, repo=folder, web_owner=True, guest_ref="device-3")


# --- the flag ----------------------------------------------------------------

@pytest.mark.parametrize("flags, named", [
    (["--guest"], "--guest"), (["--write"], "--write"), (["--bash"], "--bash"),
    (["--dev"], "--dev"), (["-p", "hi"], "-p"),
    (["--mcp", "planted"], "--mcp-read-only"),
    (["--mcp", "planted", "--mcp-read-only", "--mcp-approve", "all"],
     "--mcp-approve all"),
    (["--guest-ref", "no spaces"], "--guest-ref"),
])
def test_contradicting_flags_are_refused(started, flags, named):  # noqa: F811
    res = _cli("chat", "--web-owner", *flags)
    assert res.exit_code == 2, res.output
    assert named in res.output
    if "--guest-ref" not in flags:
        assert "--web-owner" in res.output


def test_luxe_code_is_refused(started):  # noqa: F811
    res = _cli("code", "--web-owner")
    assert res.exit_code == 2
    assert "--web-owner" in res.output and "luxe code" in res.output


def test_read_only_mcp_is_accepted(started, monkeypatch):  # noqa: F811
    seen = []
    monkeypatch.setattr("luxe.chat.launch._start_mcp",
                        lambda *a, **k: seen.append(k["read_only"]))
    _typed(monkeypatch)
    res = _cli("chat", "--web-owner", "--mcp", "planted-server", "--mcp-read-only",
               "--mcp-config", "mcp.yaml")
    assert res.exit_code == 0, res.output
    assert seen == [True]


def test_session_from_the_command_line(started, monkeypatch):  # noqa: F811
    _typed(monkeypatch, "hello", "/write", "/plan change it", "s", "/ctx")
    res = _cli("chat", "--web-owner", "--guest-ref", "device-3", "--web")
    assert res.exit_code == 0, res.output
    assert "/write is not available in a browser session" in res.output
    (folder,) = (Path.home() / ".luxe" / "sessions").iterdir()
    meta = json.loads((folder / "meta.json").read_text())
    assert meta["web_owner"] is True and meta["guest_ref"] == "device-3"
    assert "guest" not in meta
    offered = set().union(*(r.offered for r in _Script.requests))
    assert "read_file" in offered and "web_fetch" in offered
    assert not offered & set(OFF)


def test_an_ordinary_session_records_neither_field(monkeypatch):
    chat = _Chat(monkeypatch)
    meta = json.loads((session_dir(chat.session.session_id) / "meta.json").read_text())
    assert not {"guest", "guest_ref", "web_owner"} & set(meta)


# --- commands ----------------------------------------------------------------

def test_every_command_has_been_decided():
    refused = {name for name in posture.WEB_OWNER_REFUSED if " " not in name}
    partly = {name.split()[0] for name in posture.WEB_OWNER_REFUSED if " " in name}
    assert refused | posture.WEB_OWNER_COMMANDS == set(ALL_COMMANDS), (
        "decide for --web-owner in chat/posture.py: does it write, run, or act on "
        "the host or the shared model server?")
    assert not refused & posture.WEB_OWNER_COMMANDS
    assert partly <= posture.WEB_OWNER_COMMANDS
    assert all(posture.WEB_OWNER_REFUSED.values())


def _record_handlers(monkeypatch):
    ran = []

    def handler(args, ctx):
        ran.append(args)
        return cmd.CommandResult(handled=True)
    monkeypatch.setattr(cmd, "_HANDLERS", {n: handler for n in ALL_COMMANDS})
    return ran


@pytest.mark.parametrize("line", sorted(posture.WEB_OWNER_REFUSED)
                         + ["/WRITE", "`/bash on`", "/export out.md", "/unload --force",
                            "/Memory EDIT", "/mcp ALL", "/goal do it"])
def test_a_refused_command_runs_no_handler(owner, monkeypatch, line):
    ran = _record_handlers(monkeypatch)
    said = owner.command(line)
    assert ran == []
    assert "is not available in a browser session until step-up exists" in said
    assert len(said.strip().splitlines()) == 1


@pytest.mark.parametrize("line", sorted(posture.WEB_OWNER_COMMANDS)
                         + ["/memory add x", "/mcp ask", "/project somewhere"])
def test_every_other_command_reaches_its_handler(owner, monkeypatch, line):
    ran = _record_handlers(monkeypatch)
    owner.command(line)
    assert len(ran) == 1


def test_help_and_tools_offer_nothing_that_is_refused(owner):
    _plant_mcp()
    shown = owner.command("/help") + owner.command("/web on") + owner.command(
        "/mcp ask") + owner.command("/tools")
    rows = set(re.findall(r"^\s*(/[\w-]+)", shown, re.M))
    assert "/project" in rows and "/plan" in rows
    assert not rows & set(posture.WEB_OWNER_REFUSED)
    assert not re.search(r"/(write|bash)\b|execute|\|edit", owner.command("/help"))
    listing = owner.command("/tools")
    assert "Off in a browser session" in listing and "read_file" in listing
    assert not re.search(r"/(write|bash)\b", listing)
    assert MCP_TOOL not in listing


# --- the switches ------------------------------------------------------------

def test_no_assignment_turns_write_or_bash_on():
    s = ChatSession(session_id="s1", web_owner=True, **WIDE)
    for _ in range(2):
        assert (s.write_enabled, s.unrestricted_bash) == (False, False)
        assert (s.web_enabled, s.mcp_mode) == (True, "ask")
        for name, value in WIDE.items():
            setattr(s, name, value)
        s.web_owner = False
        assert s.web_owner is True
    s.web_enabled, s.mcp_mode = False, "off"        # these two stay the user's
    assert (s.web_enabled, s.mcp_mode) == (False, "off")


def test_switches_already_on_go_off_when_the_posture_starts():
    s = ChatSession(session_id="s1", **WIDE)
    s.web_owner = True
    assert (s.write_enabled, s.unrestricted_bash, s.web_enabled, s.mcp_mode) == (
        False, False, True, "ask")


def test_with_both_postures_the_guests_rules_hold():
    for order in itertools.permutations(("guest", "web_owner")):
        s = ChatSession(session_id="s1", **WIDE)
        for name in order:
            setattr(s, name, True)
        assert {k: getattr(s, k) for k in posture.FORCED_SWITCHES} == \
            posture.FORCED_SWITCHES


def test_startup_flags_cannot_turn_write_on(monkeypatch):
    chat = _Chat(monkeypatch, web_owner=True, dev_mode=True, start_write=True,
                 start_bash=True, mcp_approve="all", start_web=True)
    s = chat.session
    assert (s.write_enabled, s.unrestricted_bash, s.web_enabled, s.mcp_mode) == (
        False, False, True, "ask")


def test_plan_offers_no_execute_and_starts_none():
    s = ChatSession(session_id="s1", web_owner=True)
    sink = _run_plan(s)         # answers "e" whatever is offered
    assert sink.asked == 1 and "[cyan]e[/]" not in "".join(sink.said)
    assert s.plan_text == "1. do it"
    assert not s.write_enabled and not s.goal_active


def test_a_goal_runs_no_round(owner):
    from luxe.chat import supervisor
    owner.session.goal, owner.session.goal_active = "do it", True
    supervisor.run_goal_loop(owner.ctl, owner.sink,
                             run_turn=lambda *a, **k: pytest.fail("a round ran"))
    assert owner.session.goal_active is False
    assert "/goal is not available in a browser session" in owner.sink.said[-1]


# --- what the model gets -----------------------------------------------------

@pytest.mark.parametrize("kw", [{}, {"plan_mode": True}])
def test_the_request_offers_reading_only(owner, monkeypatch, tmp_path, kw, programs):  # noqa: F811
    _everything_on(monkeypatch, tmp_path)
    for name, value in WIDE.items():
        setattr(owner.session, name, value)
    owner.say("look around", **kw)
    offered = set(_Script.requests[0].offered)
    assert {"read_file", "grep", "web_fetch", "mcp__planted__look"} <= offered
    assert not offered & set(OFF)
    assert not re.search(r"/(write|bash|goal)\b", _Script.requests[0].text)


@pytest.mark.parametrize("name", OFF)
def test_a_call_by_name_is_an_unknown_tool(owner, monkeypatch, tmp_path, name):
    _everything_on(monkeypatch, tmp_path)
    ran: list[str] = []
    _plant_mcp(ran)
    owner.session.web_enabled, owner.session.mcp_mode = True, "ask"
    owner.say("go", [(name, {"path": "x.txt", "content": "x", "command": "touch x.txt",
                             "url": "https://example.com/x"})])
    assert "Unknown tool" in _Script.requests[1].text
    assert ran == [] and not (Path(owner.session.repo_path) / "x.txt").exists()


def test_dropping_gated_tools_leaves_the_shared_surface_alone():
    _plant_mcp()
    full = mcptools.active()
    small = posture.drop_gated_mcp(full)
    assert small.gated_defs == [] and list(small.fns) == ["mcp__planted__look"]
    assert MCP_TOOL in full.fns and len(full.gated_defs) == 1
    assert posture.drop_gated_mcp(None) is None


def test_the_operators_own_text_reaches_the_prompt(monkeypatch, tmp_path):
    folder = tmp_path / "project"
    _plant_owner_text(folder)
    chat = _Chat(monkeypatch, cfg=_owner_cfg(), repo=folder, web_owner=True)
    chat.say()
    text = _Script.requests[0].text
    for planted in ("PLANTED-MEMORY", "PLANTED-FACT", "PLANTED-AGENTS",
                    "PLANTED-GUIDANCE"):
        assert planted in text
    assert "nothing typed here can turn them on" in text


# --- ordinary features stay --------------------------------------------------

def test_ephemeral_works_from_the_command_and_the_flag(owner, started, monkeypatch):  # noqa: F811
    owner.command("/ephemeral on")
    assert ephemeral.is_ephemeral()
    ephemeral._reset_for_tests()
    sessions = Path.home() / ".luxe" / "sessions"
    before = set(sessions.iterdir()) if sessions.exists() else set()
    _typed(monkeypatch, "hello")
    res = _cli("chat", "--web-owner", "--guest-ref", "device-3", "--ephemeral")
    assert res.exit_code == 0, res.output
    assert set(sessions.iterdir()) == before


def test_a_failed_turn_may_switch_model_but_not_restart(owner, monkeypatch):
    ran = _watch_recovery(monkeypatch)
    outcome = owner.say("hi", RuntimeError(STALE))
    assert ran == ["degrade"]
    assert "luxe repair" in outcome.abort.hint
    assert "switched to fallback" in outcome.abort.hint
    owner.ctl.report_backend_error(BackendError("connection refused"), owner.sink)
    assert ran == ["degrade", "degrade"]
    assert "luxe repair" not in "".join(owner.sink.said)


def test_an_ordinary_session_still_repairs(monkeypatch):
    chat = _Chat(monkeypatch)
    ran = _watch_recovery(monkeypatch)
    chat.say("hi", RuntimeError(STALE))
    assert ran == ["restart", "degrade"]


@pytest.mark.parametrize("value, allowed", [("1", True), (None, False)])
def test_the_private_address_switch_is_the_servers_own(started, monkeypatch,  # noqa: F811
                                                       value, allowed):
    """Kept only as the process was started with it; nothing typed sets it."""
    monkeypatch.delenv("LUXE_WEB_ALLOW_PRIVATE", raising=False)
    if value:
        monkeypatch.setenv("LUXE_WEB_ALLOW_PRIVATE", value)
    seen = []
    chat = _Script.chat
    monkeypatch.setattr(_Script, "chat", lambda self, *a, **k: seen.append(
        fetch._allow_private()) or chat(self, *a, **k))
    _typed(monkeypatch, "/web on", "hello")
    assert _cli("chat", "--web-owner").exit_code == 0
    assert seen == [allowed]
