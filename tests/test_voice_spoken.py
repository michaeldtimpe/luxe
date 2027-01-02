"""`spoken(text, limit)`: the words read aloud for a reply. Every secret here
is FAKE."""

from __future__ import annotations

import builtins
import os
import subprocess
import time

import pytest

import luxe.secrets as secrets
from luxe.voice.spoken import spoken

FAKE = "abcdef1234567890-fake"
CODE = "There is code on screen."
TABLE = "There is a table on screen."
REST = "The rest is on screen."


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    monkeypatch.setattr(secrets, "SECRETS_PATH", tmp_path / "absent.env")
    for k in [k for k in os.environ if secrets.is_secret_name(k)]:
        monkeypatch.delenv(k)
    secrets.clear_cache()
    yield
    secrets.clear_cache()


def flat(text: str) -> str:
    return " ".join(spoken(text).split())


@pytest.mark.parametrize("reply, said", [
    ("The test passes now.", "The test passes now."),
    ("no end punctuation", "no end punctuation."),
    ("Run this:\n\n```sh\nrm -r build\n```\n\nThen retry.",
     f"Run this. {CODE} Then retry."),
    ("```\na\n```\n\n~~~py\nb\n~~~\n```\nc\n```\nDone.", f"{CODE} Done."),
    ("````\n```\nstill code\n````\nDone.", f"{CODE} Done."),
    ("Before.\n```\nunclosed\nmore", f"Before. {CODE}"),
    ("> ```\n> x = 1\n> ```", CODE),
    ("Results:\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\nGood.",
     f"Results. {TABLE} Good."),
    ("a | b\n--|--\n1 | 2", TABLE),
    ("See [the guide](https://example.com/g) first.", "See the guide first."),
    ("See https://example.com/a?b=1.", "See a link."),
    ("See <https://example.com> now.", "See a link now."),
    ("I edited src/luxe/voice/spoken.py today.", "I edited spoken.py today."),
    ("Look in /etc/example/hosts, then ~/notes/todo.md:12.",
     "Look in hosts, then todo.md."),
    ("Edit `src/luxe/voice/a_very_long_module_name.py` now.",
     "Edit a_very_long_module_name.py now."),
    ("Read and/or write at 24/7.", "Read and/or write at 24/7."),
    ("Call `__init__` with `*args`.", "Call __init__ with *args."),
    ("Run `python -m pytest tests -q -k voice --maxfail=1` again.",
     "Run a command again."),
    ("Fixed in 835041c0 and `aa0c71a3`.", "Fixed in a commit and a commit."),
    ("It took 1000000 tokens.", "It took 1000000 tokens."),
    ("# Summary\n\n- **first** item\n- _second_ item!\n  continued\n1. third",
     "Summary. first item. second item! continued. third."),
    ("Title\n=====\n\n> quoted *words*\n\n---\n\n* [x] done",
     "Title. quoted words. done."),
    ("Done \u2705 \U0001F389\U0001F44D\U0001F3FD at 20\u00b0C.\x07",
     "Done at 20\u00b0C."),
    ("a  snake_case_name\t\there", "a snake_case_name here."),
    ("![a chart](x.png)\n\n[1]: https://example.com/ref", "a chart."),
])
def test_a_reply_as_said(reply, said):
    assert flat(reply) == said


def test_the_first_sentence_is_its_own_paragraph():
    assert spoken("It works. I ran it, e.g. twice. All good.") == (
        "It works.\n\nI ran it, e.g. twice. All good.")
    assert spoken("# Done\n\n- one\n- two") == "Done.\n\none. two."
    assert "\n" not in spoken("Only one\nsentence here.")


def test_a_known_secret_is_not_said(monkeypatch):
    monkeypatch.setenv("FAKE_TEST_TOKEN", FAKE)
    for reply in (f"The token is {FAKE}.", f"The token is `{FAKE}`.",
                  f"The token is {FAKE[:6]}**{FAKE[6:]}**.",
                  f"The token is {FAKE[:6]}\u200b{FAKE[6:]}."):
        assert flat(reply) == "The token is a redacted value.", reply


