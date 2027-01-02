"""Login and enrollment: every route under `/auth/` of the gated port.

`gate.py` has already applied the Host, Origin, header and size rules to what arrives here. These routes
answer without a session, so each one assumes a stranger.

**A challenge** works once, for two minutes, for one action ("login", "enroll-authorize", "enroll-create")
and for what it was made for (the login button, or the grant). It is named by a random `cid`, and is spent
before anything in the answer is looked at.

**A grant** is what a right window code buys: two minutes to enroll the one key the window described. There is
no session to tie it to, so it is tied to the browser by being a random id that only the answer to that
browser's `start` carried. It leaves the table at the start of every step and returns only if the step
succeeded, so a failed ceremony needs a new code and no step can run twice at once.

**What a stranger learns.** A refused login says one sentence, whatever was wrong; the audit log has the reason.
Somebody who holds a grant has proven to have the host's code, and is told why his new key was refused.

**"hardware" is what the browser says.** Attestation is "none", so a tampered page can call anything a security
key. Backup-eligible keys and the transports `internal` and `hybrid` are refused for the honest mistake (a phone
offered by QR code); the real control is the owner's presence: the window on the host, and his enrolled key.

**Limits** use the address the proxy forwards, never for access. One address can fail 20 times in 5 minutes;
then it waits. Nothing is ever locked per credential, and nothing a stranger does makes the server refuse
everybody: at the global caps the oldest challenge is dropped, and refusals are no longer audited one by one.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from aiohttp import web

from luxe.webui import gate
from luxe.webui.sessions import SessionLimitError
from luxe.webui.store import (
    CounterRefused,
    Credential,
    CredentialGone,
    DuplicateCredential,
    Store,
    StoreError,
    WindowRefused,
)
from luxe.webui.webauthn import MAX_CBOR, MAX_CLIENT_DATA, Bad, b64u_dec, b64u_enc, verify_assertion, verify_registration

if TYPE_CHECKING:
    from luxe.webui.serve import GatedServer

log = logging.getLogger("luxe.webui")

CHALLENGE_SECONDS = 120.0
GRANT_SECONDS = 120.0
MAX_CHALLENGES = 512
MAX_CHALLENGES_PER_ADDRESS = 16
FAILURE_WINDOW_SECONDS = 300.0
MAX_FAILURES_PER_ADDRESS = 20
MAX_ADDRESSES = 4096
MAX_AUDITED_PER_MINUTE = 120

BUTTONS = {"key": "hardware", "device": "device"}   # what the page's two buttons mean

LOGIN_REFUSED = "Login refused. Try again, or use another key."
ENROLL_REFUSED = ("Enrollment refused. Check the code. After five wrong codes, ten minutes or a failed step, "
                  "open a new window on the host: luxe webui keys add")
TOO_MANY_TRIES = "Too many tries from this address. Wait five minutes."
TOO_MANY_LOGINS = "Too many open logins. Log out elsewhere, or run on the host: luxe webui logout-all"
NO_KEY_TO_TOUCH = ("This needs the touch of an enrolled security key, and none is enrolled for this site. "
                   "On the host: luxe webui keys add, or with --recover if the only key is lost")
SERVER_FAILED = "The server could not do this. Its terminal says why."

Clock = Callable[[], float]
Body = dict[str, Any]


class Refused(Exception):
    """`reason` goes to the audit log, `message` to the browser (None: the route's one sentence)."""

    def __init__(self, reason: str, message: str | None = None, *, status: int = 403,
                 credential_id: str | None = None):
        super().__init__(reason)
        self.reason, self.message, self.status, self.credential_id = reason, message, status, credential_id


@dataclass(frozen=True)
class Challenge:
    value: bytes = field(repr=False)
    action: str
    bound_to: str = field(repr=False)
    address: str | None
    ends: tuple[float, float]


@dataclass(frozen=True)
class Grant:
    window_id: str
    kind: str
    label: str
    role: str
    recover: bool
    ends: tuple[float, float]
    touched: str | None = None      # the enrolled hardware key that authorized it


def forwarded_address(request: web.Request) -> str | None:
    """The address the proxy saw: the last one in the header, if an earlier proxy or the client wrote more."""
    last = ",".join(request.headers.getall("X-Forwarded-For", [])).rpartition(",")[2].strip()
    try:
        address = ipaddress.ip_address(last)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address):
        if address.scope_id is not None:
            return None
        address = address.ipv4_mapped or address
    return str(address)


