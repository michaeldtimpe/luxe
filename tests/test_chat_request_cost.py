"""Pins what a chat turn sends before the user's first word.

The benchmark request is pinned byte-for-byte (test_golden_request.py); chat
changes too often for that, so this pins its COST: per surface the ordered tool
names, each schema's size, the system prompt, the injected hints and the totals.
A change that makes every turn dearer then shows up in review as a fixture diff.

Measured by scripts/request_cost.py through `prepare_turn`; the pinned
configuration and what is host-dependent are written into the fixture. When a
change is intended, regenerate and commit the fixture with it:

    PYTHONPATH=src python scripts/request_cost.py --write-golden
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).parents[1] / "scripts" / "request_cost.py"
_spec = importlib.util.spec_from_file_location("request_cost", _SCRIPT)
request_cost = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(request_cost)

_REGENERATE = ("If intended, regenerate and commit the fixture with the change:\n"
               "  PYTHONPATH=src python scripts/request_cost.py --write-golden")


def _golden() -> dict:
    return json.loads(request_cost.GOLDEN.read_text())


def _changes(expected: dict, actual: dict) -> list[str]:
    """What differs between two surface records, biggest question first: by how
    much did the request grow."""
    def delta(label: str, old: int, new: int) -> str:
        verb = "grew" if new > old else "shrank"
        return f"{label} {verb} by {abs(new - old)} chars ({old} -> {new})"

    out = [delta(key, expected[key], actual[key])
           for key in ("total_chars", "system_prompt_chars",
                       "first_user_message_chars", "tool_schema_chars")
           if expected[key] != actual[key]]
    for label, old, new in (
            ("tool", {t["name"]: t["chars"] for t in expected["tools"]},
             {t["name"]: t["chars"] for t in actual["tools"]}),
            ("hint", expected["hints"], actual["hints"])):
        for name in [*old, *(n for n in new if n not in old)]:
            if name not in old:
                out.append(f"{label} {name} added: +{new[name]} chars")
            elif name not in new:
                out.append(f"{label} {name} removed: -{old[name]} chars")
            elif old[name] != new[name]:
                out.append(delta(f"{label} {name}", old[name], new[name]))
    if not out and expected != actual:
        out.append("same sizes, but the tool order changed")
    return out


def _check(surface: str) -> None:
    changes = _changes(_golden()["surfaces"][surface],
                       request_cost.measure_chat(surface))
    if changes:
        pytest.fail(f"The `{surface}` request changed:\n  "
                    + "\n  ".join(changes) + "\n" + _REGENERATE, pytrace=False)


@pytest.mark.parametrize("surface", list(request_cost.CHAT_SURFACES))
def test_chat_request_cost(surface):
    _check(surface)


def test_fixture_covers_every_surface_and_states_its_configuration():
    golden = _golden()
    assert list(golden["surfaces"]) == list(request_cost.CHAT_SURFACES)
    for key, value in (("configuration", request_cost.CONFIGURATION),
                       ("host_dependent", request_cost.HOST_DEPENDENT),
                       ("not_in_configuration",
                        request_cost.NOT_IN_CONFIGURATION)):
        assert golden[key] == value, f"{key} is stale.\n{_REGENERATE}"


def test_a_longer_tool_description_fails_and_is_named(monkeypatch):
    """The guard has teeth, through the real builder."""
    from luxe import netdiag

    monkeypatch.setattr(netdiag, "_NET_PROBE_DESC",
                        netdiag._NET_PROBE_DESC + "x" * 100)
    with pytest.raises(pytest.fail.Exception) as failure:
        _check("chat")
    message = str(failure.value)
    assert "tool net_probe grew by 100 chars" in message
    assert "total_chars grew by 100 chars" in message
    assert "--write-golden" in message
