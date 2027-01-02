"""`luxe.webui.webauthn`: full ceremonies with the software key, every refusal, and known answers from openssl.

openssl is required. Without it these tests FAIL (never skip), so CI cannot silently lose the signature checks."""

from __future__ import annotations

import hashlib
import json

import pytest

from luxe.webui import webauthn as W
from tests.softkey import (AT, BE, BS, ED, N, ORIGIN, RP, UP, UV, SoftKey, auth_data, b64u, cbor, client_data, der,
                           openssl, undo_der)

CHALLENGE = b"c" * 32
SENT = b64u(CHALLENGE)
FLAG_NAMES = ("user_present", "user_verified", "backup_eligible", "backup_state")


@pytest.fixture(scope="module")
def keys():
    made = SoftKey(), SoftKey()
    yield made
    for k in made:
        k.close()


@pytest.fixture(scope="module")
def key(keys):
    return keys[0]


def cred(k, count=1):
    return {"x": int.from_bytes(k.x, "big"), "y": int.from_bytes(k.y, "big"), "count": count}


def register(k, require_uv=None, **over):
    att, client = k.register(over.pop("challenge", SENT), **over)
    more = {} if require_uv is None else {"require_user_verification": require_uv}
    return W.verify_registration(att, client, CHALLENGE, ORIGIN, RP, **more)


def assertion(k, stored=1, require_uv=None, signer=None, **over):
    a, c, s = (signer or k).assertion(over.pop("challenge", SENT), **over)
    more = {} if require_uv is None else {"require_user_verification": require_uv}
    return W.verify_assertion(a, c, s, cred(k, stored), CHALLENGE, ORIGIN, RP, **more)


def refused(word, call, *args, **kwargs):
    with pytest.raises(W.Bad) as e:
        call(*args, **kwargs)
    assert word in str(e.value)
    return e.value


# ---------------------------------------------------------------- good ceremonies
def test_registration_gives_the_credential(key):
    got = register(key)
    assert (got["id"], got["x"], got["y"], got["count"]) == (key.id, cred(key)["x"], cred(key)["y"], 1)


def test_assertion_gives_the_counter(key):
    assert assertion(key, count=7)["count"] == 7


def test_extension_answers_are_parsed_and_not_used(key):
    assert assertion(key, flags=UP | ED, tail=cbor({"x": 1}))["count"] == 2
    refused("authenticator data", assertion, key, flags=UP | ED, tail=cbor(5))
    refused("authenticator data", assertion, key, tail=b"\x00")


# ---------------------------------------------------------------- the flags
@pytest.mark.parametrize("uv", [0, UV])
@pytest.mark.parametrize("be", [0, BE])
@pytest.mark.parametrize("bs", [0, BS])
def test_flags_are_returned_for_each_combination(key, uv, be, bs):
    sent = UP | uv | be | bs
    want = (True, bool(uv), bool(be), bool(bs))
    for got, byte in ((register(key, flags=sent | AT), sent | AT), (assertion(key, flags=sent), sent)):
        assert got["flags"] == byte
        assert tuple(got[n] for n in FLAG_NAMES) == want


def test_require_user_verification(key):
    refused("verify", register, key, require_uv=True)
    refused("verify", assertion, key, require_uv=True)
    assert register(key, require_uv=True, flags=UP | UV | AT)["user_verified"] is True
    assert assertion(key, require_uv=True, flags=UP | UV)["user_verified"] is True
    assert assertion(key, require_uv=False)["user_verified"] is False


def test_touch_is_always_required(key):
    refused("touched", register, key, flags=AT)
    refused("touched", assertion, key, flags=0)
    refused("touched", assertion, key, flags=UV, require_uv=True)


# ---------------------------------------------------------------- refusals
@pytest.mark.parametrize("word, over", [
    ("origin", {"origin": "https://evil.example"}),
    ("origin", {"origin": ORIGIN + "/"}),
    ("another site", {"rp": "evil.example"}),
    ("wrong type", {"kind": "webauthn.create"}),
    ("another challenge", {"challenge": b64u(b"d" * 32)}),
    ("another challenge", {"challenge": SENT + "="}),
    ("another challenge", {"challenge": "\ud800"}),
    ("frame", {"crossOrigin": True}),
    ("frame", {"crossOrigin": "false"}),
    ("authenticator data", {"flags": UP | AT}),
    ("signature is not valid", {"signature_over": b"something else"}),
])
def test_assertion_refusals(key, word, over):
    refused(word, assertion, key, **over)


