"""A click or a tap never takes typing away from the input line: not in the
chat screen, not in the approval box. The scroll keys keep working."""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("textual")

from textual import events  # noqa: E402
from textual.widgets import Input, RichLog  # noqa: E402

from luxe.chat import tui  # noqa: E402

# `_env` is autouse there, and so here: a temp HOME and a fake backend.
from tests.test_chat_tui import _env, _make_app  # noqa: E402, F401


def _run(tmp_path, scenario):
    async def go():
        app = _make_app(tmp_path)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            for i in range(200):
                app.write(f"line {i}")
            await pilot.pause()
            await scenario(app, pilot, app.query_one("#transcript", RichLog),
                           app.query_one("#prompt", Input))
    asyncio.run(go())


@pytest.mark.parametrize("where", ["#transcript", "#status", "#generating",
                                   "#transcript > ScrollBar"])
def test_typing_after_a_click_lands_in_the_input(tmp_path, where):
    async def scenario(app, pilot, log, box):
        if where == "#generating":
            app.query_one(where).display = True     # only shown during a turn
            await pilot.pause()
        if where == "#transcript > ScrollBar":
            await pilot.click(offset=(log.region.right - 1, log.region.y + 2))
        else:
            await pilot.click(where)
        await pilot.press("h", "i")
        assert box.value == "hi", f"focused after the click: {app.focused!r}"

    _run(tmp_path, scenario)


def test_paste_after_a_click_makes_the_chip(tmp_path):
    async def scenario(app, pilot, log, box):
        await pilot.click("#transcript")
        app.post_message(events.Paste("one\r\ntwo"))
        await pilot.pause()
        assert box.value == "[pasted 2 lines]"
        assert app._paste_chunks == [(box.value, "one\ntwo")]

    _run(tmp_path, scenario)


@pytest.mark.parametrize("clicked", [False, True])
def test_scroll_keys_and_wheel(tmp_path, clicked):
    async def scenario(app, pilot, log, box):
        if clicked:
            await pilot.click("#transcript")

        async def y():
            await pilot.wait_for_scheduled_animations()
            await pilot.pause()
            return log.scroll_offset.y

        end = await y()
        assert end == log.max_scroll_y > 0
        for key in ("pageup", "shift+up"):
            before = await y()
            await pilot.press(key)
            assert await y() < before, key
        for key in ("shift+down", "pagedown"):
            before = await y()
            await pilot.press(key)
            assert await y() > before, key
        await pilot.press("home")
        assert await y() == 0
        await pilot.press("end")
        assert await y() == end
        await pilot._post_mouse_events([events.MouseScrollUp], "#transcript")
        assert await y() < end
        await pilot._post_mouse_events([events.MouseScrollDown], "#transcript")
        assert await y() == end

    _run(tmp_path, scenario)


def test_home_and_end_move_the_cursor_in_a_typed_line(tmp_path):
    async def scenario(app, pilot, log, box):
        end = log.scroll_offset.y
        await pilot.press("a", "b", "home")
        assert box.cursor_position == 0 and log.scroll_offset.y == end
        await pilot.press("end")
        assert box.cursor_position == 2

    _run(tmp_path, scenario)


class _Request:
    tool, choices = "bash", "[y]es / [n]o"
    body = "\n".join(f"echo {i}" for i in range(100))


def test_approval_box_keeps_its_answer_line(tmp_path):
    async def scenario(app, pilot, log, box):
        await app.push_screen(tui.ApprovalScreen(_Request()))
        await pilot.pause()
        screen = app.screen
        body = screen.query_one("#approval_body")
        await pilot.click("#approval_body")
        await pilot.press("y")
        assert screen.query_one("#prompt_input", Input).value == "y", repr(app.focused)
        await pilot.press("pagedown")
        await pilot.wait_for_scheduled_animations()
        await pilot.pause()
        assert body.scroll_offset.y > 0
        assert box.value == ""

    _run(tmp_path, scenario)


def test_ctx_slider_keeps_its_keys_after_a_click(tmp_path):
    async def scenario(app, pilot, log, box):
        picked: list = []
        await app.push_screen(tui.CtxScreen(32768, 131072), picked.append)
        await pilot.pause()
        await pilot.click("#ctx_bar")
        await pilot.press("right", "enter")
        await pilot.pause()
        assert picked == ["64K"] and box.value == ""
        await pilot.press("h")
        assert box.value == "h"

    _run(tmp_path, scenario)
