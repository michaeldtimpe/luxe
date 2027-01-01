"""The session guide: what is switched off in this session and how the user turns
it on (chat.sdd "Session guide"). Server and command names here are made up."""

from __future__ import annotations

import io
import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner

from luxe import sitefile
from luxe.agents import prompts
from luxe.chat import launch
from luxe.chat.controller import StartupFlags, apply_startup_flags
from luxe.chat.session import ChatSession
from luxe.mcp.client import load_mcp_config

REPO = Path(__file__).resolve().parents[1]
NOTE = ("Work on remote1: quit and run start-remote1; changes there need "
        "unlock-remote1 first")


def _session(**kw) -> ChatSession:
    base = dict(web_enabled=True, write_enabled=True, unrestricted_bash=True,
                terse=False, project_kind="dir")
    return ChatSession(**{**base, **kw})


def _ctx(s: ChatSession) -> str:
    return s.build_extra_context("fetch it", memory="")[0]


def _guide(**kw) -> str:
    return _session(**kw).session_guide()


# -- each line, exactly when its condition holds -----------------------------

def test_nothing_when_nothing_applies():
    s = _session()
    assert s.session_guide() == ""
    assert _ctx(s) == ""


def test_web_line_only_with_web_off():
    text = _guide(web_enabled=False)
    assert "/web" in text and "/write" in text and "download" in text.lower()
    assert prompts.GUIDE_WEB_OFF in text and prompts.GUIDE_CLOSING in text
    assert prompts.GUIDE_BASH_ALLOWLIST not in text
    assert prompts.GUIDE_WEB_OFF not in _guide(unrestricted_bash=False)


def test_bash_line_needs_write_on_and_the_allowlist():
    assert prompts.GUIDE_BASH_ALLOWLIST in _guide(unrestricted_bash=False)
    assert "/bash" in prompts.GUIDE_BASH_ALLOWLIST
    assert _guide(write_enabled=False, unrestricted_bash=False) == ""
    assert _guide(unrestricted_bash=True) == ""


def test_unattached_servers_are_listed_with_descriptions():
    text = _guide(mcp_unattached=[("docs", "the manuals"), ("remote1", "")])
    assert "- docs: the manuals" in text
    assert "- remote1\n" in text + "\n"
    assert "luxe chat --mcp <name>" in text and "--mcp-config" not in text
    assert prompts.GUIDE_CLOSING in text


def test_a_non_default_config_is_named():
    text = _guide(mcp_unattached=[("docs", "")], mcp_config_flag="/x y/mcp.yaml")
    assert "--mcp-config '/x y/mcp.yaml'" in text


def test_owner_notes_come_under_the_fixed_sentence():
    text = _guide(guidance=[NOTE])
    assert f"{prompts.GUIDE_NOTES_INTRO}\n- {NOTE}" in text
    assert prompts.GUIDE_CLOSING in text
    assert prompts.GUIDE_WEB_OFF not in text


def test_short_without_owner_notes():
    text = _guide(web_enabled=False, unrestricted_bash=False,
                  mcp_unattached=[("docs", "the manuals")],
                  mcp_config_flag="other.yaml")
    assert len(text) < 1200


def test_it_goes_last_inside_session_mode():
    s = _session(write_enabled=False, web_enabled=False, planeproxy_present=True)
    ctx = _ctx(s)
    block = ctx.split("<session_mode>")[1].split("</session_mode>")[0]
    assert ctx.count("<session_mode>") == 1
    assert (block.index(prompts.READ_ONLY_CHAT_HINT)
            < block.index(prompts.PLANEPROXY_HINT)
            < block.index(s.session_guide()))
    assert block.rstrip().endswith(s.session_guide())


def test_same_state_gives_the_same_text_and_frame():
    s = _session(web_enabled=False, guidance=[NOTE])
    assert _ctx(s) == _ctx(s)
    assert s.carry_frame(memory="") == s.carry_frame(memory="")


@pytest.mark.parametrize("name,value", [
    ("web_enabled", False), ("unrestricted_bash", False),
    ("mcp_unattached", [("docs", "")]), ("mcp_config_flag", "other.yaml"),
    ("guidance", [NOTE]),
])
def test_every_input_changes_the_frame(name, value):
    s = _session(mcp_unattached=[("remote1", "")])
    before = s.carry_frame(memory="")
    setattr(s, name, value)
    assert s.carry_frame(memory="") != before


@pytest.mark.parametrize("flag", ["mcp_only", "tools_withheld"])
def test_no_guide_without_a_tool_surface_to_talk_about(flag):
    s = _session(web_enabled=False, guidance=[NOTE], **{flag: True})
    assert s.session_guide() == ""
    assert "/web" not in _ctx(s)


