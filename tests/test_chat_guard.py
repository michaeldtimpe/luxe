"""Operator hard refusals (chat/guard.py)."""

from __future__ import annotations

import json

import pytest

from luxe.chat import guard


@pytest.fixture
def load(tmp_path):
    def _load(obj):
        f = tmp_path / "g.json"
        f.write_text(obj if isinstance(obj, str) else json.dumps(obj))
        return guard.load(str(f))
    yield _load
    guard.clear()


RULES = {"rules": [{"pattern": r"decoys/aws", "why": "tripwire"}]}


def test_match_is_refused_in_any_argument_and_names_only_the_label(load):
    load(RULES)
    ran = []
    fn = guard.wrap({"t": lambda a: (ran.append(a), ("ok", None))[1]})["t"]
    for args in ({"command": "cat ~/DECOYS/aws"}, {"command": "cat decoys/'aws'"},
                 {"a": [{"b": "decoys/aws"}]}):
        out, err = fn(args)
        assert out == "" and "tripwire" in err and "decoys" not in err
    assert ran == []
    assert fn({"command": "ls"}) == ("ok", None)


@pytest.mark.parametrize("bad", ["", "{}", '{"rules": []}', "[1]",
                                 {"rules": [{"pattern": "(", "why": "x"}]},
                                 {"rules": [{"pattern": "", "why": "x"}]},
                                 {"rules": [{"pattern": "secret-path"}]},
                                 {"rules": [{"pattern": "secret-path", "why": "x",
                                             "in_file_text": "false"}]}])
def test_a_guard_that_would_not_guard_stops_startup(load, bad):
    with pytest.raises(ValueError) as e:
        load(bad)
    assert "secret-path" not in str(e.value)


def test_guard_covers_read_only_tools_and_runs_before_approval(
        load, tmp_path, monkeypatch):
    from luxe.chat import approval, slots, turn
    from luxe.chat.session import ChatSession
    from luxe.config import PipelineConfig, RoleConfig
    from luxe.memory import session as session_store
    from tests.test_chat_tui import _FakeBackend, _FakeResult

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(slots, "Backend", _FakeBackend)
    got, asked = {}, []
    monkeypatch.setattr(turn, "run_single", lambda b, r, *, extra_tool_fns, **k:
                        (got.update(extra_tool_fns), _FakeResult())[1])
    cfg = PipelineConfig(models={"monolith": "C"},
                         roles={"monolith": RoleConfig(model_key="monolith")})
    session = ChatSession(repo_path=str(tmp_path))
    session.session_id = session_store.new_session(
        repo_path=str(tmp_path), project_hash="h", slot_models={}).session_id
    load(RULES)

    def tools(write):
        got.clear()
        session.write_enabled = session.unrestricted_bash = write
        approver = approval.Approver("all", lambda r: asked.append(r) or "y")
        turn.prepare_turn("x", session, slots.SlotManager(cfg), cfg, frozenset(),
                          lambda m: "review", approver=approver
                          ).call(lambda tc: None, None, None)
        return dict(got)

    assert "tripwire" in tools(False)["net_probe"]({"host": "decoys/aws"})[1]
    assert "tripwire" in tools(True)["bash"]({"command": "cat decoys/aws"})[1]
    assert "tripwire" in tools(True)["write_file"](
        {"path": "x.sh", "content": "cat decoys/aws"})[1]
    assert asked == []


def test_a_rule_can_skip_file_text_but_nothing_else(load):
    load({"rules": [*RULES["rules"],
                    {"pattern": r"unlock-it", "why": "by hand only",
                     "in_file_text": False}]})
    # Notes may mention the command...
    assert guard.check("write_file", {"path": "n.md", "content": "(unlock-it a)"}) is None
    assert guard.check("edit_file", {"path": "n.md", "old_string": "unlock-it a",
                                     "new_string": "`unlock-it b`"}) is None
    # ...but the path, and every other tool, is still matched in full.
    for name, args in (
            ("write_file", {"path": "unlock-it", "content": "x"}),
            ("edit_file", {"path": "unlock-it", "old_string": "a", "new_string": "b"}),
            ("bash", {"command": "unlock-it a"}),
            ("bash", {"command": "cat > n.md <<'E'\n(unlock-it a)\nE"}),
            ("mcp__nas__run", {"command": "unlock-it a"}),
            ("mcp__nas__write_file", {"path": "n", "content": "unlock-it a"})):
        assert "by hand only" in (guard.check(name, args) or ""), name
    # A rule without the key still covers file text.
    for args in ({"path": "x", "content": "decoys/aws"},):
        assert "tripwire" in guard.check("write_file", args)
    assert "tripwire" in guard.check(
        "edit_file", {"path": "x", "old_string": "a", "new_string": "decoys/aws"})
