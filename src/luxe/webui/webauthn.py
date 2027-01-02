"""The part of WebAuthn that `luxe webui`'s security-key login needs, standard library only.

Supported: ES256 (ECDSA on P-256 with SHA-256) and attestation "none". Nothing else.

Refused, with a `Bad` whose message says why: RS256-only and EdDSA-only authenticators (any other COSE key type), and
any attestation format other than "none", which includes self-attestation returned although "none" was asked for.
Also refused: another origin or relying-party id, the wrong ceremony type, another challenge, a cross-origin frame,
a response without user presence (touch), one without user verification when the caller requires it, a bad
signature, and a signature counter that did not go up (`CounterBad`).

It handles PUBLIC data only: public keys, signatures and what the browser returned. Every input comes from a browser,
so every length, type and nesting depth is bounded, and an input that is not exactly the expected shape raises `Bad`.
The arithmetic is not constant time: there is no secret here to leak.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re

MAX_CBOR = 4096          # an attestation object with format "none" is about 200 bytes plus the credential id
MAX_CLIENT_DATA = 2048
MAX_CRED_ID = 1023       # the limit in the WebAuthn standard
MAX_DEPTH = 4
UP, UV, BE, BS, AT, ED = 0x01, 0x04, 0x08, 0x10, 0x40, 0x80  # the bits of the authenticator flags byte

# names for the refusal messages only: nothing here is accepted because it is listed
_OTHER_ALGORITHMS = {-8: "EdDSA", -19: "Ed25519", -35: "ES384", -36: "ES512", -37: "PS256", -257: "RS256",
                     -258: "RS384", -259: "RS512", -65535: "RS1"}
_OTHER_FORMATS = ("packed", "tpm", "android-key", "android-safetynet", "fido-u2f", "apple", "compound")


class Bad(Exception):
    """The message is plain and safe to show. `reason` is for the audit log: a word from `store.REFUSAL_REASONS`."""

    def __init__(self, message: str, reason: str = "other"):
        super().__init__(message)
        self.reason = reason


class CounterBad(Bad):
    """Signature good, counter not larger than before: the key may have been copied."""


# ---------------------------------------------------------------- base64url
def b64u_enc(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def b64u_dec(s: str, limit: int) -> bytes:
    """Only the one spelling b64u_enc makes: no padding, no other alphabet, no leftover bits."""
    if not isinstance(s, str) or len(s) > (limit * 4 + 2) // 3 or not re.fullmatch(r"[A-Za-z0-9_-]+", s):
        raise Bad("A field in the key's answer is missing or malformed.")
    try:
        b = base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    except ValueError:
        raise Bad("A field in the key's answer is malformed.") from None
    if b64u_enc(b) != s:
        raise Bad("A field in the key's answer is malformed.")
    return b


# ---------------------------------------------------------------- CBOR
def cbor_next(b: bytes, at: int, depth: int = 0) -> tuple[object, int]:
    """(value, position after it). Integers, byte strings, text and maps with definite, shortest-form lengths."""
    bad = Bad("The key's answer is malformed (CBOR).")
    if len(b) > MAX_CBOR or depth > MAX_DEPTH or at >= len(b):
        raise bad
    major, n = b[at] >> 5, b[at] & 31
    at += 1
    if n >= 24:
        size = {24: 1, 25: 2, 26: 4, 27: 8}.get(n)
        if size is None or at + size > len(b):
            raise bad
        n = int.from_bytes(b[at:at + size], "big")
        at += size
        if n < (24 if size == 1 else 1 << size * 4):  # a shorter form exists
            raise bad
    if major == 0:
        return n, at
    if major == 1:
        return -1 - n, at
    if major in (2, 3):
        if n > len(b) - at:
            raise bad
        raw = bytes(b[at:at + n])
        if major == 2:
            return raw, at + n
        try:
            return raw.decode("utf-8"), at + n
        except UnicodeDecodeError:
            raise bad from None
    if major != 5 or n > (len(b) - at) // 2:  # an entry takes two bytes at least
        raise bad
    out = {}
    for _ in range(n):
        k, at = cbor_next(b, at, depth + 1)
        if not isinstance(k, (int, str)) or k in out:
            raise bad
        out[k], at = cbor_next(b, at, depth + 1)
    return out, at


def cbor_one(b: bytes) -> object:
    v, end = cbor_next(b, 0)
    if end != len(b):
        raise Bad("The key's answer is malformed (CBOR).")
    return v


# ---------------------------------------------------------------- P-256
P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
     0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5, 1)
INF = (1, 1, 0)  # Jacobian coordinates; z = 0 is the point at infinity


def on_curve(x: int, y: int) -> bool:
    return 0 <= x < P and 0 <= y < P and (y * y - (x * x * x - 3 * x + B)) % P == 0


def _double(a):
    x, y, z = a
    if not z or not y:
        return INF
    d = z * z % P
    g = y * y % P
    b = x * g % P
    m = 3 * (x - d) * (x + d) % P
    x3 = (m * m - 8 * b) % P
    return x3, (m * (4 * b - x3) - 8 * g * g) % P, 2 * y * z % P


def _add(a, b):
    if not a[2]:
        return b
    if not b[2]:
        return a
    za, zb = a[2] * a[2] % P, b[2] * b[2] % P
    ua, ub = a[0] * zb % P, b[0] * za % P
    sa, sb = a[1] * zb * b[2] % P, b[1] * za * a[2] % P
    if ua == ub:
        return _double(a) if sa == sb else INF
    h, r = (ub - ua) % P, (sb - sa) % P
    hh = h * h % P
    hhh, v = h * hh % P, ua * hh % P
    x3 = (r * r - hhh - 2 * v) % P
    return x3, (r * (v - x3) - sa * hhh) % P, h * a[2] * b[2] % P


def der_signature(sig: bytes) -> tuple[int, ...]:
    """(r, s) from SEQUENCE { INTEGER, INTEGER }, the one DER spelling only."""
    bad = Bad("The signature is malformed.")
    if not 8 <= len(sig) <= 72 or sig[0] != 0x30 or sig[1] != len(sig) - 2:  # 72: two 33-byte integers
        raise bad
    out, at = [], 2
    for _ in range(2):
        if at + 2 > len(sig) or sig[at] != 0x02:
            raise bad
        n = sig[at + 1]
        v = sig[at + 2:at + 2 + n]
        if not 1 <= n <= 33 or len(v) != n or v[0] & 0x80 or (n > 1 and v[0] == 0 and not v[1] & 0x80):
            raise bad
        out.append(int.from_bytes(v, "big"))
        at += 2 + n
    if at != len(sig):
        raise bad
    return tuple(out)


def p256_verify(x: int, y: int, data: bytes, sig: bytes) -> bool:
    """ECDSA P-256 over SHA-256(data). A high s is accepted: it is valid ECDSA and security keys do not normalise it,
    and a second spelling of a signature gains nothing because each challenge works once."""
    if not on_curve(x, y):
        raise Bad("The public key is not on the curve.")
    r, s = der_signature(sig)
    if not (1 <= r < N and 1 <= s < N):
        return False
    w = pow(s, -1, N)
    u1 = int.from_bytes(hashlib.sha256(data).digest(), "big") * w % N
    u2 = r * w % N
    q = (x, y, 1)
    table = (None, G, q, _add(G, q))
    acc = INF
    for i in range(255, -1, -1):  # u1*G + u2*Q in one pass
        acc = _double(acc)
        pick = (u1 >> i & 1) | (u2 >> i & 1) << 1
        if pick:
            acc = _add(acc, table[pick])
    if not acc[2]:
        return False
    zinv = pow(acc[2], -1, P)
    return acc[0] * zinv * zinv % P % N == r


# ---------------------------------------------------------------- WebAuthn structures
def check_client_data(raw: bytes, kind: str, challenge: bytes, origin: str) -> None:
    if len(raw) > MAX_CLIENT_DATA:
        raise Bad("The browser's answer is too long.")
    try:
        d = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise Bad("The browser's answer is malformed.") from None
    if not isinstance(d, dict) or not all(isinstance(d.get(k), str) for k in ("type", "challenge", "origin")):
        raise Bad("The browser's answer is malformed.")
    if d["type"] != kind:
        raise Bad("The browser's answer has the wrong type.", "bad-challenge")
    if not hmac.compare_digest(d["challenge"].encode("utf-8", "replace"), b64u_enc(challenge).encode()):
        raise Bad("The key signed another challenge.", "bad-challenge")
    if d["origin"] != origin:
        raise Bad("The key was used on another origin.", "wrong-origin")
    if d.get("crossOrigin", False) is not False:
        raise Bad("The key was used inside another site's frame.", "wrong-origin")


def parse_auth_data(b: bytes, rp_id: str, attested: bool, require_user_verification: bool = False) -> dict:
    """{count, flags, user_present, user_verified, backup_eligible, backup_state, and with attested: id, x, y}.
    The attested key must be there exactly when it is expected."""
    bad = Bad("The key's answer is malformed (authenticator data).")
    if len(b) < 37:
        raise bad
    if not hmac.compare_digest(b[:32], hashlib.sha256(rp_id.encode()).digest()):
        raise Bad("The key's answer is for another site.", "wrong-origin")
    flags, out, at = b[32], {"count": int.from_bytes(b[33:37], "big")}, 37
    if not flags & UP:
        raise Bad("The key was not touched.")
    if require_user_verification and not flags & UV:
        raise Bad("The key did not verify the user (no PIN or biometric check).", "no-user-verification")
    out.update(flags=flags, user_present=bool(flags & UP), user_verified=bool(flags & UV),
               backup_eligible=bool(flags & BE), backup_state=bool(flags & BS))
    if bool(flags & AT) != attested:
        raise bad
    if attested:
        if len(b) < 55:  # AAGUID (16, not used) and the id length (2)
            raise bad
        n = int.from_bytes(b[53:55], "big")
        if not 1 <= n <= MAX_CRED_ID or 55 + n > len(b):
            raise bad
        out["id"] = bytes(b[55:55 + n])
        cose, at = cbor_next(b, 55 + n)
        out["x"], out["y"] = cose_es256(cose)
    if flags & ED:  # extension answers: must parse, are not used
        ext, at = cbor_next(b, at)
        if not isinstance(ext, dict):
            raise bad
    if at != len(b):
        raise bad
    return out


def cose_es256(k: object) -> tuple[int, int]:
    """kty EC2, alg ES256, crv P-256, x, y and no other member."""
    if not isinstance(k, dict) or set(k) != {1, 3, -1, -2, -3} or (k[1], k[3], k[-1]) != (2, -7, 1) \
            or not all(isinstance(k[i], bytes) and len(k[i]) == 32 for i in (-2, -3)):
        alg = k.get(3) if isinstance(k, dict) else None
        name = _OTHER_ALGORITHMS.get(alg) if isinstance(alg, int) else None
        raise Bad("The key type is not supported (ES256 only)." + (f" This key offers {name}." if name else ""),
                  "unsupported-key")
    x, y = int.from_bytes(k[-2], "big"), int.from_bytes(k[-3], "big")
    if not on_curve(x, y):
        raise Bad("The public key is not on the curve.")
    return x, y


def verify_registration(attestation: bytes, client: bytes, challenge: bytes, origin: str, rp_id: str,
                        require_user_verification: bool = False) -> dict:
    """The new key: {id: bytes, x: int, y: int, count: int, flags: int, user_present, user_verified,
    backup_eligible, backup_state: bool}. Attestation "none" was asked for, so any other format is refused."""
    check_client_data(client, "webauthn.create", challenge, origin)
    a = cbor_one(attestation)
    fmt = a.get("fmt") if isinstance(a, dict) else None
    if isinstance(fmt, str) and fmt != "none":
        shown = f'"{fmt}"' if fmt in _OTHER_FORMATS else "of another kind"
        raise Bad(f'Unsupported attestation format {shown}: only "none" is accepted, so self-attestation is '
                  "refused too.", "unsupported-key")
    if not isinstance(a, dict) or set(a) != {"fmt", "attStmt", "authData"} or a["fmt"] != "none" \
            or a["attStmt"] != {} or not isinstance(a["authData"], bytes):
        raise Bad("The attestation is not of the kind that was asked for.")
    return parse_auth_data(a["authData"], rp_id, True, require_user_verification)


def verify_assertion(auth: bytes, client: bytes, sig: bytes, cred: dict, challenge: bytes, origin: str,
                     rp_id: str, require_user_verification: bool = False) -> dict:
    """{count: int (the new signature counter), flags: int, user_present, user_verified, backup_eligible,
    backup_state: bool}. cred: {x: int, y: int, count: int}. Raises CounterBad only after the signature was found
    good. A count of 0 is not compared and is returned as it is: do not store it over a larger one."""
    check_client_data(client, "webauthn.get", challenge, origin)
    got = parse_auth_data(auth, rp_id, False, require_user_verification)
    if not p256_verify(cred["x"], cred["y"], auth + hashlib.sha256(client).digest(), sig):
        raise Bad("The signature is not valid.", "bad-signature")
    if cred["count"] and got["count"] and got["count"] <= cred["count"]:
        raise CounterBad("The key's signature counter did not go up. The key may have been copied.")
    return got