@pytest.mark.parametrize("word, over", [
    ("origin", {"origin": "https://evil.example"}),
    ("another site", {"rp": "evil.example"}),
    ("wrong type", {"kind": "webauthn.get"}),
    ("another challenge", {"challenge": b64u(b"d" * 32)}),
    ("authenticator data", {"flags": UP}),
])
def test_registration_refusals(key, word, over):
    refused(word, register, key, **over)


def test_another_keys_signature_is_refused(keys):
    refused("signature is not valid", assertion, keys[0], signer=keys[1])


@pytest.mark.parametrize("count", [1, 5])
def test_a_counter_that_did_not_go_up_is_counter_bad(key, count):
    with pytest.raises(W.CounterBad):
        assertion(key, stored=5, count=count)


def test_counter_bad_only_after_the_signature_was_good(key):
    e = refused("signature is not valid", assertion, key, stored=5, count=1, signature_over=b"no")
    assert not isinstance(e, W.CounterBad)


def test_zero_counters_are_not_compared(key):
    assert assertion(key, stored=5, count=0)["count"] == 0  # the caller must not store a lower value
    assert assertion(key, stored=0, count=0)["count"] == 0
    assert assertion(key, stored=0, count=3)["count"] == 3


@pytest.mark.parametrize("name, cose", [
    ("RS256", {1: 3, 3: -257, -1: b"\x01" * 256, -2: b"\x01\x00\x01"}),
    ("EdDSA", {1: 1, 3: -8, -1: 6, -2: b"\x02" * 32}),
])
def test_unsupported_algorithm_is_named(key, name, cose):
    e = refused("ES256 only", register, key, cose=cbor(cose))
    assert name in str(e)


@pytest.mark.parametrize("cose", [
    cbor({1: 2, 3: {}}), cbor({1: 2, 3: 12345}), cbor({}), cbor(5),
])
def test_other_key_shapes_are_refused(key, cose):
    refused("ES256 only", register, key, cose=cose)


def test_a_point_off_the_curve_is_refused(key):
    refused("not on the curve", register, key, cose=key.cose(change={-3: bytes(32)}))
    a, c, s = key.assertion(SENT)
    refused("not on the curve", W.verify_assertion, a, c, s, {**cred(key), "y": 1}, CHALLENGE, ORIGIN, RP)


@pytest.mark.parametrize("fmt", ["packed", "fido-u2f", "apple", "tpm"])
def test_other_attestation_formats_are_named(key, fmt):
    e = refused("attestation", register, key, fmt=fmt, stmt={"alg": -7, "sig": b"x"})
    assert f'"{fmt}"' in str(e) and '"none"' in str(e)


def test_an_unknown_format_is_not_echoed(key):
    e = refused("attestation", register, key, fmt="<script>")
    assert "<script>" not in str(e)


def test_a_statement_with_format_none_is_refused(key):
    refused("attestation", register, key, stmt={"sig": b"x"})


# ---------------------------------------------------------------- oversized and malformed input
@pytest.mark.parametrize("raw", [
    b"", b"\x00" * (W.MAX_CBOR + 1), cbor(b"x" * W.MAX_CBOR),
    b"\x18\x01",                 # not the shortest form
    b"\x19\x00\x18",             # not the shortest form
    b"\x1c", b"\x18",            # reserved length, cut off
    b"\x5f\x41a\xff",            # indefinite length
    b"\x81\x00", b"\xf5",        # an array, a simple value
    b"\x42a",                    # shorter than it says
    b"\x62\xff\xfe",             # not UTF-8
    b"\xbb" + b"\xff" * 8,       # a huge map
    b"\xa2\x00\x00\x00\x00",     # a repeated key
    b"\xa1\x41a\x00",            # a byte string as a key
    b"\xa1\x00" * 6 + b"\x00",   # too deep
    b"\x00\x00",                 # bytes left over
])
def test_malformed_cbor(raw):
    refused("CBOR", W.cbor_one, raw)


