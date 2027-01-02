"""The rules of spoken replies for one session: what is spoken, what paid needs, when it stops.

Real fake programs (`tests/test_voice_player.py`), so a "paid command runs" here is a process."""

from __future__ import annotations

import logging
import sys
import time

import pytest

from luxe import ephemeral
from luxe.config import VoiceEngine, VoiceSite
from luxe.voice import control as control_mod
from luxe.voice.control import VoiceControl, VoiceRefused, usd
from tests.test_voice_player import (  # noqa: F401 (the fixtures are used by name)
    MARKER,
    Fakes,
    alive,
    fakes,
    hard_timeout,
    text_is_never_logged,
    until,
)

SESSION = "session-0001"


def make_site(fakes, free="ok", paid="ok", *, keeps="content", price=1.0, cap=None, check=None,  # noqa: F811
              with_paid=True) -> VoiceSite:
    voices = {"female": "Ava", "male": "Max"}
    return VoiceSite(
        free=VoiceEngine(command=(*fakes.argv(free), "free", "{voice}", "{session}"), voices=voices),
        paid=VoiceEngine(command=(*fakes.argv(paid), "paid", "{voice}", "{session}"), voices=voices,
                         service="Example Speech", usd_per_1k_chars=price, max_usd_per_session=cap,
                         check_command=tuple(check or (sys.executable, "-c", "")))
        if with_paid else None,
        keeps=keeps)


@pytest.fixture(autouse=True)
def _not_ephemeral():
    ephemeral._reset_for_tests()
    yield
    ephemeral._reset_for_tests()


@pytest.fixture
def control(fakes):  # noqa: F811
    made = []

    def make(site=None, **kw) -> VoiceControl:
        kw.setdefault("session_id", lambda: SESSION)
        made.append(VoiceControl(site or make_site(fakes), **kw))
        return made[-1]
    yield make
    for one in made:
        one.close()


def engines(fakes) -> list[str]:  # noqa: F811
    """"free"/"paid" for each program run, oldest first."""
    by_time = sorted(fakes.folder.glob("*.start"), key=lambda p: p.stat().st_mtime_ns)
    return [fakes.records("start")[int(p.stem)]["argv"][3] for p in by_time]


def say(voice, fakes, text):  # noqa: F811
    """Speak and wait for the end."""
    started = voice.speak_reply(text)
    if started:
        until(lambda: not voice._player.speaking, "the utterance ended")
        time.sleep(0.05)        # the callback runs just after
    return started


def go_paid(voice):
    assert voice.confirm_paid("yes")
    return voice.turn_on(paid=True)


# --- free ---------------------------------------------------------------------------

def test_off_says_nothing_and_on_speaks_the_cleaned_text(control, fakes):  # noqa: F811
    voice = control()
    assert not say(voice, fakes, "**Hi** there") and voice.segment == ""
    assert voice.turn_on() == "voice is on: female, free"
    assert say(voice, fakes, "**Hi** there.")
    assert list(fakes.records("text").values()) == ["Hi there."]
    (start,) = fakes.records("start").values()
    assert start["argv"][3:] == ["free", "Ava", SESSION]
    assert voice.segment == "voice free" and voice.paid_chars == 0
    voice.turn_off()
    assert not say(voice, fakes, "more")
    assert len(fakes.records("start")) == 1


def test_the_gender_is_kept_until_another_is_named(control, fakes):  # noqa: F811
    voice = control()
    voice.turn_on("male")
    assert voice.turn_on() == "voice is on: male, free"
    say(voice, fakes, "one")
    assert "Max" in next(iter(fakes.records("start").values()))["argv"]


def test_stop_ends_the_utterance_and_leaves_voice_on(control, fakes):  # noqa: F811
    voice = control(make_site(fakes, "slow"))
    voice.turn_on()
    assert voice.speak_reply("a long story")
    (pid,) = fakes.wait_start()
    voice.cancel()
    until(lambda: not alive(pid), "the program ended")
    time.sleep(0.1)
    assert voice.on and voice.take_notices() == []      # a stop is not a failure


