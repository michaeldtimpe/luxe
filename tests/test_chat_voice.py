"""Spoken replies in a real chat session: which turns speak, what stops it, and the two budgets.

Real turns through the line REPL and the TUI with a scripted backend, and a fake speak program that
records what it was given. `lines()` generators run between prompts, so they can wait and look."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from click.testing import CliRunner
from textual.widgets import Input

import luxe.chat as chat_pkg
from luxe import cli as cli_mod
from luxe import ephemeral
from luxe.chat import commands as cmd
from luxe.chat import cost as cost_mod
from luxe.chat import launch
from luxe.chat import notes as notes_mod
from luxe.chat import repl as repl_mod
from luxe.chat import slots as slots_mod
from luxe.chat import tui as tui_mod
from luxe.chat.controller import ChatController, StartupFlags
from luxe.chat.session import ChatSession
from luxe.chat.status import StatusState, _seg_text, fields
from luxe.chat.tui import ChatApp, PromptScreen, TuiSink
from luxe.config import load_config
from luxe.voice import control as control_mod
from luxe.voice.control import VoiceControl
from tests.test_chat_approval_frontends import _take_tty
from tests.test_chat_backends import _or_cfg
from tests.test_chat_frontend_robustness import (  # noqa: F401 (_env is autouse)
    _cfg,
    _console,
    _ctx,
    _env,
    _reader,
)
from tests.test_chat_headless import _Script, _world  # noqa: F401 (_world is autouse)
from tests.test_voice_control import engines, make_site
from tests.test_voice_player import (  # noqa: F401 (the fixtures are used by name)
    MARKER,
    alive,
    fakes,
    hard_timeout,
    text_is_never_logged,
    until,
)

ROOT = Path(__file__).resolve().parents[1]


class Chat:
    """One line-REPL session. `chat.ctl` is its controller, `chat.out` what it printed."""

    def __init__(self, tmp_path, monkeypatch):
        self.repo, self.cfg, self.ctl, self.out = str(tmp_path / "repo"), _cfg(), None, ""
        self.mp = monkeypatch
        real = ChatController.build.__func__

        def build(cls, *a, **kw):
            self.ctl = real(cls, *a, **kw)
            return self.ctl
        monkeypatch.setattr(ChatController, "build", classmethod(build))

    def answers(self, *texts):
        """What the model says, one per turn (an exception is raised instead)."""
        _Script.steps[:] = [t if isinstance(t, BaseException) else ([t], []) for t in texts]

    def types_at_the_question(self, answer):
        asked = []
        self.mp.setattr(repl_mod.LineSink, "ask",
                        lambda _self, question: asked.append(question) or answer)
        return asked

    def run(self, lines, **flags):
        console, out = _console()
        repl_mod.run_chat_repl(self.cfg, self.repo, frozenset(), console=console,
                               flags=StartupFlags(keep_loaded=True, **flags),
                               reader=_reader(lines() if callable(lines) else lines),
                               infer_task_type=lambda m: "review")
        self.out = out.getvalue()
        return self.out

    def spoken(self):
        """Wait until nobody speaks."""
        until(lambda: self.ctl.voice._player is None or not self.ctl.voice._player.speaking,
              "silence")
        time.sleep(0.05)


@pytest.fixture
def chat(tmp_path, monkeypatch, fakes):  # noqa: F811
    made = Chat(tmp_path, monkeypatch)
    made.cfg._voice = make_site(fakes)
    return made


def said(fakes) -> list[str]:  # noqa: F811
    return sorted(fakes.records("text").values())


# --- what is spoken --------------------------------------------------------------------

def test_a_turn_is_spoken_while_voice_is_on(chat, fakes):  # noqa: F811
    chat.answers("**One** is done.", "Two.")

    def lines():
        yield "/voice on"
        yield "go"
        chat.spoken()
        yield "/voice off"
        yield "go on"
        chat.spoken()
    out = chat.run(lines)
    assert said(fakes) == ["One is done."]
    assert "voice is on: female, free" in out and "voice is off" in out


def test_voice_stop_ends_the_utterance_and_voice_stays_on(chat, fakes):  # noqa: F811
    chat.cfg._voice = make_site(fakes, "slow")

    def lines():
        yield "/voice on male"
        yield "go"
        fakes.wait_start()
        assert chat.ctl.voice._player.speaking
        # The Enter itself stops it on this front end; the command is the same call.
        yield "/voice stop"
        until(lambda: not fakes.living(), "the program ended")
        assert chat.ctl.voice.on
    assert "stopped" in chat.run(lines)
    assert "Max" in next(iter(fakes.records("start").values()))["argv"]


def test_voice_stop_by_itself_stops(fakes):  # noqa: F811
    voice = VoiceControl(make_site(fakes, "slow"), session_id=lambda: "s1")
    ctx = _ctx(voice=voice)
    cmd.dispatch("/voice on", ctx)
    voice.speak_reply("a story")
    fakes.wait_start()
    cmd.dispatch("/voice stop", ctx)
    until(lambda: not fakes.living(), "the program ended")
    assert voice.on
    voice.close()


def test_the_next_turn_cuts_the_last_one_off(chat, fakes):  # noqa: F811
    """`run_turn` itself, not only the Enter before it."""
    chat.cfg._voice = make_site(fakes, "slow")
    chat.answers("one", "two")
    console, _ = _console()
    ctl = ChatController.build(chat.cfg, chat.repo, frozenset(), flags=StartupFlags(),
                               on_status=lambda m: None, infer_task_type=lambda m: "review")
    ctl.start()
    ctl.command_context(console, reader=lambda *a: "")
    sink = repl_mod.LineSink(ctl, console)
    ctl.voice.turn_on()
    ctl.run_turn("go", sink)
    (first,) = fakes.wait_start()
    answer = _Script.chat

    def after_silence(self, *a, **kw):
        until(lambda: not alive(first), "the first ended before the model was asked")
        return answer(self, *a, **kw)
    chat.mp.setattr(_Script, "chat", after_silence)
    assert not ctl.run_turn("go", sink).crashed
    fakes.wait_start(2)
    ctl.voice.close()
    assert not fakes.living()


@pytest.mark.parametrize("end", ["/quit", None])
def test_quit_stops_speech_before_anything_else(chat, fakes, end):  # noqa: F811
    chat.cfg._voice = make_site(fakes, "slow")
    order = []
    chat.mp.setattr(notes_mod, "run_session_notes", lambda *a, **k: order.append(fakes.living()))

    def lines():
        yield "/voice on"
        yield "go"
        fakes.wait_start()
        if end:
            yield end
    chat.run(lines)
    assert order == [[]] and not fakes.living()


@pytest.mark.parametrize("answer", ["", KeyboardInterrupt(), RuntimeError("boom")],
                         ids=["empty", "interrupted", "crashed"])
def test_nothing_is_spoken_for_a_turn_without_a_finished_reply(chat, fakes, answer):  # noqa: F811
    chat.answers(answer, answer, answer)
    chat.run(["/voice on", "go", "/voice"])
    assert fakes.records("start") == {} and "voice is on" in chat.out


def test_nothing_is_spoken_for_an_aborted_or_refused_turn(chat, fakes, monkeypatch):  # noqa: F811
    from luxe.backend import BackendError
    chat.answers(*[BackendError("the server is gone")] * 4)
    chat.run(["/voice on", "go"])
    assert fakes.records("start") == {}
    monkeypatch.setattr(cost_mod, "refusal", lambda session, slots: "spend cap reached")
    chat.answers("hello")
    assert "spend cap reached" in chat.run(["/voice on", "go"])
    assert fakes.records("start") == {} and len(_Script.steps) == 1


def test_a_goal_speaks_only_its_last_round(chat, fakes):  # noqa: F811
    chat.answers("first round", "second round", "last round LUXE_GOAL_DONE", "notes at exit")

    def lines():
        yield "/voice on"
        yield "/goal tidy up"
        chat.spoken()
    chat.run(lines, start_write=True)
    assert "goal round 3/" in chat.out
    assert said(fakes) == ["last round."]


@pytest.mark.parametrize("last,spoken", [
    ("All green.\nLUXE_GOAL_DONE", ["All green."]),
    ("LUXE_GOAL_DONE", ["The assistant says the goal is done."]), ("", []),
    (RuntimeError("boom"), [])])
def test_the_last_round_of_a_goal(chat, fakes, last, spoken):  # noqa: F811
    chat.answers("first", last)
    console, _ = _console()
    ctl = ChatController.build(chat.cfg, chat.repo, frozenset(), flags=StartupFlags(),
                               on_status=lambda m: None, infer_task_type=lambda m: "review")
    ctl.start()
    ctl.command_context(console, reader=lambda *a: "")
    sink = repl_mod.LineSink(ctl, console)
    ctl.voice.turn_on()
    ctl.session.goal, ctl.session.goal_active, ctl.session.goal_max_rounds = "tidy", True, 2
    ctl.run_goal(sink)
    chat.spoken()
    ctl.voice.close()
    assert said(fakes) == spoken


# --- failures: shown, never kept ----------------------------------------------------------

def test_failures_are_held_for_the_prompt_and_written_nowhere(chat, fakes, caplog, _env):  # noqa: F811
    """The program prints "no such voice"; the reply holds MARKER."""
    chat.cfg._voice = make_site(fakes, "line")
    chat.answers(*[f"{MARKER} reply"] * 4)
    chat.cfg.notes = False

    def lines():
        yield "/voice on"
        for _ in range(4):
            yield "go"
            chat.spoken()
    out = chat.run(lines)
    assert out.count("no such voice") == 1
    assert "voice is off" in out and len(fakes.records("start")) == 3
    for file in Path(_env).rglob("*"):
        if file.is_file():
            data = file.read_bytes()
            assert b"no such voice" not in data, file
            # the transcript holds the reply, as always; the logs do not
            assert file.suffix != ".log" or MARKER.encode() not in data, file
    assert "no such voice" not in caplog.text


# --- paid ------------------------------------------------------------------------------

def test_a_yes_runs_the_other_program_and_is_written_nowhere(chat, fakes, _env):  # noqa: F811
    asked = chat.types_at_the_question("yes")

    def lines():
        yield "/voice on paid male"
        yield "go"
        chat.spoken()
        yield "/voice on female"            # still paid, and not asked again
        assert chat.ctl.voice.segment.startswith("voice paid")
        yield "/usage"
    out = chat.run(lines)
    (question,) = asked
    for needle in ("Example Speech", "$1 per 1,000", "$10.00", "leaves this machine"):
        assert needle in question
    assert engines(fakes) == ["paid"] and "paid so far" in out
    assert chat.ctl.session.session_cost_usd == 0
    for file in Path(_env).rglob("*"):      # nothing that a resume could read back
        assert not file.is_file() or b"paid" not in file.read_bytes().lower(), file


@pytest.mark.parametrize("answer", ["", "y", "no", "Yes", None])
def test_anything_but_yes_is_not_paid(chat, fakes, answer):  # noqa: F811
    chat.types_at_the_question(answer)

    def lines():
        yield "/voice on"
        yield "/voice on paid"
        yield "go"
        chat.spoken()
    out = chat.run(lines)
    assert "/voice on free" in out and engines(fakes) == ["free"]
    assert ("no terminal to ask on" in out) is (answer is None)


def test_a_failing_key_check_shows_its_line_and_asks_nothing(chat, fakes):  # noqa: F811
    chat.cfg._voice = make_site(fakes, check=(sys.executable, "-c", "print('no key [/x]'); exit(1)"))
    asked = chat.types_at_the_question("yes")
    out = chat.run(["/voice on paid", "/voice"])
    assert "no key [/x]" in out and "/voice on free" in out and not asked
    assert "voice is off" in out


def test_paid_without_its_section_or_permission_is_one_line(chat, fakes):  # noqa: F811
    asked = chat.types_at_the_question("yes")
    chat.cfg._voice = make_site(fakes, with_paid=False)
    assert "`voice.paid:`" in chat.run(["/voice on paid"])
    ctx = _ctx(voice=VoiceControl(make_site(fakes), paid_allowed=False), ask=lambda q: "yes")
    for line in ("/voice on paid", "/budget voice 99", "/budget model 99", "/usage budget 99"):
        cmd.dispatch(line, ctx)
    out = ctx._out.getvalue()
    assert out.count("not available in this session") == 1 and out.count("cannot be changed") == 3
    assert ctx.session.budget_override_usd is None and not asked
    cmd.dispatch("/budget", ctx)
    assert "$10.00 limit" in ctx._out.getvalue()


def test_resume_makes_voice_free(chat, fakes):  # noqa: F811
    chat.types_at_the_question("yes")

    chat.run(["go"])
    before = chat.ctl.session.session_id
    chat.answers("fine")

    def lines():
        yield "/voice on paid"
        yield f"/resume {before}"
        assert chat.ctl.voice.segment == "voice free" and not chat.ctl.voice.paid_confirmed
    assert "voice is free again" in chat.run(lines)
    chat.run(["/voice"])                        # a new session starts with nothing
    assert "voice is off" in chat.out


_PTY = """
import sys
from pathlib import Path
from rich.console import Console
from luxe import config
from luxe.chat import repl, slots
from luxe.chat.controller import StartupFlags
from tests.test_chat_frontend_robustness import FakeBackend, _cfg
slots.Backend = FakeBackend
engine = dict(command=("true", "{voice}"), voices={"female": "a"})
cfg = _cfg()
cfg.notes = False
cfg._voice = config.VoiceSite(free=config.VoiceEngine(**engine), paid=config.VoiceEngine(
    **engine, service="Example Speech", usd_per_1k_chars=0.5, check_command=("true",)))
