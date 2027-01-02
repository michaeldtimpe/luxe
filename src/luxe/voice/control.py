"""The state and the rules of spoken replies for ONE session.

Free by default. Paid needs `check_paid()` and then a typed `yes` (`confirm_paid`), once per session;
`turn_on` refuses paid without it. The confirmation, the count and the budget live in this object
only: never on disk, never in the chat session, never in a log record.

Voice money is its own budget. It is an ESTIMATE, counted when an utterance starts (characters times
the site file's price), so a cut-off utterance overstates it and nothing understates it. It is never
added to the model backend's spend.

What the speak program says about itself (a failure line, a notice) may contain the reply, so it is
handed to the user once and not kept: only a hash of it is, to avoid saying it twice.
"""

from __future__ import annotations

import logging
import math
import os
import signal
import subprocess
import threading
import uuid
from collections.abc import Callable
from functools import partial

from luxe import ephemeral
from luxe.config import VoiceEngine, VoiceSite
from luxe.secrets import scrubbed_env
from luxe.voice.player import _DROP_ENV, _MESSAGE_CHARS, Player, SpeakResult, _clean
from luxe.voice.spoken import spoken

log = logging.getLogger(__name__)

DEFAULT_BUDGET_USD = 10.0
MAX_FAILURES = 3
CHECK_TIMEOUT_S = 20.0
GENDERS = ("female", "male")

NOT_CONFIGURED = ("voice is not configured: add a `voice:` section to the site file "
                  "(README, \"Spoken replies\")")
NO_PAID_SECTION = "paid voice is not configured: the site file has no `voice.paid:` section"
NO_PAID_HERE = "paid voice is not available in this session"
SERVED = "this page has no voice yet: spoken replies work in a terminal session"


class VoiceRefused(ValueError):
    """Voice stays as it was. The text is one line for the user."""


def usd(amount: float) -> str:
    """Cents, rounded up: the estimate may overstate and must not understate."""
    return f"${math.ceil(amount * 100 - 1e-6) / 100:.2f}"


def _price(amount: float) -> str:
    return f"${amount:.6f}".rstrip("0").rstrip(".")


