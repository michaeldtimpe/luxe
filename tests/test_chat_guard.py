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
                                 {"rules": [{"pattern": "secret-path"}]}])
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