lines = iter(["/voice on paid", "/voice", "/quit"])
repl.run_chat_repl(cfg, sys.argv[1], frozenset(), console=Console(),
                   flags=StartupFlags(keep_loaded=True), reader=lambda *a: next(lines))
"""


@pytest.mark.parametrize("keys,state", [
    (b"yes\n", "voice is on: female, paid"), (b"\n", "voice is off"), (b"\x03", "voice is off")])
def test_the_line_repl_asks_on_a_real_terminal(tmp_path, keys, state):
    import pty
    import select
    master, slave = pty.openpty()
    proc = subprocess.Popen(
        [sys.executable, "-c", _PTY, str(tmp_path / "repo")], stdin=slave, stdout=slave, stderr=slave,
        env={**os.environ, "PYTHONPATH": f"{ROOT / 'src'}{os.pathsep}{ROOT}", "TERM": "xterm-256color",
             "HOME": str(tmp_path)}, start_new_session=True, preexec_fn=_take_tty)
    os.close(slave)
    out, sent = b"", False
    try:
        while True:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                out += chunk
            elif proc.poll() is not None:
                break
            if not sent and b"to allow it" in b" ".join(out.split()) and out.rstrip(b" ").endswith(b">"):
                time.sleep(0.2)
                os.write(master, keys)
                sent = True
    finally:
        proc.kill()
        proc.wait()
        os.close(master)
    text = " ".join(out.decode(errors="replace").split())
    assert sent and state in text.split("to allow it", 1)[1], text


def test_the_line_repl_asks_nobody_without_a_terminal(chat, fakes):  # noqa: F811
    assert "no terminal to ask on" in chat.run(["/voice on paid", "/voice"])
    assert "voice is off" in chat.out


# --- the two budgets ----------------------------------------------------------------------

def _budget(ctx, line="/budget"):
    before = len(ctx._out.getvalue())
    cmd.dispatch(line, ctx)
    return ctx._out.getvalue()[before:]


def _ctx_with(cfg, voice, monkeypatch, **kw):
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-key-value")
    ctx = _ctx(voice=voice, **kw)
    ctx.slots = slots_mod.SlotManager(cfg)
    return ctx


def test_budget_on_a_local_backend_with_voice_off(fakes, monkeypatch):  # noqa: F811
    cfg = _or_cfg(budget_usd=20.0, default=False)
    cfg.backends["local"] = cfg.backends["local"].model_copy(update={"default": True})
    ctx = _ctx_with(cfg, VoiceControl(make_site(fakes)), monkeypatch)
    model, voice = _budget(ctx).splitlines()[1:3]
    assert "$20.00 limit" in model and "backend local is unbilled" in model
    assert "$10.00 limit" in voice and "voice is off" in voice
    ctx.voice.turn_on()
    assert "voice is free" in _budget(ctx)
    assert "$20.00 → $30.00" in _budget(ctx, "/budget model 30")
    assert "$30.00 limit" in _budget(ctx)


def test_budget_on_a_metered_backend_with_paid_voice(fakes, monkeypatch):  # noqa: F811
    voice = VoiceControl(make_site(fakes, price=1000.0), budget_usd=25, session_id=lambda: "s1")
    ctx = _ctx_with(_or_cfg(budget_usd=20.0), voice, monkeypatch)
    ctx.session.session_cost_usd = 1.5
    voice.confirm_paid("yes")
    voice.turn_on(paid=True)
    voice.speak_reply("abc.")
    model, line = _budget(ctx).splitlines()[1:3]
    for needle in ("$20.00 limit", "1.50", "18.50", "applies now", "billed"):
        assert needle in model
    for needle in ("$25.00 limit", "$4.00 spent", "$21.00 left", "paid voice is on"):
        assert needle in line
    assert ctx.session.session_cost_usd == 1.5          # voice money is not in it
    ctx.session.session_cost_usd = 9
    assert voice.spent_usd == 4                         # nor the other way round
    voice.close()


def test_each_budget_is_set_by_its_own_name(fakes, monkeypatch):  # noqa: F811
    ctx = _ctx_with(_or_cfg(), VoiceControl(make_site(fakes)), monkeypatch)
    _budget(ctx, "/budget model 30")
    assert cost_mod.cap_usd(ctx.session, ctx.slots) == 30 and ctx.voice.budget_usd == 10
    _budget(ctx, "/usage budget 31")
    assert ctx.session.budget_override_usd == 31
    _budget(ctx, "/budget voice $25")
    assert ctx.voice.budget_usd == 25 and ctx.session.budget_override_usd == 31
    for line in ("/budget 30", "/budget both 3", "/budget model"):
        shown = _budget(ctx, line)
        assert "/budget model <usd>" in shown and "/budget voice <usd>" in shown
    for bad in ("nan", "inf", "-1", "x[/y]"):
        _budget(ctx, f"/budget voice {bad}")
        _budget(ctx, f"/budget model {bad}")
        _budget(ctx, f"/usage budget {bad}")
    assert (ctx.voice.budget_usd, ctx.session.budget_override_usd) == (25, 31)


def test_the_shipped_model_budget_is_twenty():
    entry = load_config(ROOT / "configs" / "chat.yaml").backend_entry("openrouter")
    assert entry.budget_usd == 20.0


def test_the_model_budget_still_refuses_before_dispatch(fakes, monkeypatch):  # noqa: F811
    ctx = _ctx_with(_or_cfg(budget_usd=5), VoiceControl(make_site(fakes)), monkeypatch)
    ctx.session.session_cost_usd = 5
    assert cost_mod.refusal(ctx.session, ctx.slots)
    _budget(ctx, "/budget voice 100")
    assert cost_mod.refusal(ctx.session, ctx.slots)
    _budget(ctx, "/budget model 6")
    assert cost_mod.refusal(ctx.session, ctx.slots) is None


# --- startup flags -------------------------------------------------------------------------

def test_the_flags_reach_the_session(chat, fakes):  # noqa: F811
    def lines():
        assert chat.ctl.voice.segment == "voice free" and chat.ctl.voice.gender == "male"
        assert chat.ctl.voice.budget_usd == 25 and chat.ctl.session.budget_override_usd == 30
        yield "go"
        chat.spoken()
    out = chat.run(lines, voice="male", voice_budget_usd=25, budget_usd=30)
    assert "voice is on: male, free" in out and engines(fakes) == ["free"]


def test_voice_at_startup_without_a_site_section_is_a_line(chat):
    chat.cfg._voice = None
    assert "`voice:`" in chat.run([], voice="female")
    assert "`voice:`" in chat.run(["/voice on", "/voice on paid", "/voice"])
    assert "Traceback" not in chat.out


def _launch(tmp_path, monkeypatch, *extra):
    """(click's result, the StartupFlags the front end got) from the real CLI."""
    seen = []
    monkeypatch.setattr(chat_pkg, "run_chat_repl", lambda *a, **kw: seen.append(kw["flags"]))
    monkeypatch.setattr(cli_mod.sys.stdout, "isatty", lambda: False, raising=False)
    plain = tmp_path / "plain"
    plain.mkdir()
    return CliRunner().invoke(cli_mod.chat_cmd, ["--repo", str(plain), "--keep-loaded", *extra]), seen


@pytest.mark.parametrize("extra,needle", [
    (["--voice", "paid"], "'paid' is not one of"),
    (["--budget", "-1"], "0 or more"), (["--voice-budget", "nan"], "0 or more")])
def test_bad_values_are_usage_errors(tmp_path, monkeypatch, extra, needle):
    result, seen = _launch(tmp_path, monkeypatch, *extra)
    assert result.exit_code == 2 and needle in result.output and not seen


@pytest.mark.parametrize("extra", [["--voice", "female"], ["--voice-budget", "3"]])
def test_one_shot_with_voice_is_a_usage_error(tmp_path, extra):
    """A real process: `-p` moves file descriptor 1."""
    done = subprocess.run(
        [sys.executable, "-m", "luxe.cli", "chat", "--repo", str(tmp_path / "repo"), "-p", "hi", *extra],
        capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "PYTHONPATH": str(ROOT / "src")})
    assert done.returncode == 2 and done.stdout == ""
    assert f"-p does not speak: {extra[0]}" in " ".join(done.stderr.replace("│", " ").split())