class VoiceControl:
    """Every method is safe from any thread. Nothing blocks except `check_paid` and `close`."""

    def __init__(self, site: VoiceSite | None, *, session_id: Callable[[], str] = str,
                 paid_allowed: bool = True, served: bool = False,
                 budget_usd: float | None = None) -> None:
        self.site = site
        self.paid_allowed = paid_allowed    # False for a guest: no paid voice, no budget changes
        self.served = served                # shown in a browser: the player would speak elsewhere
        self.on = False
        self.paid = False
        self.gender = ""
        self.paid_chars = 0
        #: Shows one plain-text line, from any thread. None = lines wait for `take_notices`.
        self.notify: Callable[[str], None] | None = None
        self._session_id = session_id
        self._random_id = uuid.uuid4().hex  # `{session}` in an ephemeral session
        self._budget_override = budget_usd
        self._confirmed = False
        self._lock = threading.Lock()       # never held while calling the player or `notify`
        self._player: Player | None = None
        self._notices: list[str] = []
        self._shown: set[int] = set()
        self._failures = 0
        self._run = 0                       # a result from before the last on/off is ignored

    # --- money ------------------------------------------------------------------

    @property
    def spent_usd(self) -> float:
        return self._cost(self.paid_chars)

    @property
    def budget_usd(self) -> float:
        if self._budget_override is not None:
            return self._budget_override
        site_value = self.site.paid.max_usd_per_session if self.site and self.site.paid else None
        return DEFAULT_BUDGET_USD if site_value is None else site_value

    def set_budget(self, amount: float) -> None:
        if not self.paid_allowed:
            raise VoiceRefused(NO_PAID_HERE)
        self._budget_override = amount

    def _cost(self, chars: int) -> float:
        paid = self.site.paid if self.site else None
        return chars * paid.usd_per_1k_chars / 1000 if paid else 0.0

    # --- paid: check, question, answer --------------------------------------------

    def refuse_paid(self) -> None:
        """Raise when paid voice cannot be had here, before anything is run or asked."""
        self._refuse()
        if not self.paid_allowed:
            raise VoiceRefused(NO_PAID_HERE)
        if self.site.paid is None:
            raise VoiceRefused(NO_PAID_SECTION)
        if self.spent_usd >= self.budget_usd:
            raise VoiceRefused(f"the voice budget is used up (~{usd(self.spent_usd)} of "
                               f"{usd(self.budget_usd)}): raise it with `/budget voice <usd>`")

    @property
    def paid_confirmed(self) -> bool:
        return self._confirmed

    def check_paid(self) -> str | None:
        """Run the site file's `check_command`. None = the key is readable, else the one reason."""
        argv = list(self.site.paid.check_command)
        env = scrubbed_env()
        for var in _DROP_ENV:
            env.pop(var, None)
        name = _clean(os.path.basename(argv[0])) or "the check program"
        try:
            proc = subprocess.Popen(argv, cwd=self._cwd(), env=env, start_new_session=True,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE)
        except (OSError, ValueError) as e:
            return f"{name} could not be started ({type(e).__name__})"
        ended = False
        try:
            out, err = proc.communicate(timeout=CHECK_TIMEOUT_S)
            ended = True
        except subprocess.TimeoutExpired:
            return f"{name} did not finish within {CHECK_TIMEOUT_S:g} s"
        finally:
            if not ended:                               # also after ctrl+c
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                proc.wait()
            proc.stdout.close()
            proc.stderr.close()
        if proc.returncode == 0:
            return None
        lines = _clean((out + b"\n" + err).decode("utf-8", "replace")).splitlines()
        return lines[0][:_MESSAGE_CHARS] if lines else f"{name} failed with exit code {proc.returncode}"

    def paid_question(self) -> str:
        paid = self.site.paid
        return (f"Paid voice uses {paid.service}: about {_price(paid.usd_per_1k_chars)} per 1,000 "
                f"characters, up to this session's voice budget of {usd(self.budget_usd)}. "
                "The text of every spoken reply leaves this machine. Type yes to allow it: ")

    def confirm_paid(self, answer: str) -> bool:
        """Only a typed `yes` confirms, for this session."""
        self._confirmed = answer.strip() == "yes"
        return self._confirmed

    def forget_paid(self) -> bool:
        """After `/resume`: free again, and paid asks again. True when it was paid."""
        with self._lock:
            was, self.paid, self._confirmed = self.on and self.paid, False, False
        return was

    # --- on, off, stop ------------------------------------------------------------

    def turn_on(self, gender: str | None = None, paid: bool | None = None) -> str:
        """Speak from the next reply on; returns the line to show. What is not given keeps its
        value while voice is on, and is free and the first configured voice otherwise."""
        self._refuse()
        paid = (self.on and self.paid) if paid is None else paid
        if paid:
            self.refuse_paid()
            if not self._confirmed:
                raise VoiceRefused("paid voice needs a typed yes first: `/voice on paid`")
        engine = self.site.paid if paid else self.site.free
        if gender is not None and gender not in engine.voices:
            raise VoiceRefused(f"no {gender} voice is configured for {'paid' if paid else 'free'} voice")
        with self._lock:
            self.gender = gender or self.gender
            self.paid = paid
            self.on = True
            self._failures = 0
            self._run += 1
            if self._player is None:
                self._player = Player()
        if ephemeral.is_ephemeral() and self.site.keeps == "metadata":
            self._tell_once("the speak program keeps its own record of each utterance (not the "
                            "text), also in an ephemeral session")
        return f"voice is on: {self._voice_for(engine)}, {'paid' if paid else 'free'}"

    def turn_off(self) -> None:
        with self._lock:
            self._off_locked()
        self.cancel()

    def _off_locked(self) -> None:
        self.on = self.paid = False
        self._run += 1

    def cancel(self) -> None:
        """Stop the current utterance; voice stays on."""
        if self._player is not None:
            self._player.cancel()

    def close(self) -> None:
        """The session ends: stop speaking and wait, bounded, until the program is gone."""
        self.turn_off()
        if self._player is not None:
            self._player.close()

    def _refuse(self) -> None:
        if self.served:
            raise VoiceRefused(SERVED)
        if self.site is None:
            raise VoiceRefused(NOT_CONFIGURED)
        if (why := self._ephemeral_refusal()):
            raise VoiceRefused(why)

    def _ephemeral_refusal(self) -> str:
        if ephemeral.is_ephemeral() and self.site.keeps not in ("none", "metadata"):
            return ("voice is refused in an ephemeral session: the speak program keeps the text "
                    "(`voice.keeps` in the site file is `content` or not set)")
        return ""

    # --- speaking -------------------------------------------------------------------

    def speak_reply(self, text: str) -> bool:
        """Speak the cleaned `text`. True when an utterance was started."""
        if not self.on or not (said := spoken(text)):
            return False
        dropped = ""
        with self._lock:
            if not self.on:
                return False
            if (why := self._ephemeral_refusal()):      # `/ephemeral on` came after `/voice on`
                self._off_locked()
            elif self.paid and self._cost(self.paid_chars + len(said)) > self.budget_usd + 1e-9:
                self.paid = False
                dropped = (f"voice is free from here: this reply would pass the voice budget "
                           f"(~{usd(self.spent_usd)} of {usd(self.budget_usd)} used). "
                           "`/budget voice <usd>` raises it, then `/voice on paid`")
            run, engine = self._run, self.site.paid if self.paid else self.site.free
            if self.paid and not why:
                self.paid_chars += len(said)
        if why:
            self._tell(f"voice is off: {why}")
            return False
        if dropped:
            self._tell(dropped)
        session = self._random_id if ephemeral.is_ephemeral() else self._session_id()
        try:
            argv = engine.argv(self._voice_for(engine), session=session)
        except ValueError as e:
            self._done(run, SpeakResult(False, str(e), None, 0.0))
            return False
        return self._player.say(said, argv, cwd=self._cwd(), timeout_s=self.site.timeout_s,
                                on_done=partial(self._done, run))

    def _voice_for(self, engine: VoiceEngine) -> str:
        """The chosen voice, or the other one where an engine has only that."""
        return self.gender if self.gender in engine.voices else next(
            g for g in GENDERS if g in engine.voices)

    def _cwd(self) -> str | None:
        return os.path.expanduser(self.site.cwd) if self.site.cwd else None

    def _done(self, run: int, result: SpeakResult) -> None:
        """The player's callback, on its thread."""
        off = False
        with self._lock:
            if run != self._run:
                return
            self._failures = 0 if result.spoken else self._failures + 1
            if self._failures >= MAX_FAILURES:
                off = True
                self._off_locked()
        line = result.notice if result.spoken else result.message
        if line:
            self._tell_once(f"voice: {line}")
        if off:
            self._tell(f"voice is off: the speak program failed {MAX_FAILURES} times in a row "
                       "(its message is above). `/voice on` tries again")

    # --- telling the user -------------------------------------------------------------

    def _tell_once(self, line: str) -> None:
        with self._lock:
            if hash(line) in self._shown:
                return
            self._shown.add(hash(line))
        self._tell(line)

    def _tell(self, line: str) -> None:
        if self.notify is None:
            with self._lock:
                self._notices.append(line)
            return
        try:
            self.notify(line)
        except Exception as e:              # the type only; a front end that is closing
            log.debug("voice: a notice was not shown (%s)", type(e).__name__)

    def take_notices(self) -> list[str]:
        """Lines held for a front end that can only print between prompts."""
        with self._lock:
            held, self._notices = self._notices, []
        return held

    # --- shown ----------------------------------------------------------------------

    @property
    def segment(self) -> str:
        """For the status bar; "" when voice is off."""
        if not self.on:
            return ""
        return (f"voice paid ~{usd(self.spent_usd)}/{usd(self.budget_usd)}" if self.paid
                else "voice free")

    def status_line(self) -> str:
        if self.served:
            return SERVED
        if self.site is None:
            return NOT_CONFIGURED
        line = "voice is off"
        if self.on:
            engine = self.site.paid if self.paid else self.site.free
            line = f"voice is on: {self._voice_for(engine)}, {'paid' if self.paid else 'free'}"
        if self.paid_chars:
            line += f" (paid so far: ~{usd(self.spent_usd)} of {usd(self.budget_usd)}, an estimate)"
        return line