def test_a_secret_across_the_work_bound_is_not_said(monkeypatch):
    monkeypatch.setenv("FAKE_TEST_TOKEN", FAKE)
    head = "```\n" + "x" * (200_000 - 14) + "\n```\n"
    said = spoken(head + FAKE + " end")
    assert "abcdef" not in said


def test_the_cap_cuts_at_a_sentence():
    reply = " ".join(f"Sentence number {i} is here." for i in range(60))
    said = spoken(reply, limit=100)
    assert said == ("Sentence number 0 is here.\n\nSentence number 1 is here. "
                    f"Sentence number 2 is here. {REST}")
    long = spoken(reply, limit=600)
    assert long.endswith(f"here. {REST}")
    assert len(long) <= 600 + len(REST) + 2
    assert REST not in spoken(reply) and "number 59 is" in spoken(reply)


def test_a_long_reply_is_said_whole_and_quickly():
    part = "## Step\n\nThe **build** passed in src/a/b.py.\n\n```\nx = 1\n```\n\n"
    reply = part * (50_000 // len(part) + 1)
    assert len(reply) >= 50_000
    start = time.monotonic()
    said = spoken(reply)
    assert time.monotonic() - start < 1
    count = reply.count("## Step")
    assert " ".join(said.split()) == " ".join(
        [f"Step. The build passed in b.py. {CODE}"] * count)


def test_one_sentence_longer_than_the_cap_is_cut_at_a_word():
    assert spoken("word " * 100, limit=22) == f"word word word word.\n\n{REST}"


def test_text_past_the_work_bound_is_announced():
    assert flat("Start.\n```\n" + "x\n" * 150_000 + "```") == (
        f"Start. {CODE} {REST}")
    said = spoken("Word here. " * 30_000)
    assert said.endswith(f"Word here. {REST}") or said.endswith(f". {REST}")
    assert 190_000 < len(said) < 201_000


@pytest.mark.parametrize("reply", [
    "", "   \n\t\n", "---", "***\n\n___", "\U0001F389", "\x00\x01\x02", "#",
    "- \n- ", "> ",
])
def test_nothing_to_say_is_empty(reply):
    assert spoken(reply) == ""


@pytest.mark.parametrize("reply", [
    "a" * 5_000_000, "word. " * 500_000, "`" * 250_000, "*" * 199_999 + " x",
    "_" * 250_000, "_" * 199_000 + " x", "[" * 250_000, "[a](" * 60_000,
    "<" * 250_000, "| " * 120_000, "#" * 250_000, "# " + " " * 250_000 + "x",
    "x" + " " * 250_000 + "|-", "- " * 120_000, "`a " * 70_000,
    "." * 250_000, "a/" * 120_000, "```\n" * 60_000, "\ud800 half \udfff",
    bytes(range(256)).decode("latin-1") * 900, "> " * 120_000,
    ".)" * 120_000, ":1" * 120_000 + "/x", "a-" * 120_000, "a\n\n" * 80_000,
    "- a\n" * 60_000, "https://" * 30_000, "(" * 250_000, "<a " * 70_000,
], ids=lambda r: f"{r[:8]!r}x{len(r)}")
def test_it_never_raises_and_the_work_is_bounded(reply):
    start = time.monotonic()
    said = spoken(reply)
    assert time.monotonic() - start < 3
    assert isinstance(said, str) and len(said) < 700_000
    said.encode("utf-8")


def test_a_redaction_that_fails_says_nothing(monkeypatch):
    def boom(text):
        raise RuntimeError("no")
    monkeypatch.setattr(secrets, "redact", boom)
    assert spoken("Hello there.") == ""


def test_it_is_pure(monkeypatch):
    def touched(*a, **k):
        raise AssertionError("I/O")
    spoken("warm up")
    with monkeypatch.context() as m:
        m.setattr(builtins, "open", touched)
        for name in ("Popen", "run", "check_output", "call"):
            m.setattr(subprocess, name, touched)
        m.setattr(os, "system", touched)
        said = spoken("See a/b/c.py and `ls`.\n```\nx\n```")
    assert said == f"See c.py and ls.\n\n{CODE}"


def test_the_word_commit_before_a_hash_is_not_said_twice():
    assert spoken("It was fixed in commit 7ed3b4c1 yesterday.") == \
        "It was fixed in a commit yesterday."

