"""Login and enrollment on the real gated server, with the software key of `tests/softkey.py`.

`World` plays the host (windows, the store) and `Browser` plays the page: it sends what `login.js` sends. Every
code, challenge, grant and cookie that passes through is remembered, and searched for in the log, the audit
log and every refusal when the test ends.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from html.parser import HTMLParser

import pytest

pytest.importorskip("textual_serve")

from luxe.webui import auth as auth_mod  # noqa: E402
from luxe.webui import gate, serve  # noqa: E402
from luxe.webui.store import Store  # noqa: E402
from tests.softkey import AT, BE, UP, UV, SoftKey, b64u  # noqa: E402
from tests.test_webui_gate import SITE, Clock, no_secrets_in_logs, rig, until  # noqa: E402, F401

HERE, THERE = "127.0.0.2", "127.0.0.3"      # two forwarded addresses


class World:
    def __init__(self, r, store, clock, keys):
        self.r, self.store, self.clock, self.keys = r, store, clock, keys
        self.auth = r.ui.gated.auth
        self.secrets = r.logs.tokens
        self.refusals: list[str] = []

    def key(self) -> SoftKey:
        self.keys.append(SoftKey())
        return self.keys[-1]

    def window(self, kind="hardware", label="first", **kw) -> str:
        code = self.store.open_window(kind, label, **kw).code
        self.secrets.append(code)
        return code

    def audited(self, event="refusal") -> list[str | None]:
        return [r.get("reason") for r in self.store.read_audit().records if r["event"] == event]

    async def first_key(self) -> tuple[Browser, SoftKey]:
        browser, key = Browser(self), self.key()
        status, done = await browser.enroll(self.window(), key)
        assert (status, done) == (200, {"ok": True, "label": "first", "kind": "hardware", "role": "guest"})
        return browser, key

    async def device(self, browser, hardware, role="guest") -> SoftKey:
        key = self.key()
        status, done = await browser.enroll(self.window("device", "phone", role=role), key, "device", "phone",
                                            touch=hardware)
        assert status == 200 and done["role"] == role, done
        return key


class Browser:
    def __init__(self, world: World, address: str | None = HERE):
        self.w, self.address, self.token, self.count = world, address, None, 10

    async def post(self, where, **body) -> tuple[int, dict]:
        status, headers, raw = await self.w.r.post(
            f"/auth/{where}", json.dumps(body).encode(), self.token, X_Forwarded_For=self.address)
        answer = json.loads(raw)
        if status != 200:
            assert set(answer) == {"error"} and "set-cookie" not in headers
            self.w.refusals.append(raw.decode())
        for options in (answer, answer.get("authorize") or {}):
            if "publicKey" in options:
                self.w.secrets.append(options["publicKey"]["challenge"])
        if "grant" in answer:
            self.w.secrets.append(answer["grant"])
        if cookie := headers.get("set-cookie"):
            self.token = re.match(r"__Host-luxe=([\w-]{43}); ", cookie)[1]
            self.w.secrets.append(self.token)
        return status, answer

    async def state(self) -> dict:
        status, headers, raw = await self.w.r.get("/auth/state", self.token)
        assert status == 200 and headers["cache-control"] == "no-store"
        return json.loads(raw)

    def signed(self, options, key, **change) -> dict:
        """What the page sends after `navigator.credentials.get()`. A counter that always rises, unless given."""
        self.count += 1
        auth, client, sig = key.assertion(options["publicKey"]["challenge"], **{
            "count": self.count, "rp": SITE.rp_id, "origin": SITE.origin, **change})
        return {"cid": options["cid"], "id": b64u(key.id), "authenticatorData": b64u(auth),
                "clientDataJSON": b64u(client), "signature": b64u(sig)}

    def made(self, options, key, transports=("usb",), **change) -> dict:
        attestation, client = key.register(options["publicKey"]["challenge"], **{
            "rp": SITE.rp_id, "origin": SITE.origin, **change})
        return {"cid": options["cid"], "attestationObject": b64u(attestation), "clientDataJSON": b64u(client),
                "transports": list(transports)}

    async def login(self, key, button="key", **change) -> int:
        status, options = await self.post("login/options", **{"with": button})
        if status != 200:
            return status
        return (await self.post("login", **{"with": button}, **self.signed(options, key, **change)))[0]

    async def start(self, code, kind="hardware", label="first", touch=None) -> str:
        """Through the code and, where it is asked for, the touch. The grant."""
        status, got = await self.post("enroll/start", code=code, kind=kind, label=label)
        assert status == 200, got
        assert (got["authorize"] is not None) == (touch is not None)
        if touch is not None:
            assert await self.post("enroll/authorize", grant=got["grant"],
                                   **self.signed(got["authorize"], touch)) == (200, {"ok": True})
        return got["grant"]

    async def enroll(self, code, key, kind="hardware", label="first", touch=None, **change):
        grant = await self.start(code, kind, label, touch)
        status, options = await self.post("enroll/options", grant=grant)
        assert status == 200, options
        if kind == "device":
            change = {"flags": UP | UV | AT, "transports": ("internal",), **change}
        return await self.post("enroll/finish", grant=grant, **self.made(options, key, **change))


@pytest.fixture
def world(rig, tmp_path):  # noqa: F811
    @contextlib.asynccontextmanager
    async def start(**kw):
        clock, keys = Clock(), []
        store = Store(tmp_path / "webui", wall=clock, mono=clock)
        try:
            async with rig(store=store, **kw) as r:
                w = World(r, store, clock, keys)
                w.auth.clocks = (clock, clock)
                yield w
                audit = tmp_path / "webui" / "audit.jsonl"
                said = "\n".join(w.refusals) + (audit.read_text() if audit.exists() else "")
                for secret in w.secrets:
                    assert secret not in said
        finally:
            for key in keys:
                key.close()

    return start


def run(scenario):
    asyncio.run(scenario())


# --- the ceremonies that work ---


def test_first_key_then_login_then_the_guest_page(world):
    async def go():
        async with world() as w:
            b = Browser(w)
            nothing = {"session": None, "enrolled": {"key": False, "device": False}, "window": None}
            assert await b.state() == nothing
            code, key = w.window(), w.key()
            assert await b.state() == {**nothing, "window": {"kind": "hardware", "label": "first"}}

            grant = await b.start(code.lower().replace("-", " "))
            _, options = await b.post("enroll/options", grant=grant)
            public = options["publicKey"]
            assert public["attestation"] == "none" and public["rp"]["id"] == "chat.example.com"
            assert public["authenticatorSelection"]["authenticatorAttachment"] == "cross-platform"
            assert (await b.post("enroll/finish", grant=grant, **b.made(options, key)))[0] == 200
            assert b.token is None      # enrolling is not logging in
            assert await b.state() == {**nothing, "enrolled": {"key": True, "device": False}}

            _, options = await b.post("login/options", **{"with": "key"})
            assert options["publicKey"]["userVerification"] == "discouraged"
            assert options["publicKey"]["allowCredentials"] == [{"type": "public-key", "id": b64u(key.id)}]
            assert await b.post("login", **{"with": "key"}, **b.signed(options, key)) == (200, {"ok": True})
            assert (await b.state())["session"] == {"kind": "hardware", "role": "guest"}
            assert (await w.r.get("/", b.token))[0] == 200
            await w.r.ws(b.token)
            (child,) = w.r.children()
            assert child["argv"][3:] == ["guest", w.r.sessions.lookup(b.token).session_id]
            assert w.store.load()[b64u(key.id)].counter == b.count
            assert [r["event"] for r in w.store.read_audit().records] == [
                "window_opened", "window_closed", "enrollment", "login"]
            assert w.store.read_audit().records[-1]["forwarded_for"] == HERE

    run(go)


def test_second_key_needs_the_touch_of_an_enrolled_hardware_key(world):
    async def go():
        async with world() as w:
            b, first = await w.first_key()
            second = w.key()
            _, got = await b.post("enroll/start", code=w.window(label="spare"), kind="hardware", label="spare")
            assert got["authorize"]["publicKey"]["userVerification"] == "discouraged"
            assert [c["id"] for c in got["authorize"]["publicKey"]["allowCredentials"]] == [b64u(first.id)]
            assert (await b.post("enroll/options", grant=got["grant"]))[0] == 403       # no touch
            # That ended the grant, so the touch comes too late.
            assert (await b.post("enroll/authorize", grant=got["grant"],
                                 **b.signed(got["authorize"], first)))[0] == 403
            assert len(w.store.load()) == 1

            status, done = await b.enroll(w.window(label="spare"), second, label="spare", touch=first)
            assert status == 200 and len(w.store.load()) == 2
            assert await b.login(second) == 200

    run(go)


def test_finish_without_the_touch_is_refused_even_with_a_creation_challenge(world):
    """The page is the attacker's: `finish` must not rely on `options` having been asked first."""
    async def go():
        async with world() as w:
            b, _ = await w.first_key()
            _, got = await b.post("enroll/start", code=w.window(label="evil"), kind="hardware", label="evil")
            cid, challenge = w.auth._challenge("enroll-create", got["grant"], None)
            forged = b.made({"cid": cid, "publicKey": {"challenge": challenge}}, w.key())
            assert (await b.post("enroll/finish", grant=got["grant"], **forged))[0] == 403
            assert len(w.store.load()) == 1

    run(go)


