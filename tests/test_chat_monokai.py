"""The `monokai` theme: the palette, the TUI's Textual theme, `/theme`, and the
`luxe webui` default."""

from __future__ import annotations

import asyncio
import shlex

import pytest

pytest.importorskip("textual")

from luxe.chat import commands as cmd  # noqa: E402
from luxe.chat import theme  # noqa: E402
from luxe.chat import tui  # noqa: E402

# `_env` is autouse there, and so here: a temp HOME and a fake backend.
from tests.test_chat_tui import _env, _make_app  # noqa: E402, F401

# What a session without a theme choice had before `monokai` existed.
PLAIN_THEME = "textual-dark"
WEB_DRIVER = "textual.drivers.web_driver:WebDriver"


@pytest.fixture(autouse=True)
def _palette(monkeypatch, tmp_path):
    monkeypatch.setattr(theme, "_PREF_PATH", tmp_path / "theme")
    monkeypatch.delenv("LUXE_THEME", raising=False)
    monkeypatch.delenv("TEXTUAL_DRIVER", raising=False)
    theme.set_palette(None)
    yield
    theme.set_palette(None)


def test_palette_defines_every_role_and_no_faint_one():
    assert "monokai" in theme.list_palettes()
    roles = set().union(*(p for n, p in theme._PALETTES.items() if n != "monokai"))
    mine = theme._PALETTES["monokai"]
    assert roles <= set(mine)
    assert "#75715e" not in {colour for pair in mine.values() for colour in pair}


async def _look(app, pilot):
    await pilot.pause()
    return (app.theme, app.screen.styles.background.hex.lower(),
            app.query_one("#transcript").styles.background.hex.lower(),
            app.ansi_theme_dark)


def test_monokai_at_start(tmp_path):
    async def scenario():
        theme.set_palette("monokai")
        app = _make_app(tmp_path)
        async with app.run_test() as pilot:
            assert await _look(app, pilot) == (
                "luxe-monokai", "#272822", "#272822", tui._MONOKAI_ANSI)
    asyncio.run(scenario())


def test_no_choice_keeps_the_old_theme(tmp_path):
    async def scenario():
        app = _make_app(tmp_path)
        async with app.run_test() as pilot:
            name, screen, transcript, _ = await _look(app, pilot)
            assert name == PLAIN_THEME
            assert screen == "#121212" and transcript != screen
            assert not app.has_class("-luxe-monokai")
    asyncio.run(scenario())


def test_slash_theme_switches_live_both_ways(tmp_path):
    async def scenario():
        app = _make_app(tmp_path)
        async with app.run_test() as pilot:
            before = await _look(app, pilot)
            app._dispatch_line("/theme monokai")
            await app.workers.wait_for_complete()
            assert theme.active_palette() == "monokai"
            assert (await _look(app, pilot))[:2] == ("luxe-monokai", "#272822")
            app._dispatch_line("/theme auto")
            await app.workers.wait_for_complete()
            assert theme.active_palette() == "auto"
            assert await _look(app, pilot) == before
    asyncio.run(scenario())


@pytest.mark.parametrize("served", [True, False])
def test_slash_theme_saves_only_in_a_terminal(tmp_path, monkeypatch, served):
    if served:
        monkeypatch.setenv("TEXTUAL_DRIVER", WEB_DRIVER)
    printed: list = []

    class Console:
        def print(self, *args, **_kwargs):
            printed.extend(str(a) for a in args)

    app = _make_app(tmp_path)
    ctx = app.controller.command_context(Console(), reader=lambda *a: "")
    cmd.dispatch("/theme monokai", ctx)
    assert theme.active_palette() == "monokai"
    assert theme.load_preference() == (None if served else "monokai")
    assert ("not saved" in " ".join(printed)) is served


def _theme_of(command: str) -> str | None:
    """What `luxe chat` would start with, given that child command line."""
    from luxe.cli.chat import chat_cmd
    from luxe.chat.launch import _resolve_theme_name

    argv = shlex.split(command)
    ctx = chat_cmd.make_context("chat", argv[argv.index("chat") + 1:])
    return _resolve_theme_name(ctx.params["theme_name"])


def _commands(extra: tuple[str, ...] = ()) -> list[str]:
    """The three children of `luxe webui`: local port, guest, owner device."""
    from luxe.cli import webui

    class Record:
        session_id = "abc123"

    return [webui._session_command("chat", None, extra),
            webui._gated_session_command(Record, "guest", extra),
            webui._gated_session_command(Record, "owner", extra)]


def test_webui_children_start_in_monokai_over_the_saved_preference():
    theme.save_preference("cool")
    assert [_theme_of(c) for c in _commands()] == ["monokai"] * 3


def test_the_operator_choice_wins(monkeypatch):
    assert [_theme_of(c) for c in _commands(("--theme", "mono"))] == ["mono"] * 3
    monkeypatch.setenv("LUXE_THEME", "warm")
    assert [_theme_of(c) for c in _commands()] == ["warm"] * 3


def test_a_terminal_session_is_untouched():
    from luxe.chat.launch import _resolve_theme_name

    assert _resolve_theme_name(None) == "auto"
    theme.save_preference("cool")
    assert _resolve_theme_name(None) == "cool"