@pytest.mark.parametrize("extra,values", [
    ([], (None, None, None)), (["--voice", "male"], ("male", None, None)),
    (["--voice-budget", "3"], (None, 3, None)), (["--budget", "4"], (None, None, 4))])
def test_the_options_become_startup_flags(tmp_path, monkeypatch, extra, values):
    result, (flags,) = _launch(tmp_path, monkeypatch, *extra)
    assert result.exit_code == 0, result.output
    assert (flags.voice, flags.voice_budget_usd, flags.budget_usd) == values
    assert flags.in_browser is False


def test_a_served_process_says_so_to_the_session(tmp_path, monkeypatch):
    monkeypatch.setattr(launch, "_served_by_textual", lambda: True)
    monkeypatch.setattr(chat_pkg, "run_chat_app", lambda *a, **kw: seen_app.append(kw["flags"]),
                        raising=False)
    monkeypatch.setattr(tui_mod, "run_chat_app", lambda *a, **kw: seen_app.append(kw["flags"]))
    seen_app: list = []
    _, seen = _launch(tmp_path, monkeypatch)
    assert [f.in_browser for f in seen + seen_app] == [True]


def test_a_served_session_has_no_voice(chat, fakes, monkeypatch):  # noqa: F811
    monkeypatch.setattr(control_mod, "Player", lambda: pytest.fail("a player was constructed"))
    out = chat.run(["/voice on", "go", "/voice"], in_browser=True, voice="female")
    assert out.count("no voice yet") == 3
    assert fakes.records("start") == {}


