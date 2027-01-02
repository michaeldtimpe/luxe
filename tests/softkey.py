"""A security key in software for the tests: openssl makes the P-256 key and the signatures, this file builds the
CBOR, the authenticator data and clientDataJSON by hand. It shares no code with `luxe.webui.webauthn` on purpose.

Every part of a ceremony can be chosen, so that a test can make a deliberately wrong one: `origin=`, `rp=`,
`kind=`, `count=`, `flags=`, another challenge, and `signature_over=` for a signature that does not match."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import struct
import subprocess
import tempfile

RP, ORIGIN = "example.com", "https://example.com"
N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
UP, UV, BE, BS, AT, ED = 0x01, 0x04, 0x08, 0x10, 0x40, 0x80


def openssl(*args: str, data: bytes | None = None) -> bytes:
    """Run the openssl command line. A missing openssl is an error, never a skip: CI must not lose these checks."""
    exe = shutil.which("openssl")
    if not exe:
        raise RuntimeError("the openssl command line is not on this machine; the WebAuthn tests need it")
    return subprocess.run([exe, *args], input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          check=True).stdout


def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def cbor(v):
    def head(major, n):
        if n < 24:
            return bytes([major << 5 | n])
        for code, fmt, top in ((24, ">B", 1 << 8), (25, ">H", 1 << 16), (26, ">I", 1 << 32), (27, ">Q", 1 << 64)):
            if n < top:
                return bytes([major << 5 | code]) + struct.pack(fmt, n)
    if isinstance(v, int):
        return head(0, v) if v >= 0 else head(1, -1 - v)
    if isinstance(v, bytes):
        return head(2, len(v)) + v
    if isinstance(v, str):
        return head(3, len(v.encode())) + v.encode()
    return head(5, len(v)) + b"".join(cbor(k) + cbor(x) for k, x in v.items())


def der(r, s):
    def num(i):
        b = i.to_bytes(max(1, (i.bit_length() + 8) // 8), "big")
        return b"\x02" + bytes([len(b)]) + b
    body = num(r) + num(s)
    return b"\x30" + bytes([len(body)]) + body


def undo_der(sig):
    n = sig[3]
    return int.from_bytes(sig[4:4 + n], "big"), int.from_bytes(sig[6 + n:], "big")


def client_data(kind, challenge, origin=ORIGIN, **more):
    """`challenge` is the base64url text the server put in the options."""
    return json.dumps({"type": kind, "challenge": challenge, "origin": origin, "crossOrigin": False, **more}).encode()


def auth_data(flags=UP, count=1, rp=RP, tail=b""):
    return hashlib.sha256(rp.encode()).digest() + bytes([flags]) + struct.pack(">I", count) + tail


class SoftKey:
    def __init__(self):
        self.dir = tempfile.mkdtemp()
        self.pem = os.path.join(self.dir, "k.pem")
        openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", self.pem)
        pub = openssl("ec", "-in", self.pem, "-pubout", "-outform", "DER")
        assert pub[-65] == 4
        self.x, self.y = pub[-64:-32], pub[-32:]
        self.id = os.urandom(48)

    def close(self):
        shutil.rmtree(self.dir)

    def sign(self, data):
        return openssl("dgst", "-sha256", "-sign", self.pem, data=data)

    def cose(self, **change):
        k = {1: 2, 3: -7, -1: 1, -2: self.x, -3: self.y}
        k.update(change.pop("change", {}))
        return cbor(k)

    def attested(self, cose=None):
        return bytes(16) + struct.pack(">H", len(self.id)) + self.id + (self.cose() if cose is None else cose)

    def attestation(self, flags=UP | AT, count=1, rp=RP, cose=None, fmt="none", stmt=None, tail=b""):
        return cbor({"fmt": fmt, "attStmt": stmt or {},
                     "authData": auth_data(flags, count, rp, self.attested(cose) + tail)})

    def register(self, challenge, origin=ORIGIN, kind="webauthn.create", **k):
        """The two byte strings a browser returns from navigator.credentials.create()."""
        return self.attestation(**k), client_data(kind, challenge, origin)

    def assertion(self, challenge, count=2, flags=UP, rp=RP, origin=ORIGIN, kind="webauthn.get", tail=b"",
                  signature_over=None, **more):
        """(authenticatorData, clientDataJSON, signature) as from navigator.credentials.get()."""
        a, c = auth_data(flags, count, rp, tail), client_data(kind, challenge, origin, **more)
        signed = a + hashlib.sha256(c).digest() if signature_over is None else signature_over
        return a, c, self.sign(signed)