def test_no_guide_wording_in_the_chat_package():
    text = "".join(p.read_text() for p in (REPO / "src/luxe/chat").glob("*.py"))
    for name in ("GUIDE_WEB_OFF", "GUIDE_BASH_ALLOWLIST", "GUIDE_MCP_INTRO",
                 "GUIDE_NOTES_INTRO", "GUIDE_CLOSING"):
        value = getattr(prompts, name)
        assert value[:40] not in text, name
    assert not any(k.startswith("guide") for k in prompts.PROMPT_REGISTRY)


# -- the MCP config ----------------------------------------------------------

def _mcp_yaml(tmp_path: Path) -> Path:
    p = tmp_path / "mcp.yaml"
    p.write_text("client:\n  servers:\n"
                 "    - name: docs\n      command: docs-mcp\n"
                 f"      description: \"the   manuals {'x' * 300}\"\n"
                 "    - name: remote1\n      command: remote1-mcp\n")
    return p


def test_description_is_optional_one_line_and_cut(tmp_path):
    docs, remote = load_mcp_config(_mcp_yaml(tmp_path)).servers
    assert docs.description.startswith("the manuals x")
    assert len(docs.description) == 160
    assert remote.description == ""


def test_unattached_are_the_configured_and_not_attached(tmp_path):
    p = _mcp_yaml(tmp_path)
    got = launch._unattached_mcp(("docs",), str(p))
    assert got == (("remote1", ""),)
    assert [n for n, _ in launch._unattached_mcp((), str(p))] == ["docs", "remote1"]


def test_the_config_flag_only_when_not_the_default(tmp_path):
    from luxe.mcp.client import default_mcp_config_path

    assert launch._mcp_config_flag(None) == ""
    assert launch._mcp_config_flag(str(default_mcp_config_path())) == ""
    p = str(_mcp_yaml(tmp_path))
    assert launch._mcp_config_flag(p) == p


@pytest.mark.parametrize("body", [":\n  - [", "client: 7\n", "- a\n"])
def test_an_unreadable_config_means_no_list_and_no_error(tmp_path, body):
    p = tmp_path / "bad.yaml"
    p.write_text(body)
    assert launch._unattached_mcp((), str(p)) == ()
    assert launch._unattached_mcp((), str(tmp_path / "absent.yaml")) == ()


def test_startup_flags_put_the_list_on_the_session():
    s = ChatSession()
    apply_startup_flags(s, StartupFlags(mcp_unattached=(("docs", "d"),),
                                        mcp_config_flag="o.yaml"))
    assert s.mcp_unattached == [("docs", "d")] and s.mcp_config_flag == "o.yaml"


# -- the site file -----------------------------------------------------------

def _site(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "site.yaml"
    p.write_text(body)
    return p


def test_guidance_is_read(tmp_path):
    site = sitefile.read_site(_site(tmp_path, f"guidance:\n  - '{NOTE}'\n"))
    assert site.guidance == [NOTE]
    assert sitefile.read_site(_site(tmp_path, "guidance:\n")).guidance == []


@pytest.mark.parametrize("body,needle", [
    ("guidance:\n" + "  - a\n" * 13, "12"),
    ("guidance:\n  - " + "a" * 301 + "\n", "300"),
    ("guidance:\n  - \"a\\nb\"\n", "single line"),
    ("guidance: start-remote1\n", "list"),
    ("guidance:\n  - {a: b}\n", "line of text"),
    ("guidance:\n  - ''\n", "line of text"),
])
def test_bad_guidance_is_a_clear_error(tmp_path, body, needle):
    with pytest.raises(sitefile.SiteConfigError, match="guidance") as e:
        sitefile.read_site(_site(tmp_path, body))
    assert needle in str(e.value)


def test_guidance_reaches_the_chat_config(tmp_path, monkeypatch):
    monkeypatch.setenv("LUXE_HOME", str(tmp_path))
    home = sitefile.site_path()
    home.parent.mkdir(parents=True, exist_ok=True)
    home.write_text(f"guidance:\n  - '{NOTE}'\n")
    cfg_path = tmp_path / "chat.yaml"
    shutil.copy(REPO / "configs" / "chat.yaml", cfg_path)
    assert sitefile.load_chat_config(cfg_path).site_guidance == [NOTE]


def test_luxe_site_counts_the_lines(tmp_path, monkeypatch):
    from luxe.cli import main

    monkeypatch.setenv("LUXE_HOME", str(tmp_path))
    out = CliRunner().invoke(main, ["site"]).output
    assert "guidance  none" in out
    p = sitefile.site_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("guidance:\n  - one\n  - two\n")
    out = io.StringIO(CliRunner().invoke(main, ["site"]).output).read()
    assert "guidance  2 lines" in out