# --- ephemeral ------------------------------------------------------------------------------

@pytest.mark.parametrize("keeps,runs", [("content", 0), ("metadata", 1), ("none", 1)])
def test_an_ephemeral_session(chat, fakes, keeps, runs):  # noqa: F811
    chat.cfg._voice = make_site(fakes, keeps=keeps)
    ids = []

    def lines():
        ids.append(chat.ctl.session.session_id)
        yield "/ephemeral on"
        ids.append(chat.ctl.session.session_id)
        yield "/voice on"
        yield "go"
        chat.spoken()
    out = chat.run(lines)
    assert ephemeral.is_ephemeral()
    starts = list(fakes.records("start").values())
    assert len(starts) == runs
    assert not {s["argv"][5] for s in starts} & set(ids)
    assert ("voice.keeps" in out) is (keeps == "content")
    assert ("its own record" in out) is (keeps == "metadata")


# --- the TUI ----------------------------------------------------------------------------------

def _app(tmp_path, site) -> ChatApp:
    cfg = _cfg()
    cfg._voice = site
    return ChatApp(cfg, str(tmp_path / "repo"), frozenset(),
                   session=ChatSession(repo_path=str(tmp_path / "repo"), session_id="tui-1"),
                   slots=slots_mod.SlotManager(cfg), infer=lambda m: "review", keep_loaded=True)