@pytest.mark.parametrize("raw", [
    b"AAAA", b"[]", b"{}", b"\xff", b"[" * 2000, b"x" * (W.MAX_CLIENT_DATA + 1),
    json.dumps({"type": 1, "challenge": SENT, "origin": ORIGIN}).encode(),
])
def test_malformed_client_data(key, raw):
    a, _, s = key.assertion(SENT)
    refused("browser's answer", W.verify_assertion, a, raw, s, cred(key), CHALLENGE, ORIGIN, RP)


def test_client_data_over_the_limit_is_refused_even_when_valid(key):
    refused("too long", assertion, key, extra="x" * W.MAX_CLIENT_DATA)


def test_malformed_authenticator_data(key):
    c = client_data("webauthn.get", SENT)
    for raw in (b"", auth_data()[:36]):
        refused("authenticator data", W.verify_assertion, raw, c, b"x", cred(key), CHALLENGE, ORIGIN, RP)
    # an id length of 0, beyond the limit, and beyond the data
    for tail in (bytes(16) + b"\x00\x00", bytes(16) + b"\x04\x00" + b"i" * 1024, bytes(16) + b"\x00\x30abc", b""):
        att = cbor({"fmt": "none", "attStmt": {}, "authData": auth_data(UP | AT, tail=tail)})
        refused("authenticator data", W.verify_registration, att, client_data("webauthn.create", SENT), CHALLENGE,
                ORIGIN, RP)


@pytest.mark.parametrize("sig", [
    b"", b"\x00" * 3, b"\x00" * 150, der(1, 1) + b"\x00", b"\x30\x06\x02\x01\x81\x02\x01\x01",
    b"\x30\x07\x02\x02\x00\x01\x02\x01\x01",
])
def test_malformed_signature(key, sig):
    a, c, _ = key.assertion(SENT)
    refused("signature is malformed", W.verify_assertion, a, c, sig, cred(key), CHALLENGE, ORIGIN, RP)


def test_strict_base64url():
    assert W.b64u_dec(W.b64u_enc(b"\x01\x02"), 2) == b"\x01\x02"
    for bad in (None, 5, "", "AQ==", "A+/B", "AB", "A", "AAAA" * 2000):
        with pytest.raises(W.Bad):
            W.b64u_dec(bad, 64)


# ---------------------------------------------------------------- known answers from openssl
def test_signatures_made_by_openssl(tmp_path):
    """The hand-written ECDSA check against an independent implementation, with its own key and no shared helper."""
    pem = str(tmp_path / "k.pem")
    openssl("genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", pem)
    pub = openssl("pkey", "-in", pem, "-pubout", "-outform", "DER")
    assert pub[-65] == 4
    x, y = int.from_bytes(pub[-64:-32], "big"), int.from_bytes(pub[-32:], "big")
    for i in range(12):
        data = b"message %d" % i
        sig = openssl("dgst", "-sha256", "-sign", pem, data=data)
        assert W.p256_verify(x, y, data, sig) is True
        assert W.p256_verify(x, y, data + b"!", sig) is False
        flipped = sig[:-1] + bytes([sig[-1] ^ 1])
        assert W.p256_verify(x, y, data, flipped) is False
        r, s = undo_der(sig)
        assert W.p256_verify(x, y, data, der(r, N - s)) is True  # the other s is valid ECDSA too
        assert W.p256_verify(x, y, data, der(r ^ 1, s)) is False
        assert W.p256_verify(x, y, data, der(0, s)) is False
        assert W.p256_verify(x, y, data, der(r, N)) is False


def test_a_missing_openssl_is_an_error_not_a_skip(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    with pytest.raises(RuntimeError, match="openssl"):
        openssl("version")


def test_assertion_signed_over_the_client_data_hash(key):
    a, c, _ = key.assertion(SENT)
    s = key.sign(a + hashlib.sha256(c + b" ").digest())
    refused("signature is not valid", W.verify_assertion, a, c, s, cred(key), CHALLENGE, ORIGIN, RP)