def test_what_does_not_count_as_the_touch(world):
    async def go():
        async with world() as w:
            b, first = await w.first_key()
            phone = await w.device(b, first)

            async def authorize(sign) -> int:
                _, got = await b.post("enroll/start", code=w.window(label="x"), kind="hardware", label="x")
                body = await sign(got)
                status, _ = await b.post("enroll/authorize", grant=got["grant"], **body)
                assert (await b.post("enroll/options", grant=got["grant"]))[0] == 403
                return status

            async def device_key(got):
                return b.signed(got["authorize"], phone, flags=UP | UV)

            async def stranger(got):
                return b.signed(got["authorize"], w.key())

            async def login_touch(got):     # a touch the owner meant as a login
                return b.signed((await b.post("login/options", **{"with": "key"}))[1], first)

            async def other_challenge(got):
                wrong = {"cid": got["authorize"]["cid"], "publicKey": {"challenge": b64u(b"x" * 32)}}
                return b.signed(wrong, first)

            async def other_grant(got):
                _, newer = await b.post("enroll/start", code=w.window(label="y"), kind="hardware", label="y")
                return b.signed(newer["authorize"], first)

            async def no_touch_flag(got):
                return b.signed(got["authorize"], first, flags=0)

            before = len(w.audited())
            for sign in (device_key, stranger, login_touch, other_challenge, other_grant, no_touch_flag):
                assert await authorize(sign) == 403, sign.__name__
            assert w.audited()[before::2] == ["wrong-kind", "unknown-credential", "bad-challenge", "bad-challenge",
                                              "bad-challenge", "other"]
            # And the reverse: a touch for an enrollment does not log in.
            _, got = await b.post("enroll/start", code=w.window(label="x"), kind="hardware", label="x")
            assert (await b.post("login", **{"with": "key"}, **b.signed(got["authorize"], first)))[0] == 403
            assert b.token is None and len(w.store.load()) == 2

    run(go)