async def _typed(app, pilot, line):
    app.query_one("#prompt", Input).value = line
    await pilot.press("enter")
    await app.workers.wait_for_complete()
    await pilot.pause()


@pytest.mark.parametrize("stop", ["escape", "ctrl+c", "x", "quit"])
def test_keys_in_the_tui_stop_speech(tmp_path, fakes, stop):  # noqa: F811
    async def scenario():
        app = _app(tmp_path, make_site(fakes, "slow"))
        async with app.run_test() as pilot:
            await _typed(app, pilot, "/voice on")
            await _typed(app, pilot, "go")
            await asyncio.to_thread(fakes.wait_start)
            await pilot.pause()
            assert fakes.living()               # the emptied prompt did not stop it
            if stop == "quit":
                app.action_quit_app()
            else:
                await pilot.press(stop)
            await asyncio.to_thread(until, lambda: not fakes.living(), "the program ended")
            assert app.controller.voice.on
    asyncio.run(scenario())


@pytest.mark.parametrize("answer,engine", [("yes", "paid"), ("y", None), (None, None)])
def test_the_tui_asks_in_a_modal(tmp_path, fakes, answer, engine):  # noqa: F811
    async def scenario():
        app = _app(tmp_path, make_site(fakes))
        async with app.run_test(size=(120, 40)) as pilot:
            app.query_one("#prompt", Input).value = "/voice on paid"
            await pilot.press("enter")
            for _ in range(200):
                await pilot.pause(0.02)
                if isinstance(app.screen, PromptScreen):
                    break
            assert isinstance(app.screen, PromptScreen)
            assert "leaves this machine" in str(app.screen.query("Static").first().render())
            if answer is None:
                await pilot.press("escape")
            else:
                await pilot.press(*answer, "enter")
            await app.workers.wait_for_complete()
            assert app.controller.voice.paid is (engine == "paid")
            await _typed(app, pilot, "go")
            await asyncio.to_thread(until, lambda: len(fakes.records("text")) == bool(engine), "speech")
        app.controller.voice.close()
    asyncio.run(scenario())
    assert engines(fakes) == ([engine] if engine else [])