def test_an_empty_reply_runs_nothing(control, fakes):  # noqa: F811
    voice = control()
    voice.turn_on()
    assert not voice.speak_reply("") and not voice.speak_reply("  \n")
    assert fakes.records("start") == {}


@pytest.mark.parametrize("kw,needle", [
    ({"served": True}, "no voice yet"), ({"site": None}, "`voice:`")])
def test_refusals_construct_no_player(fakes, monkeypatch, kw, needle):  # noqa: F811
    monkeypatch.setattr(control_mod, "Player", lambda: pytest.fail("a player was constructed"))
    voice = VoiceControl(**{"site": make_site(fakes), **kw})
    with pytest.raises(VoiceRefused, match=needle) as e:
        voice.turn_on()
    assert "\n" not in str(e.value) and needle in voice.status_line()
    voice.cancel()
    voice.close()


# --- paid ---------------------------------------------------------------------------

def test_paid_needs_the_section_the_permission_and_a_typed_yes(control, fakes):  # noqa: F811
    with pytest.raises(VoiceRefused, match="voice.paid"):
        control(make_site(fakes, with_paid=False)).turn_on(paid=True)
    with pytest.raises(VoiceRefused, match="not available"):
        go_paid(control(paid_allowed=False))
    voice = control()
    for answer in ("", "y", "YES", "yes please", "no"):
        assert not voice.confirm_paid(answer)
        with pytest.raises(VoiceRefused, match="typed yes"):
            voice.turn_on(paid=True)
    assert not voice.on
    assert go_paid(voice) == "voice is on: female, paid"
    say(voice, fakes, "hello")
    assert engines(fakes) == ["paid"]


def test_the_question_names_service_price_budget_and_where_the_text_goes(control, fakes):  # noqa: F811
    asked = control(make_site(fakes, price=0.015, cap=4)).paid_question()
    for needle in ("Example Speech", "$0.015 per 1,000", "$4.00", "leaves this machine", "yes"):
        assert needle in asked