@pytest.mark.parametrize("role", ["owner", "guest"])
def test_device_passkey_and_its_role(world, role):
    async def go():
        async with world() as w:
            b, first = await w.first_key()
            phone = await w.device(b, first, role)
            assert (await b.state())["enrolled"] == {"key": True, "device": True}
            _, options = await b.post("login/options", **{"with": "device"})
            assert options["publicKey"]["userVerification"] == "required"
            assert [c["id"] for c in options["publicKey"]["allowCredentials"]] == [b64u(phone.id)]
            assert await b.login(phone, "device") == 403                     # touched, but no fingerprint or PIN
            assert w.audited()[-1] == "no-user-verification" and b.token is None
            assert await b.login(phone, "device", flags=UP | UV) == 200
            assert (await b.state())["session"] == {"kind": "device", "role": role}
            await w.r.ws(b.token)
            assert [c["argv"][3] for c in w.r.children()] == [role]

    run(go)


def test_a_device_needs_the_touch_also_as_the_first_key(world):
    async def go():
        async with world() as w:
            b, code = Browser(w), w.window("device", "phone")
            status, got = await b.post("enroll/start", code=code, kind="device", label="phone")
            assert status == 409 and "security key" in got["error"]
            assert w.store.peek_window() is not None        # the code was not spent for nothing

    run(go)