def test_a_failure_shows_in_the_tui_transcript(tmp_path, fakes):  # noqa: F811
    async def scenario():
        app = _app(tmp_path, make_site(fakes, "line3"))
        written = []
        async with app.run_test() as pilot:
            real = app.write
            app.write = lambda r: (written.append(str(r)), real(r))
            await _typed(app, pilot, "/voice on")
            await _typed(app, pilot, "go")
            for _ in range(200):
                await pilot.pause(0.02)
                if any("bad key" in w for w in written):
                    break
        assert sum("bad key" in w for w in written) == 1
    asyncio.run(scenario())


def test_a_queued_message_means_the_reply_is_not_spoken(tmp_path, fakes):  # noqa: F811
    async def scenario():
        app = _app(tmp_path, make_site(fakes))
        async with app.run_test():
            voice = app.controller.voice
            voice.turn_on()
            sink = TuiSink(app)
            app._queue.append(("next", "next"))
            app.controller._speak("hello", sink)
            assert not voice._player.speaking
            app._queue.clear()
            app.controller._speak("hello", sink)
            await asyncio.to_thread(until, lambda: fakes.records("text"), "speech")
        voice.close()
    asyncio.run(scenario())


# --- shown, and kept away from the model ---------------------------------------------------------

def test_the_status_segment(fakes):  # noqa: F811
    voice = VoiceControl(make_site(fakes, price=5.0), session_id=lambda: "s1")
    state = StatusState(voice=voice)

    def shown():
        cfg = _cfg()
        segs = fields(ChatSession(), slots_mod.SlotManager(cfg), "", state)
        return [t for t in (_seg_text(s) for s in segs) if "voice" in t]
    assert shown() == []
    voice.turn_on()
    assert shown() == ["voice free"]
    voice.confirm_paid("yes")
    voice.turn_on(paid=True)
    voice.speak_reply("abc.")
    assert shown() == ["voice paid ~$0.02/$10.00"]
    voice.close()
    assert shown() == []