def test_the_key_check_gives_one_reason_and_sees_no_secret(control, fakes, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_TEST_TOKEN", "abcdef1234567890-fake")
    script = "import os; print('no key' if 'FAKE_TEST_TOKEN' not in os.environ else 'LEAK'); print('x'); exit(3)"
    assert control(make_site(fakes, check=(sys.executable, "-c", script))).check_paid() == "no key"
    assert control().check_paid() is None
    assert "could not be started" in control(make_site(fakes, check=("/nonexistent/x",))).check_paid()
    monkeypatch.setattr(control_mod, "CHECK_TIMEOUT_S", 0.3)
    assert "did not finish" in control(make_site(fakes, check=fakes.argv("sleep"))).check_paid()
    until(lambda: not fakes.living(), "the check program is gone")


def test_resume_makes_it_free_and_asks_again(control):
    voice = control()
    go_paid(voice)
    assert voice.forget_paid() and not voice.forget_paid()
    assert voice.segment == "voice free"
    with pytest.raises(VoiceRefused, match="typed yes"):
        voice.turn_on(paid=True)


# --- the voice budget ------------------------------------------------------------------

def test_the_reply_that_would_pass_the_budget_is_spoken_free(control, fakes):  # noqa: F811
    voice = control(make_site(fakes, price=1.0), budget_usd=0.01)       # ten characters
    go_paid(voice)
    say(voice, fakes, "1234567.")
    assert voice.segment == "voice paid ~$0.01/$0.01"
    say(voice, fakes, "abc.")
    say(voice, fakes, "efg.")
    assert engines(fakes) == ["paid", "free", "free"]
    assert voice.paid_chars == 8 and voice.segment == "voice free"
    (line,) = voice.take_notices()                                      # said once
    assert "voice is free from here" in line and "$0.01" in line
    voice.set_budget(25)
    voice.turn_on(paid=True)                                            # confirmed already
    say(voice, fakes, "abc.")
    assert engines(fakes)[-1] == "paid" and voice.paid_chars == 12


def test_a_cut_off_utterance_counts_in_full(control, fakes):  # noqa: F811
    voice = control(make_site(fakes, paid="slow"))
    go_paid(voice)
    voice.speak_reply("1234.")
    fakes.wait_start()
    voice.cancel()
    assert voice.paid_chars == 5 and voice.spent_usd == pytest.approx(0.005)


def test_where_the_budget_comes_from(control, fakes):  # noqa: F811
    assert control().budget_usd == 10.0
    site = make_site(fakes, cap=4)
    assert control(site).budget_usd == 4
    voice = control(site, budget_usd=7)
    assert voice.budget_usd == 7
    voice.set_budget(25)
    assert voice.budget_usd == 25
    with pytest.raises(VoiceRefused):
        control(paid_allowed=False).set_budget(99)
    assert (usd(0.0101), usd(0.02), usd(0)) == ("$0.02", "$0.02", "$0.00")


def test_a_used_up_budget_refuses_before_asking(control):
    voice = control(budget_usd=0)
    with pytest.raises(VoiceRefused, match="/budget voice"):
        voice.refuse_paid()


# --- failures ------------------------------------------------------------------------

def test_three_failures_in_a_row_turn_voice_off(control, fakes):  # noqa: F811
    voice = control(make_site(fakes, "line3"))
    voice.turn_on()
    for _ in range(3):
        assert voice.on
        say(voice, fakes, MARKER)
    shown = voice.take_notices()
    assert not voice.on and len(shown) == 2             # the message once, then that it is off
    assert "failed 3 times" in shown[1]
    assert not voice.speak_reply("x")


def test_a_success_in_between_starts_the_count_again(control, fakes):  # noqa: F811
    voice = control(make_site(fakes, "exit3"))
    voice.turn_on()
    bad, good = voice.site, make_site(fakes, "ok")
    for site in (bad, bad, good, bad, bad):
        voice.site = site
        say(voice, fakes, "x")
    assert voice.on


def test_a_program_message_is_shown_once_and_never_logged_or_kept(control, fakes, caplog):  # noqa: F811
    shown = []
    voice = control(make_site(fakes, "line"))
    voice.notify = shown.append
    voice.turn_on()
    say(voice, fakes, MARKER)
    say(voice, fakes, MARKER)
    assert len([s for s in shown if "no such voice" in s]) == 1
    text = "\n".join(logging.Formatter().format(r) for r in caplog.records)
    assert "no such voice" not in text
    assert "no such voice" not in repr(vars(voice))


def test_a_front_end_that_is_gone_does_not_break_the_player(control, fakes):  # noqa: F811
    voice = control(make_site(fakes, "line3"))
    voice.notify = lambda line: 1 / 0
    voice.turn_on()
    assert say(voice, fakes, "x") and say(voice, fakes, "y")


# --- ephemeral --------------------------------------------------------------------------

@pytest.mark.parametrize("keeps", ["content", ""])
def test_ephemeral_refuses_a_program_that_keeps_the_text(control, fakes, keeps):  # noqa: F811
    voice = control(make_site(fakes, keeps=keeps))
    voice.turn_on()                     # fine before
    ephemeral.enable()
    with pytest.raises(VoiceRefused, match="voice.keeps"):
        voice.turn_on()
    assert not voice.speak_reply("hello") and not voice.on      # `/ephemeral on` came later
    assert "voice.keeps" in voice.take_notices()[0]
    assert fakes.records("start") == {}


@pytest.mark.parametrize("keeps,notices", [("metadata", 1), ("none", 0)])
def test_ephemeral_with_less_kept(control, fakes, keeps, notices):  # noqa: F811
    ephemeral.enable()
    voice = control(make_site(fakes, keeps=keeps))
    voice.turn_on()
    voice.turn_on()
    say(voice, fakes, "one")
    say(voice, fakes, "two")
    assert len(voice.take_notices()) == notices
    ids = {start["argv"][5] for start in fakes.records("start").values()}
    assert len(ids) == 1 and SESSION not in ids
