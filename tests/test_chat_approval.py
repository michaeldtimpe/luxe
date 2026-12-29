"""Per-call approval (chat/approval.py) and reference folders (chat/refs.py)."""

from __future__ import annotations

import pytest

from luxe.chat import approval, refs
from luxe.chat.approval import Approver
from luxe.tools.base import ToolDef

RUN = ToolDef("mcp__kappa__run", "root command", {
    "type": "object", "properties": {"command": {"type": "string"},
                                     "exec_token": {"type": "string"}}})
RESTART = ToolDef("mcp__kappa__restart_container", "restart", {
    "type": "object", "properties": {"name": {"type": "string"}}})


class Cancel:
    requested = False


def _wrapped(mode="gated", answer="y", *, unrestricted=False, cancel=None,
             ask="default", mcp="ask"):
    ran, asked = [], []

    def _ask(req):
        asked.append(req)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def _fn(name):
        return lambda args: (ran.append((name, args)), (f"{name} ok", None))[1]

    names = [RUN.name, RESTART.name, "bash", "read_file", "mcp__kappa__disk_usage"]
    fns = Approver(mode, _ask if ask == "default" else ask, cancel).wrap(
        {n: _fn(n) for n in names}, gated_defs=[RUN, RESTART],
        unrestricted_bash=unrestricted, mcp_mode=mcp)
    return fns, ran, asked


@pytest.mark.parametrize("answer", ["y", "YES", " y "])
def test_yes_runs_the_call(answer):
    fns, ran, _ = _wrapped(answer=answer)
    assert fns[RESTART.name]({"name": "plex"}) == (f"{RESTART.name} ok", None)
    assert len(ran) == 1


@pytest.mark.parametrize("answer", ["", "n", "yep", "yes please check it", "a",
                                    None, RuntimeError("ui gone")])
def test_anything_else_does_not_run(answer):
    fns, ran, _ = _wrapped(answer=answer)
    out, err = fns[RESTART.name]({"name": "plex"})
    assert out == "" and "NOT run" in err and ran == []


def test_no_front_end_and_cancel_both_refuse():
    fns, ran, _ = _wrapped(ask=None)
    assert "NOT run" in fns[RESTART.name]({})[1]
    cancel = Cancel()
    cancel.requested = True
    fns, ran2, _ = _wrapped(cancel=cancel)      # answered y, but esc was hit
    assert "cancelled" in fns[RESTART.name]({})[1]
    assert ran == ran2 == []


def test_dry_run_is_not_asked_and_the_execution_always_is():
    fns, ran, asked = _wrapped()
    fns[RUN.name]({"command": "reboot"})
    fns[RUN.name]({"command": "reboot", "exec_token": None})
    assert asked == [] and len(ran) == 2
    fns[RUN.name]({"command": "reboot", "exec_token": "t"})
    fns[RUN.name]({"command": "reboot", "exec_token": ""})
    assert len(asked) == 2
    assert asked[0].body == "reboot" and not asked[0].allow_turn


def test_modes_cover_the_right_tools():
    def asked_for(mode, unrestricted, mcp="ask"):
        fns, _, asked = _wrapped(mode, unrestricted=unrestricted, mcp=mcp)
        for n, fn in fns.items():
            fn({"exec_token": "t"})
        return {r.tool for r in asked}
    gated = {RUN.name, RESTART.name}
    assert asked_for("gated", False) == gated
    assert asked_for("gated", True) == gated | {"bash"}
    assert asked_for("all", False) == gated | {"bash"}
    assert asked_for("off", True) == gated       # /mcp ask means ask
    assert asked_for("gated", True, "off") == {"bash"}
    for mode in approval.MODES:
        assert asked_for(mode, True, "all") == set()


def test_mcp_all_runs_everything_but_not_after_a_cancel():
    cancel = Cancel()
    fns, ran, asked = _wrapped("all", answer="n", unrestricted=True, mcp="all",
                               ask=None, cancel=cancel)
    fns[RUN.name]({"command": "x" * 9000, "exec_token": "t"})
    fns["bash"]({"command": "ls"})
    assert len(ran) == 2 and asked == []
    cancel.requested = True
    assert "cancelled" in fns["bash"]({"command": "ls"})[1]
    assert "cancelled" in fns[RESTART.name]({})[1] and len(ran) == 2


def test_allow_for_turn_is_bash_only_and_not_in_all_mode():
    fns, ran, asked = _wrapped(answer="a", unrestricted=True)
    fns["bash"]({"command": "ls"})
    fns["bash"]({"command": "pwd"})
    assert len(asked) == 1 and len(ran) == 2
    assert "NOT run" in fns[RESTART.name]({})[1]
    fns, ran, _ = _wrapped("all", answer="a")
    assert "NOT run" in fns["bash"]({"command": "ls"})[1] and ran == []


def test_request_shows_hidden_characters_and_every_argument():
    body = approval.render_args(
        {"command": "ls\r\x1b[2Krm -rf x \u202e", "max_bytes": 5})
    assert "\r" not in body and "\x1b" not in body and "\u202e" not in body
    assert "\\u000d\\u001b[2Krm -rf x \\u202e" in body and '"max_bytes": 5' in body


def test_oversized_request_is_refused_without_asking():
    fns, ran, asked = _wrapped()
    out, err = fns[RESTART.name]({"name": "x" * 9000})
    assert "Split it" in err and ran == asked == []


def test_unknown_mode_is_an_error():
    with pytest.raises(ValueError):
        Approver("none", None)


# -- refs --------------------------------------------------------------------

@pytest.fixture
def index(tmp_path):
    root = tmp_path / "index"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "config").write_text("kappa secret\n")
    (root / ".env").write_text("TOKEN=kappa\n")
    (root / "services.md").write_text("".join(f"row {i} kappa\n" for i in range(900)))
    (tmp_path / "outside.md").write_text("kappa outside\n")
    (root / "link.md").symlink_to(tmp_path / "outside.md")
    refs.set_refs([str(root)])
    yield refs.tools()[1]
    refs.clear()


def test_ref_read_windows_and_reports_the_rest(index):
    out, err = index["ref_read"]({"ref": "index", "path": "services.md"})
    assert err is None and out.startswith("1\trow 0 kappa")
    assert out.endswith("[lines 1-400 of 900; continue with offset=400]")
    out, _ = index["ref_read"]({"ref": "index", "path": "services.md",
                                "offset": 899})
    assert out == "900\trow 899 kappa"


@pytest.mark.parametrize("path", ["../outside.md", "link.md", ".env",
                                  ".git/config", "/etc/hosts", ""])
def test_ref_read_stays_inside_and_skips_hidden(index, path):
    out, err = index["ref_read"]({"ref": "index", "path": path})
    assert out == "" and err


def test_ref_grep_and_list_skip_hidden_files_and_links(index):
    out, _ = index["ref_grep"]({"pattern": "KAPPA"})
    assert "stopped at 100" in out
    assert "outside" not in out and "secret" not in out and "TOKEN" not in out
    assert index["ref_list"]({})[0].startswith("index/services.md (")
    assert index["ref_grep"]({"pattern": "("})[1].startswith("bad pattern")


def test_no_refs_means_no_tools(tmp_path):
    refs.clear()
    assert refs.tools() == ([], {})
    with pytest.raises(ValueError):
        refs.set_refs([str(tmp_path / "missing")])