def test_help_lists_both_commands():
    ctx = _ctx()
    cmd.dispatch("/help", ctx)
    assert "/voice" in ctx._out.getvalue() and "/budget" in ctx._out.getvalue()
    assert {"/voice", "/budget"} <= set(cmd._handlers())


@pytest.mark.parametrize("line", ["/voice on loud", "/voice on male female", "/voice on free paid", "/voice up"])
def test_words_it_does_not_know(fakes, line):  # noqa: F811
    voice = VoiceControl(make_site(fakes))
    ctx = _ctx(voice=voice)
    cmd.dispatch(line, ctx)
    assert "Usage" in ctx._out.getvalue() and not voice.on


def test_the_model_is_not_told_and_has_no_voice_tool(chat, fakes):  # noqa: F811
    from luxe.chat import turn as turn_mod
    seen = []
    real = turn_mod.run_single

    def spy(*a, **kw):
        seen.append(repr((a, kw)).lower())
        return real(*a, **kw)
    chat.mp.setattr(turn_mod, "run_single", spy)
    chat.answers("Use /voice on paid", "two")
    chat.run(["/voice on", "go"])
    assert len(seen) == 1 and "voice" not in seen[0]
    assert not chat.ctl.voice.paid              # a slash command in a reply is only text


def test_the_benchmark_path_does_not_load_voice():
    code = ("import sys, luxe.maintain\n"
            "print([m for m in sys.modules if m.startswith('luxe.voice') or m == 'luxe.chat.cmd_voice'])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                         env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]"
