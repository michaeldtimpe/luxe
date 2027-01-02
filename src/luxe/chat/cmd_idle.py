"""`/idle`: read and set the model server's own idle unload.

luxe runs no timer. The setting belongs to the server (oMLX), affects every
client of it and persists, so a browser session may only look.
"""

from __future__ import annotations

from rich.markup import escape

from luxe import modelstore as ms
from luxe.chat.commands import CommandContext, CommandResult

DEFAULT_MINUTES = 30
MAX_MINUTES = 1440
SCOPE = ("this is the server's setting: it affects every client of this "
         "server, and it persists")
NOT_CONFIRMED = "idle unload: NOT CONFIRMED"
_USAGE = f"Usage: /idle [on|off|<minutes, 1 to {MAX_MINUTES}>]"
_ROUTE = "/admin/api/global-settings"


def describe(seconds: int | None) -> str:
    if seconds is None:
        return "OFF"
    return f"{seconds} s" if seconds % 60 else f"{seconds // 60} min"


def open_admin(slots) -> ms.OmlxAdmin:
    """The admin client of the session's active backend."""
    backend = slots.backend
    return ms.OmlxAdmin(base_url=getattr(backend, "base_url", "") or "",
                        api_key=getattr(backend, "api_key", "") or "",
                        timeout_s=10)


def _requested(word: str) -> tuple[bool, int | None]:
    """(is it a value, the seconds or None for off)."""
    if word == "on":
        return True, DEFAULT_MINUTES * 60
    if word == "off":
        return True, None
    if word.isascii() and word.isdigit() and 1 <= int(word) <= MAX_MINUTES:
        return True, int(word) * 60
    return False, None


def _idle(args, ctx: CommandContext) -> CommandResult:
    done = CommandResult(handled=True)
    slots, say = ctx.slots, ctx.console.print
    valid, want = _requested(args[0].lower()) if args else (True, None)
    if len(args) > 1 or not valid:
        say(f"[yellow]{escape(_USAGE)}[/]")
        return done
    if not slots.is_omlx():
        say(f"[yellow]· {escape(slots.engine_label())} has no such setting: idle "
            "unload is an oMLX server setting[/]")
        return done
    if args and slots.unload_policy == "server":
        say("[yellow]· not changed: a browser session only shows the idle "
            "setting[/]")
        return done
    sent = False
    try:
        with open_admin(slots) as admin:
            old = admin.idle_timeout()
            if not args:
                say(f"idle unload: {describe(old.seconds)}")
                _say_overrides(say, slots, old.per_model)
                say(f"[dim]· {SCOPE}[/]")
                return done
            sent = True
            admin.set_idle_timeout(want)
            new = admin.idle_timeout()
        if new.seconds != want:
            say(f"[red]✗ {NOT_CONFIRMED}: asked for {describe(want)}, the server "
                f"still reports {describe(new.seconds)}[/]")
            return done
        say(f"[green]✓[/] idle unload: {describe(old.seconds)} -> "
            f"{describe(new.seconds)}")
        _say_overrides(say, slots, new.per_model)
        say(f"[dim]· {SCOPE}[/]")
    except Exception as e:  # noqa: BLE001 - a command never ends the session
        why = str(e) if isinstance(e, ms.ModelStoreError) else type(e).__name__
        head = (f"{NOT_CONFIRMED}, check with /idle" if sent
                else "idle unload: nothing changed")
        say(f"[red]✗ {head}: {escape(why)}[/]")
    return done


def _say_overrides(say, slots, per_model: dict[str, int] | None) -> None:
    if per_model is None:
        say("[dim]· per-model overrides could not be read[/]")
        return
    for model in dict.fromkeys(slots.slot_models().values()):
        if model in per_model:
            say(f"[dim]· {escape(model)}: {describe(per_model[model])} "
                "(its own setting on the server wins over the value above)[/]")


def apply_idle_default(admin: ms.OmlxAdmin, configured: int | str | None) -> str:
    """The rule a long-running service applies at its start. `configured` is
    the site file's `webui: idle_unload_minutes` (minutes, "off" or None).
    With none, a value the server has is kept and an unset one becomes 30
    minutes. Returns the line to print; never raises."""
    try:
        if configured is not None:
            valid, want = _requested(str(configured))
            if not valid or not (configured == "off" or type(configured) is int):
                return (f"{NOT_CONFIRMED} (the configured value must be 1 to "
                        f"{MAX_MINUTES} or off)")
        old = admin.idle_timeout().seconds
        if configured is None:
            if old is not None:
                return f"idle unload: {describe(old)} (the server's value, kept)"
            want = DEFAULT_MINUTES * 60
        elif old == want:
            return f"idle unload: {describe(old)} (as configured)"
        admin.set_idle_timeout(want)
        new = admin.idle_timeout().seconds
        if new != want:
            return (f"{NOT_CONFIRMED} (asked for {describe(want)}, the server "
                    f"reports {describe(new)})")
        if configured is None:
            return f"idle unload: {describe(new)} (was OFF; luxe set the default)"
        return f"idle unload: {describe(new)} (set as configured; was {describe(old)})"
    except Exception as e:  # noqa: BLE001 - a service start must get a line
        why = str(e) if isinstance(e, ms.ModelStoreError) else type(e).__name__
        return f"{NOT_CONFIRMED} ({why})"


def server_idle_seconds(backend) -> int | None:
    """The value over the backend's own connection: one GET with its Bearer
    key, which the admin routes accept, so a check sends no login POST."""
    r = backend._client.get(_ROUTE, timeout=4)
    if r.status_code != 200:
        raise ms.ModelStoreError(f"HTTP {r.status_code}")
    return ms.idle_seconds_from(r.json())
