"""`/voice`: spoken replies. The rules are `voice/control.py`; this asks and prints."""

from __future__ import annotations

from rich.text import Text

from luxe.chat.commands import CommandContext, CommandResult, _usage
from luxe.voice.control import GENDERS, VoiceRefused


def _say(ctx: CommandContext, line: str, style: str = "") -> None:
    ctx.console.print(Text(line, style=style))      # Text: site-file and program text is not markup


def _voice(args, ctx: CommandContext) -> CommandResult:
    """`/voice` · `/voice on [female|male] [free|paid]` · `/voice off` · `/voice stop`"""
    voice, words = ctx.voice, [a.lower() for a in args]
    if voice is None:
        _say(ctx, "voice is unavailable here.", "yellow")
    elif not words:
        _say(ctx, voice.status_line())
    elif words == ["off"]:
        voice.turn_off()
        _say(ctx, "voice is off")
    elif words == ["stop"]:
        voice.cancel()
        _say(ctx, "· stopped" if voice.on else voice.status_line(), "dim")
    elif words[0] == "on" and (picked := _picked(words[1:])) is not None:
        try:
            _on(ctx, *picked)
        except VoiceRefused as e:
            _say(ctx, str(e), "yellow")
    else:
        return _usage(ctx, "/voice")
    return CommandResult(handled=True)


def _picked(words: list[str]) -> tuple[str | None, bool | None] | None:
    """(gender, paid) from the words after `on`, in any order; None = not understood."""
    genders = [w for w in words if w in GENDERS]
    engines = [w for w in words if w in ("free", "paid")]
    if len(genders) > 1 or len(engines) > 1 or len(genders) + len(engines) != len(words):
        return None
    return (genders[0] if genders else None), (engines[0] == "paid" if engines else None)


def _on(ctx: CommandContext, gender: str | None, paid: bool | None) -> None:
    voice = ctx.voice
    if paid:
        voice.refuse_paid()
        if not voice.paid_confirmed and not _confirm(ctx):
            _say(ctx, "paid voice is not on. `/voice on free` speaks for free.", "dim")
            return
    _say(ctx, voice.turn_on(gender, paid), "green")
    for line in voice.take_notices():
        _say(ctx, f"· {line}", "yellow")


def _confirm(ctx: CommandContext) -> bool:
    if (reason := ctx.voice.check_paid()) is not None:
        _say(ctx, f"paid voice: {reason}", "yellow")
        return False
    answer = ctx.ask(ctx.voice.paid_question()) if ctx.ask is not None else None
    if answer is None:
        _say(ctx, "paid voice refused: no terminal to ask on", "yellow")
        return False
    return ctx.voice.confirm_paid(answer)
