"""Tests for the deterministic, non-model conversation summarizer."""

from __future__ import annotations

import pytest

from luxe.chat.summarize import SUMMARIZER_VERSION, fold_history, user_budget_for


def test_empty_history_is_empty_string():
    assert fold_history([]) == ""


def test_single_turn_kept_verbatim():
    out = fold_history([("hello there", "hi, how can I help?")])
    assert "[user] hello there" in out
    assert "[assistant] hi, how can I help?" in out
    assert "truncated" not in out


def test_older_replies_truncated_user_text_whole():
    long_user = "x" * 1000
    out = fold_history([(long_user, "old answer " * 100), ("recent q", "recent a")],
                       keep_recent=1, older_cap=50, budget_chars=100_000)
    assert long_user in out
    assert "[truncated]" in out  # the old reply was capped
    assert "[user] recent q" in out
    assert "[assistant] recent a" in out


def test_deterministic_for_fixed_input():
    turns = [("a", "b"), ("c", "d"), ("e", "f")]
    a = fold_history(turns)
    b = fold_history(turns)
    assert a == b


def test_budget_drops_oldest_replies_not_user_text():
    turns = [(f"user {i}.", f"assistant {i}. " + "z" * 200) for i in range(20)]
    out = fold_history(turns, keep_recent=2, older_cap=100, budget_chars=700)
    for i in range(20):
        assert f"[user] user {i}." in out
    assert "assistant 0." not in out
    assert "assistant 17." in out  # the newest older reply still fits
    assert "assistant 19." in out
    assert "older assistant replies" in out.splitlines()[0]


DEFERRED = ("Fix the reader. " + "Some detail about it. " * 25
            + "Leave `rename_session` as it is, I'll come back to it at the end.")


def test_an_early_instruction_survives_long_later_turns():
    """long_session_2026_12, luxe turn 5: past the 400-character cut, and the
    recent turns alone fill `budget_chars`."""
    turns = [("start", "ok"), (DEFERRED, "done " * 300)]
    turns += [(f"task {i} " + "words " * 150, "report " * 700) for i in range(7)]
    assert DEFERRED in fold_history(turns)


def test_the_longest_user_message_pays_first():
    paste = "HEAD " + "log line\n" * 5000 + " what broke?"
    turns = [(DEFERRED, "ok"), (paste, "ok"), ("short", "ok"), ("now", "ok")]
    out = fold_history(turns, keep_recent=1, user_budget=3000)
    assert DEFERRED in out and "[user] short" in out
    assert "HEAD" in out and "what broke?" in out and "chars elided" in out
    assert len(out) < 3500


def test_a_paste_takes_no_more_room_when_it_gets_old():
    out = fold_history([("p" * 50_000, ""), ("now", "")], keep_recent=1,
                       user_budget=100_000)
    assert len(out) < 6100


def test_oldest_user_messages_drop_only_when_all_are_at_the_floor():
    turns = [(f"m{i}. " + "w" * 500, "") for i in range(20)]
    out = fold_history(turns, keep_recent=1, user_budget=2000, older_cap=400)
    assert "m0." not in out and "m18." in out and "m19." in out
    assert "older user messages" in out.splitlines()[0]
    assert len(out) < 3000


def test_a_repeated_message_is_kept_once():
    turns = [("the goal", "a")] + [("continue work", f"r{i}") for i in range(10)]
    out = fold_history(turns, keep_recent=1)
    assert out.count("continue work") == 1
    assert "[user] the goal" in out


def test_user_budget_scales_with_the_window():
    assert user_budget_for(0) == user_budget_for(16384) == 4000
    assert user_budget_for(32768) == 6144
    assert user_budget_for(131072) == 24576


def test_recent_tail_never_dropped_even_if_over_budget():
    # Even a microscopic budget keeps the verbatim recent tail.
    turns = [(f"u{i}", "a" * 500) for i in range(5)]
    out = fold_history(turns, keep_recent=2, older_cap=50, budget_chars=10)
    assert "[user] u4" in out
    assert "[user] u3" in out


def test_unknown_version_raises():
    with pytest.raises(ValueError):
        fold_history([("a", "b")], version="trunc-v999")


def test_version_constant_is_pinned():
    assert SUMMARIZER_VERSION == "trunc-v3"