def _bucket(who: str | None) -> str | None:
    """What the limits count by. One IPv6 customer has at least a /64."""
    if who is None or ":" not in who:
        return who
    return str(ipaddress.ip_network(f"{who}/64", strict=False))


def _exactly(body: Body, *keys: str) -> Body:
    """Exactly these keys; all are text except `transports`."""
    if set(body) != set(keys) or not all(isinstance(v, str) for k, v in body.items() if k != "transports"):
        raise Refused("other")
    return body


class Auth:
    """The state of the ceremonies, in memory. Everything but the calls to the store is on the event loop."""

    def __init__(self, server: GatedServer, store: Store):
        self.server, self.store, self.site = server, store, server.site
        self.clocks: tuple[Clock, Clock] = (time.time, time.monotonic)
        self.challenges: dict[str, Challenge] = {}
        self.grants: dict[str, Grant] = {}
        self.failures: dict[str, deque[float]] = {}
        self.audited: deque[float] = deque()

    def routes(self) -> list[web.RouteDef]:
        def post(where: str, step, refusal: str) -> web.RouteDef:
            return web.post(f"/auth/{where}", self._guarded(where, step, refusal))

        return [
            web.get("/auth/state", self.state),
            post("login/options", self.login_options, LOGIN_REFUSED),
            post("login", self.login, LOGIN_REFUSED),
            post("enroll/start", self.enroll_start, ENROLL_REFUSED),
            post("enroll/authorize", self.enroll_authorize, ENROLL_REFUSED),
            post("enroll/options", self.enroll_options, ENROLL_REFUSED),
            post("enroll/finish", self.enroll_finish, ENROLL_REFUSED),
        ]

    # --- refusals and limits ---

    def _guarded(self, name: str, step: Callable[[Body, str | None], Awaitable[web.Response]], refusal: str):
        """Every POST goes through here: the address limit before, one way to refuse after."""
        async def handle(request: web.Request) -> web.Response:
            who = forwarded_address(request)
            if self._blocked(who):
                return web.json_response({"error": TOO_MANY_TRIES}, status=429)
            try:
                return await step(request[gate.BODY], who)
            except Refused as e:
                refused = e
            except StoreError as e:
                log.error("%s: the store refused: %s", name, e)
                refused = Refused("store", SERVER_FAILED, status=503)
            log.warning("%s refused: %s", name, refused.reason)
            await self._audit_refusal(refused, who)
            return web.json_response({"error": refused.message or refusal}, status=refused.status)

        return handle

    def _recent(self, who: str | None) -> deque[float]:
        """This address's failures that still count. Without an address there is nothing to count by: one
        stranger behind such a proxy must not shut out everybody else behind it."""
        times = self.failures.get(_bucket(who) or "", deque())
        while times and times[0] <= self.clocks[1]() - FAILURE_WINDOW_SECONDS:
            times.popleft()
        return times

    def _blocked(self, who: str | None) -> bool:
        return len(self._recent(who)) >= MAX_FAILURES_PER_ADDRESS

    async def _audit_refusal(self, refused: Refused, who: str | None) -> None:
        now = self.clocks[1]()
        records = [(refused.reason, refused.credential_id)]
        if (bucket := _bucket(who)) is not None:
            times = self._recent(who)
            times.append(now)
            self.failures.pop(bucket, None)
            self.failures[bucket] = times       # last in the dict: the quietest address is dropped first
            if len(self.failures) > MAX_ADDRESSES:
                del self.failures[next(iter(self.failures))]
            if len(times) == MAX_FAILURES_PER_ADDRESS:
                records.append(("rate-limited", None))      # one record for all that follow
        while self.audited and self.audited[0] <= now - 60:
            self.audited.popleft()
        for reason, credential_id in records:
            if len(self.audited) >= MAX_AUDITED_PER_MINUTE:
                log.warning("too many refusals in a minute: this one is not in the audit log")
                return
            self.audited.append(now)
            try:
                await asyncio.to_thread(self.store.audit, "refusal", reason=reason,
                                        credential_id=credential_id, forwarded_for=who)
            except StoreError as e:
                log.error("a refusal could not be audited: %s", e)

    # --- challenges and grants ---

    def _ends(self, seconds: float) -> tuple[float, float]:
        return self.clocks[0]() + seconds, self.clocks[1]() + seconds

    def _over(self, ends: tuple[float, float]) -> bool:
        """Either clock: the monotonic one can stop while a Mac sleeps, the wall clock can be set back."""
        return self.clocks[0]() >= ends[0] or self.clocks[1]() >= ends[1]

    def _challenge(self, action: str, bound_to: str, who: str | None) -> tuple[str, str]:
        """(its name, the challenge as text)."""
        for cid in [c for c, held in self.challenges.items() if self._over(held.ends)]:
            del self.challenges[cid]
        bucket = _bucket(who)
        if bucket is not None and sum(c.address == bucket for c in self.challenges.values()) \
                >= MAX_CHALLENGES_PER_ADDRESS:
            raise Refused("rate-limited", TOO_MANY_TRIES, status=429)
        if len(self.challenges) >= MAX_CHALLENGES:
            del self.challenges[next(iter(self.challenges))]
        cid, value = secrets.token_urlsafe(18), secrets.token_bytes(32)
        self.challenges[cid] = Challenge(value, action, bound_to, bucket, self._ends(CHALLENGE_SECONDS))
        return cid, b64u_enc(value)

    def _spend(self, cid: str, action: str, bound_to: str) -> bytes:
        held = self.challenges.pop(cid, None)
        if held is None or self._over(held.ends) or (held.action, held.bound_to) != (action, bound_to):
            raise Refused("bad-challenge")
        return held.value

    def _take_grant(self, grant_id: str) -> Grant:
        grant = self.grants.pop(grant_id, None)
        if grant is None or self._over(grant.ends):
            raise Refused("window")
        return grant

    # --- what the steps share ---

    async def _enrolled(self) -> dict[str, Credential]:
        """The keys that work for this site's name. Others are in the file after the name has changed."""
        creds = await asyncio.to_thread(self.store.load)
        return {i: c for i, c in creds.items() if c.rp_id == self.site.rp_id}

    def _touch_options(self, creds: dict[str, Credential], kind: str, action: str, bound_to: str,
                       who: str | None) -> dict[str, Any]:
        """What `navigator.credentials.get()` needs to use a key of this kind."""
        ids = [c.id for c in creds.values() if c.kind == kind]
        if not ids:
            raise Refused("unknown-credential")
        cid, challenge = self._challenge(action, bound_to, who)
        return {"cid": cid, "publicKey": {
            "challenge": challenge, "rpId": self.site.rp_id, "timeout": int(CHALLENGE_SECONDS * 1000),
            "userVerification": "required" if kind == "device" else "discouraged",
            "allowCredentials": [{"type": "public-key", "id": i} for i in ids]}}

    def _verify_touch(self, body: Body, challenge: bytes, kind: str, who: str | None) -> Credential:
        """The enrolled key behind this answer, its counter saved. Blocks: call it in a thread."""
        cred = self.store.load().get(body["id"])
        if cred is None or cred.rp_id != self.site.rp_id:
            raise Refused("unknown-credential")
        if cred.kind != kind:
            raise Refused("wrong-kind", credential_id=cred.id)
        try:
            got = verify_assertion(
                b64u_dec(body["authenticatorData"], MAX_CBOR), b64u_dec(body["clientDataJSON"], MAX_CLIENT_DATA),
                b64u_dec(body["signature"], 72),
                {"x": cred.x, "y": cred.y, "count": 0},     # 0: the store alone judges the counter, and marks it
                challenge, self.site.origin, self.site.rp_id, require_user_verification=kind == "device")
            return self.store.bump_counter(cred.id, got["count"], forwarded_for=who)
        except Bad as e:
            raise Refused(e.reason, credential_id=cred.id) from None
        except CounterRefused:
            raise Refused("counter", credential_id=cred.id) from None
        except CredentialGone:
            raise Refused("unknown-credential") from None

    # --- state ---

    async def state(self, request: web.Request) -> web.Response:
        session = request[gate.SESSION]
        try:
            kinds = {c.kind for c in (await self._enrolled()).values()}
            window = await asyncio.to_thread(self.store.peek_window)
        except StoreError as e:
            log.error("the login page cannot read the store: %s", e)
            return web.json_response({"error": SERVER_FAILED}, status=503)
        return web.json_response({
            "session": session and {"kind": session.kind, "role": session.role},
            "enrolled": {button: kind in kinds for button, kind in BUTTONS.items()},
            "window": window and {"kind": window.kind, "label": window.label}})

    # --- login ---

    async def login_options(self, body: Body, who: str | None) -> web.Response:
        button = _exactly(body, "with")["with"]
        if button not in BUTTONS:
            raise Refused("other")
        return web.json_response(
            self._touch_options(await self._enrolled(), BUTTONS[button], "login", button, who))

    async def login(self, body: Body, who: str | None) -> web.Response:
        _exactly(body, "with", "cid", "id", "authenticatorData", "clientDataJSON", "signature")
        challenge = self._spend(body["cid"], "login", body["with"])
        cred = await asyncio.to_thread(self._verify_touch, body, challenge, BUTTONS[body["with"]], who)
        # A logout-all from before this login must not end it at the next check.
        await self.server.check()
        response = web.json_response({"ok": True})
        try:
            token = self.server.log_in(response, credential_id=cred.id, kind=cred.kind, role=cred.role)
        except SessionLimitError:
            raise Refused("rate-limited", TOO_MANY_LOGINS, status=429, credential_id=cred.id) from None
        try:
            await asyncio.to_thread(self.store.audit, "login", credential_id=cred.id, forwarded_for=who)
        except BaseException:       # no login without its record
            self.server.end_session(token)
            raise
        return response

    # --- enrollment ---

    @staticmethod
    def _touch_needed(creds: dict[str, Credential], kind: str, recover: bool) -> bool:
        """The code alone is enough for the first key and for a recovery. Both are hardware keys: a device
        passkey always needs the touch."""
        return not recover and (kind == "device" or bool(creds))

    def _check_authorized(self, grant: Grant, creds: dict[str, Credential]) -> None:
        """Asked again at every step: another key may have been enrolled, or the touched one revoked."""
        if self._touch_needed(creds, grant.kind, grant.recover) and grant.touched not in creds:
            raise Refused("window")

    async def enroll_start(self, body: Body, who: str | None) -> web.Response:
        _exactly(body, "code", "kind", "label")
        creds = await self._enrolled()
        window = await asyncio.to_thread(self.store.peek_window)
        if window is not None and self._touch_needed(creds, window.kind, window.recover) \
                and not any(c.kind == "hardware" for c in creds.values()):
            raise Refused("window", NO_KEY_TO_TOUCH, status=409)    # before the code is spent for nothing
        try:
            window = await asyncio.to_thread(self.store.consume_window, body["code"], body["kind"],
                                             body["label"], forwarded_for=who)
        except WindowRefused:
            raise Refused("window") from None
        for old in [g for g, held in self.grants.items() if self._over(held.ends)]:
            del self.grants[old]
        grant_id = secrets.token_urlsafe(32)
        authorize = None
        if self._touch_needed(creds, window.kind, window.recover):
            authorize = self._touch_options(creds, "hardware", "enroll-authorize", grant_id, who)
        self.grants[grant_id] = Grant(window.id, window.kind, window.label, window.role, window.recover,
                                      self._ends(GRANT_SECONDS))
        if window.recover:
            log.warning("RECOVERY: a security key is being enrolled with the host's code alone")
        return web.json_response({"grant": grant_id, "authorize": authorize})

    async def enroll_authorize(self, body: Body, who: str | None) -> web.Response:
        _exactly(body, "grant", "cid", "id", "authenticatorData", "clientDataJSON", "signature")
        grant = self._take_grant(body["grant"])
        challenge = self._spend(body["cid"], "enroll-authorize", body["grant"])
        cred = await asyncio.to_thread(self._verify_touch, body, challenge, "hardware", who)
        self.grants[body["grant"]] = replace(grant, touched=cred.id)
        return web.json_response({"ok": True})

    async def enroll_options(self, body: Body, who: str | None) -> web.Response:
        _exactly(body, "grant")
        grant = self._take_grant(body["grant"])
        creds = await self._enrolled()
        self._check_authorized(grant, creds)
        cid, challenge = self._challenge("enroll-create", body["grant"], who)
        self.grants[body["grant"]] = grant
        device = grant.kind == "device"
        return web.json_response({"cid": cid, "publicKey": {
            "challenge": challenge, "rp": {"id": self.site.rp_id, "name": "luxe"},
            "user": {"id": b64u_enc(secrets.token_bytes(16)), "name": grant.label, "displayName": grant.label},
            "pubKeyCredParams": [{"type": "public-key", "alg": -7}],
            "timeout": int(CHALLENGE_SECONDS * 1000), "attestation": "none",
            "authenticatorSelection": {
                "authenticatorAttachment": "platform" if device else "cross-platform",
                "userVerification": "required" if device else "discouraged",
                "residentKey": "preferred" if device else "discouraged"},
            "excludeCredentials": [{"type": "public-key", "id": i} for i in creds]}})

    async def enroll_finish(self, body: Body, who: str | None) -> web.Response:
        _exactly(body, "grant", "cid", "attestationObject", "clientDataJSON", "transports")
        transports = body["transports"]
        if not isinstance(transports, list) or not all(isinstance(t, str) for t in transports):
            raise Refused("other")
        grant = self._take_grant(body["grant"])
        self._check_authorized(grant, await self._enrolled())
        challenge = self._spend(body["cid"], "enroll-create", body["grant"])
        try:
            new = await asyncio.to_thread(
                verify_registration, b64u_dec(body["attestationObject"], MAX_CBOR),
                b64u_dec(body["clientDataJSON"], MAX_CLIENT_DATA), challenge, self.site.origin,
                self.site.rp_id, require_user_verification=grant.kind == "device")
        except Bad as e:
            raise Refused(e.reason, str(e)) from None
        if grant.kind == "hardware" and (new["backup_eligible"] or {"internal", "hybrid"} & set(transports)):
            raise Refused("wrong-kind", "This is not a security key but a passkey of a phone or computer. On the "
                                        "host, use: luxe webui keys add --device")
        try:
            cred = await asyncio.to_thread(
                self.store.add, credential_id=b64u_enc(new["id"]), x=new["x"], y=new["y"], counter=new["count"],
                label=grant.label, kind=grant.kind, rp_id=self.site.rp_id, role=grant.role,
                recovered=grant.recover, forwarded_for=who)
        except DuplicateCredential:
            raise Refused("other", "This key is already enrolled.") from None
        return web.json_response({"ok": True, "label": cred.label, "kind": cred.kind, "role": cred.role})