def test_recovery_takes_the_code_alone_and_is_loud(world):
    async def go():
        async with world() as w:
            b, _ = await w.first_key()
            found = w.key()
            status, done = await b.enroll(w.window(label="new", recover=True), found, label="new")
            assert status == 200 and done["kind"] == "hardware"
            assert await b.login(found) == 200
            assert w.audited("window_opened") == [None, "recover"]
            assert w.audited("enrollment") == [None, "recover"]
            assert any("RECOVERY" in line for line in w.r.logs.lines)
            with pytest.raises(ValueError):
                w.store.open_window("device", "phone", recover=True)

    run(go)


# --- single use, one purpose, in time ---


def test_replays(world):
    async def go():
        async with world() as w:
            b, key = await w.first_key()
            _, options = await b.post("login/options", **{"with": "key"})
            answer = b.signed(options, key)
            assert (await b.post("login", **{"with": "key"}, **answer))[0] == 200
            b.token = None
            assert (await b.post("login", **{"with": "key"}, **answer))[0] == 403
            assert w.audited() == ["bad-challenge"]

            # A failed try spends the challenge as well.
            _, options = await b.post("login/options", **{"with": "key"})
            good = b.signed(options, key)
            assert (await b.post("login", **{"with": "key"}, **{**good, "id": "QUFB"}))[0] == 403
            assert (await b.post("login", **{"with": "key"}, **good))[0] == 403

            # A code works once, and so does a grant.
            code = w.window(label="spare", recover=True)
            grant = await b.start(code, label="spare")
            assert (await b.post("enroll/start", code=code, kind="hardware", label="spare"))[0] == 403
            _, one = await b.post("enroll/options", grant=grant)
            _, two = await b.post("enroll/options", grant=grant)
            assert (await b.post("enroll/finish", grant=grant, **b.made(one, w.key())))[0] == 200
            assert (await b.post("enroll/finish", grant=grant, **b.made(two, w.key())))[0] == 403
            assert len(w.store.load()) == 2

    run(go)


def test_wrong_button(world):
    async def go():
        async with world() as w:
            b, key = await w.first_key()
            phone = await w.device(b, key)
            _, options = await b.post("login/options", **{"with": "key"})
            body = b.signed(options, phone, flags=UP | UV)
            assert (await b.post("login", **{"with": "device"}, **body))[0] == 403      # a challenge of the other
            assert await b.login(phone, "key", flags=UP | UV) == 403                    # a key of the other
            assert await b.login(key, "device", flags=UP | UV) == 403
            assert w.audited() == ["bad-challenge", "wrong-kind", "wrong-kind"]
            assert (await b.post("login/options", **{"with": "hardware"}))[0] == 403

    run(go)


def test_time_limits(world):
    async def go():
        async with world() as w:
            b, key = await w.first_key()
            for wait, status in ((119, 200), (120, 403)):
                _, options = await b.post("login/options", **{"with": "key"})
                answer = b.signed(options, key)
                w.clock.now += wait
                assert (await b.post("login", **{"with": "key"}, **answer))[0] == status

            grant = await b.start(w.window(label="a", recover=True), label="a")
            w.clock.now += 120
            assert (await b.post("enroll/options", grant=grant))[0] == 403
            code = w.window(label="b", recover=True)
            w.clock.now += 600
            assert (await b.post("enroll/start", code=code, kind="hardware", label="b"))[0] == 403
            assert w.audited() == ["bad-challenge", "window", "window"]
            assert w.audited("window_closed")[-1] == "expired"

    run(go)


def test_wrong_codes_close_the_window(world):
    async def go():
        async with world() as w:
            b, code = Browser(w), w.window()
            for kind, label in (("device", "first"), ("hardware", "other")):        # the right code for another key
                assert (await b.post("enroll/start", code=code, kind=kind, label=label))[0] == 403
            for _ in range(3):
                assert (await b.post("enroll/start", code="0000-0000-0000", kind="hardware", label="first"))[0] == 403
            assert w.store.peek_window() is None
            assert (await b.post("enroll/start", code=code, kind="hardware", label="first"))[0] == 403
            assert w.audited("window_failed") == ["wrong-kind-or-label"] * 2 + ["wrong-code"] * 3
            assert w.audited() == ["window"] * 6 and len(set(w.refusals)) == 1

    run(go)


# --- the counter, and keys that go away ---


def test_a_counter_that_did_not_rise(world):
    async def go():
        async with world() as w:
            b, key = await w.first_key()
            assert await b.login(key, count=50) == 200
            b.token = None
            for count in (50, 49, 0):
                assert await b.login(key, count=count) == 403
            cred = w.store.load()[b64u(key.id)]
            assert cred.clone_warning_at is not None and cred.counter == 50
            assert w.audited() == ["counter"] * 3 and len(w.audited("counter_warning")) == 3
            assert await b.login(key, count=51) == 200      # marked, not locked out

    run(go)


def test_a_key_revoked_in_the_middle(world):
    async def go():
        async with world() as w:
            b, key = await w.first_key()
            _, options = await b.post("login/options", **{"with": "key"})
            _, started = await b.post("enroll/start", code=w.window(label="x"), kind="hardware", label="x")
            assert (await b.post("enroll/authorize", grant=started["grant"],
                                 **b.signed(started["authorize"], key)))[0] == 200
            spare = w.key()
            w.store.add(credential_id=b64u(spare.id), x=int.from_bytes(spare.x, "big"),
                        y=int.from_bytes(spare.y, "big"), counter=0, label="spare", kind="hardware",
                        rp_id=SITE.rp_id)
            w.store.revoke(b64u(key.id))
            assert (await b.post("login", **{"with": "key"}, **b.signed(options, key)))[0] == 403
            assert w.audited()[-1] == "unknown-credential"
            # What it had authorized ends with it.
            assert (await b.post("enroll/options", grant=started["grant"]))[0] == 403

    run(go)


def test_a_key_for_another_host_name_does_not_count(world):
    async def go():
        async with world() as w:
            old = w.key()
            w.store.add(credential_id=b64u(old.id), x=int.from_bytes(old.x, "big"), y=int.from_bytes(old.y, "big"),
                        counter=0, label="old", kind="hardware", rp_id="old.example.com")
            b = Browser(w)
            assert (await b.state())["enrolled"] == {"key": False, "device": False}
            assert await b.login(old) == 403
            assert (await b.enroll(w.window(), w.key()))[0] == 200      # the first key for THIS name

    run(go)


# --- what may be enrolled ---


def test_registrations_that_are_refused(world):
    rs256 = {1: 3, 3: -257, -1: bytes(256), -2: b"\1\0\1"}

    async def go():
        async with world() as w:
            b, first = await w.first_key()

            async def refused(kind="hardware", **change) -> str:
                touch = first if kind == "device" else None
                code = w.window(kind, "x", recover=kind == "hardware")
                status, got = await b.enroll(code, w.key(), kind, "x", touch=touch, **change)
                assert status == 403, change
                return got["error"]

            from tests.softkey import cbor

            assert "passkey" in await refused(flags=UP | AT | BE)
            for transports in (["internal"], ["usb", "hybrid"]):
                assert "passkey" in await refused(transports=transports)
            assert "RS256" in await refused(cose=cbor(rs256))
            assert "did not verify the user" in await refused("device", flags=UP | AT)
            assert "attestation" in await refused(fmt="packed")
            assert "another origin" in await refused(origin="https://evil.example.com")
            assert w.audited() == ["wrong-kind"] * 3 + ["unsupported-key", "no-user-verification", "unsupported-key",
                                                        "wrong-origin"]
            _, got = await b.enroll(w.window(label="again", recover=True), first, label="again")
            assert got["error"] == "This key is already enrolled."
            assert len(w.store.load()) == 1

    run(go)


# --- refusals and limits ---


def test_a_stranger_gets_one_sentence_and_the_audit_log_the_reason(world):
    async def go():
        async with world() as w:
            b, key = await w.first_key()
            assert await b.login(w.key()) == 403
            assert await b.login(key, signature_over=b"something else") == 403
            assert await b.login(key, origin="https://evil.example.com") == 403
            assert await b.login(key, rp="evil.example.com") == 403
            assert await b.login(key, kind="webauthn.create") == 403
            assert w.audited() == ["unknown-credential", "bad-signature", "wrong-origin", "wrong-origin",
                                   "bad-challenge"]
            _, options = await b.post("login/options", **{"with": "key"})
            good = {"with": "key", **b.signed(options, key)}
            for bad in ({}, {**good, "extra": "1"}, {k: v for k, v in good.items() if k != "with"},
                        {**good, "signature": 5}, {**good, "id": None}, {**good, "cid": ["x"]}):
                assert (await b.post("login", **bad))[0] == 403
            assert (await b.post("login", **good))[0] == 200        # none of them reached the challenge
            assert len(set(w.refusals)) == 1

    run(go)


def test_challenges_are_bounded(world, monkeypatch):
    monkeypatch.setattr(auth_mod, "MAX_CHALLENGES", 40)

    async def go():
        async with world() as w:
            b, key = await w.first_key()
            for _ in range(auth_mod.MAX_CHALLENGES_PER_ADDRESS):
                assert (await b.post("login/options", **{"with": "key"}))[0] == 200
            assert (await b.post("login/options", **{"with": "key"}))[0] == 429
            assert w.audited() == ["rate-limited"]
            other = Browser(w, THERE)
            assert await other.login(key) == 200        # only that address waits
            # Many addresses: the table does not grow, and the next one still gets in.
            for i in range(60):
                flood = Browser(w, f"2001:db8:0:{i:x}::1")
                assert (await flood.post("login/options", **{"with": "key"}))[0] == 200
                assert len(w.auth.challenges) <= 40
            assert await Browser(w, None).login(key, count=900) == 200
            w.clock.now += 120
            assert (await b.post("login/options", **{"with": "key"}))[0] == 200
            assert len(w.auth.challenges) == 1

    run(go)


def test_failures_slow_an_address_down_but_lock_no_key(world):
    async def go():
        async with world() as w:
            _, key = await w.first_key()
            limit = auth_mod.MAX_FAILURES_PER_ADDRESS
            for i in range(limit):
                # One IPv6 network is one address, and what the client wrote in front of it does not count.
                bad = Browser(w, f"{i}.example, 2001:db8::{i:x}")
                assert (await bad.post("login", **{"with": "key"}))[0] == 403
            bad = Browser(w, "2001:db8::ffff")
            for _ in range(5):
                assert await bad.login(key) == 429
            assert w.audited() == ["other"] * limit + ["rate-limited"]      # one record for the blocked ones
            good = Browser(w)
            assert await good.login(key) == 200
            w.clock.now += auth_mod.FAILURE_WINDOW_SECONDS
            assert await bad.login(key, count=900) == 200

            # Without a forwarded address nobody is made to wait for somebody else.
            unknown = Browser(w, None)
            for _ in range(limit + 5):
                assert (await unknown.post("login", **{"with": "key"}))[0] == 403
            assert await unknown.login(key, count=901) == 200

    run(go)


def test_a_flood_does_not_fill_the_audit_log(world, monkeypatch):
    monkeypatch.setattr(auth_mod, "MAX_AUDITED_PER_MINUTE", 10)

    async def go():
        async with world() as w:
            b = Browser(w, None)
            for _ in range(15):
                assert (await b.post("login"))[0] == 403
            assert len(w.audited()) == 10
            w.clock.now += 60
            assert (await b.post("login"))[0] == 403
            assert len(w.audited()) == 11

    run(go)


def test_too_many_sessions_and_a_store_that_fails(world):
    async def go():
        async with world() as w:
            b, key = await w.first_key()
            for _ in range(8):
                assert await b.login(key) == 200
            b.token = None
            assert await b.login(key) == 429 and "logout-all" in w.refusals[-1]
            w.r.ui.gated.end_all()

            # No audit record, no login.
            def broken(event, **kw):
                raise auth_mod.StoreError("disk full")

            w.store.audit = broken
            assert await b.login(key) == 503 and b.token is None
            assert len(w.r.sessions) == 0
            del w.store.audit
            (w.store.folder / "credentials.json").write_text("{}")
            assert await b.login(key) == 503
            assert (await w.r.get("/auth/state"))[0] == 503

    run(go)


def test_logout_all_and_revoke_reach_a_running_server(world):
    async def go():
        async with world() as w:
            b, key = await w.first_key()
            assert await b.login(key) == 200
            ws = await w.r.ws(b.token)
            w.store.end_all_sessions()
            await until(lambda: len(w.r.sessions) == 0)
            assert (await ws.receive(timeout=10)).data == 4401
            assert await b.login(key) == 200
            await asyncio.sleep(0.2)            # several checks: one logout-all ends nothing later
            assert len(w.r.sessions) == 1
            w.store.revoke(b64u(key.id))
            await until(lambda: len(w.r.sessions) == 0)

    run(go)


def test_a_login_right_after_logout_all_stays(world):
    async def go():
        async with world(check_seconds=3600) as w:
            b, key = await w.first_key()
            assert await b.login(key) == 200
            w.store.end_all_sessions()
            old, b.token = b.token, None
            assert await b.login(key) == 200
            await w.r.ui.gated.check()
            assert w.r.sessions.lookup(old) is None and w.r.sessions.lookup(b.token) is not None

    run(go)


# --- the page ---


class _Page(HTMLParser):
    def __init__(self, text: str):
        super().__init__()
        self.links, self.bad, self.ids, self._script = [], [], set(), False
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self._script = tag == "script"
        self.links += [v for k, v in attrs.items() if k in ("src", "href", "action")]
        self.bad += [k for k in attrs if k.startswith("on") or k == "style"] + [tag] * (tag in ("style", "iframe", "base"))
        if tag == "script" and "src" not in attrs:
            self.bad.append("script")
        if "id" in attrs:
            self.ids.add(attrs["id"])

    def handle_data(self, data):
        if self._script and data.strip():
            self.bad.append(data)


def test_the_login_page(world):
    async def go():
        async with world() as w:
            status, headers, body = await w.r.get("/login")
            assert status == 200 and headers["cache-control"] == "no-store"
            policy = headers["content-security-policy"]
            assert "script-src 'self';" in policy and "unsafe-inline" not in policy
            page = _Page(body.decode())
            assert not page.bad
            assert sorted(page.links) == ["/login/static/login.css", "/login/static/login.js",
                                          "/theme/theme.css", "/theme/theme.js"]
            files = {}
            for link in page.links:
                status, headers, raw = await w.r.get(link)
                assert status == 200 and headers["content-security-policy"] == policy
                if link.startswith("/login/"):
                    files[link.rpartition(".")[2]] = raw.decode()
                else:  # the page theme: its one url() is the font, on this host
                    assert raw.decode().count("url(") == raw.decode().count('url("/theme/font")')
                    assert not re.search(r"(?i)https?:|wss?:|@import", raw.decode())
            for text in (body.decode(), *files.values()):
                assert not re.search(r"(?i)https?:|wss?:|[\"'(]//|@import|url\(", text)
            assert not re.search(r"innerHTML|outerHTML|insertAdjacent|document\.write|eval\(|Function\(", files["js"])
            assert set(re.findall(r"\$\('([\w-]+)'\)", files["js"])) <= page.ids
            # It calls the routes that exist.
            routes = {r.resource.canonical for r in w.r.ui._runners[1].app.router.routes()}
            used = set(re.findall(r"'(/auth/[\w/-]+)'", files["js"]))
            assert used == {r for r in routes if r.startswith("/auth/")} - {"/auth/logout"}

    run(go)


def test_refusal_reasons_are_the_stores():
    import inspect

    from luxe.webui import webauthn
    from luxe.webui.store import REFUSAL_REASONS

    used = set(re.findall(r'Refused\(\s*"([\w-]+)"', inspect.getsource(auth_mod)))
    used |= set(re.findall(r'",?\s+"([a-z]+(?:-[a-z]+)+)"\)', inspect.getsource(webauthn)))
    assert {"wrong-origin", "bad-signature", "window"} <= used <= set(REFUSAL_REASONS)
    assert auth_mod.GRANT_SECONDS == auth_mod.CHALLENGE_SECONDS == 120
    assert (serve.CHECK_SECONDS, gate.COOKIE) == (5.0, "__Host-luxe")
