"""What the webui login keeps on disk: access requests, credentials, the enrollment window, the audit log.

Everything lives in `<luxe home>/webui/` (folder 0700, files 0600):

    credentials.json  the enrolled keys. PUBLIC data only: ids, public key coordinates, counters, labels.
                      A reader of this file cannot log in with it; a writer could enroll himself, so what
                      matters is that nobody else can write it.
    window.json       the open enrollment window, if there is one. A salted hash of the code, never the code.
    requests.json     who asked for access with the login page's button, and what the host granted. Hashes of the
                      page's handle and of the code, never either one.
    audit.jsonl       append-only, one record per line. The public interface has no free-text field, so chat
                      text, cookies, codes and challenges have no way in.
    logout.json       changes when `luxe webui logout-all` runs; a running server sees that and ends every session.
    lock              the flock target. Empty, never removed.

These are service state, not records of a chat, so `luxe.ephemeral` does not apply to them.

Two processes share the folder: the server (requests, counters, enrollment) and the CLI (grants, windows,
revocation). Every
read-change-write holds one exclusive flock from the read to the last fsync. Calls block on the disk and on
that lock, so an async caller runs them in a thread.

Refusals are exceptions, not return values: a caller that forgets to look does not log anybody in.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import stat
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, NamedTuple

from luxe.paths import luxe_home
from luxe.webui.webauthn import Bad, b64u_dec, on_curve

KINDS = ("hardware", "device")
ROLES = ("guest", "owner")
WINDOW_TTL_S = 600
MAX_TTL_S = 3600
MAX_WRONG_CODES = 5
REQUEST_TTL_S = 600
MAX_REQUESTS = 8
MAX_REQUESTS_PER_ADDRESS = 2
GRANT_KIND = "grant"            # of a session and in the audit log; never of a credential
GRANT_ID = "grant:"             # + the tag: the credential id of such a session. No real id has a ":".

CREDENTIALS, WINDOW, AUDIT, LOCK = "credentials.json", "window.json", "audit.jsonl", "lock"
LOGOUT, REQUESTS = "logout.json", "requests.json"

# Everything an audit record can hold. `reason` is always a word from a fixed set.
AUDIT_KEYS = ("time", "event", "credential_id", "label", "kind", "role", "forwarded_for", "browser",
              "reason")
AUDIT_EVENTS = ("login", "refusal", "enrollment", "revocation", "window_opened", "window_closed",
                "window_failed", "counter_warning", "logout_all", "access_request", "access_granted",
                "access_withdrawn", "access_failed", "access_closed")
# Events a caller reports; the store writes the others itself, next to the change they describe.
CALLER_EVENTS = ("login", "refusal")
REFUSAL_REASONS = ("unknown-credential", "bad-signature", "bad-challenge", "wrong-origin", "wrong-kind",
                   "no-user-verification", "unsupported-key", "counter", "window", "rate-limited", "store", "other",
                   "no-request", "not-granted", "wrong-code", "requests-full")

# 12 characters of 5 bits. No I, L, O or U, so a code survives being read aloud and retyped.
_CODE_CHARS = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_CODE_LEN = 12
_TAG_CHARS = _CODE_CHARS[2:]    # and no 0 or 1, because a tag is compared by eye
_TAG_LEN = 5

_MAX_FILE = 1 << 20
_TEMP = re.compile(r"\.(?:credentials|window|logout|requests)\.json\.[0-9a-f]{16}\.tmp")
_RP_ID = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")
_TIME = "%Y-%m-%dT%H:%M:%SZ"


class StoreError(Exception):
    """Any refusal by the store."""


class StoreUntrusted(StoreError):
    """A file or the folder exists but cannot be trusted. Do not start; never treat it as "no credentials"."""


class AuditFailed(StoreError):
    """The audit record could not be written. The message says whether a change had already been saved."""


class DuplicateCredential(StoreError):
    """This credential id is already enrolled."""


class CredentialGone(StoreError):
    """No such credential: never enrolled, or revoked meanwhile. Refuse the login."""


class CounterRefused(StoreError):
    """The counter did not rise, so a copy of the key may exist. Refuse the login; the key stays enrolled."""


class WindowRefused(StoreError):
    """The code was not accepted. `reason`: no-window, expired, wrong-code, wrong-kind-or-label."""

    def __init__(self, reason: str, attempts_left: int = 0):
        super().__init__(f"enrollment refused: {reason}")
        self.reason, self.attempts_left = reason, attempts_left


class RequestRefused(StoreError):
    """No access. `reason`: no-request, not-granted, wrong-code; or requests-full, rate-limited for a new one."""

    def __init__(self, reason: str):
        super().__init__(f"access request refused: {reason}")
        self.reason = reason


@dataclass(frozen=True)
class Credential:
    id: str                 # base64url without padding
    x: int
    y: int
    counter: int
    label: str
    kind: str               # "hardware" or "device"
    rp_id: str
    enrolled_at: str        # UTC, like 2027-01-01T12:00:00Z
    clone_warning_at: str | None = None     # the latest login whose counter did not rise
    role: str = "guest"     # what a login with it opens; "owner" only for the owner's own devices


@dataclass(frozen=True)
class Window:
    """The open window as the server and the CLI may see it: no code, no hash."""
    id: str
    kind: str
    label: str
    recover: bool           # the code alone is the authority: first key, or the only key is lost
    expires_at: float       # wall clock
    attempts_left: int
    role: str = "guest"     # the role the enrolled credential will have


@dataclass(frozen=True)
class OpenedWindow:
    code: str = field(repr=False)
    window: Window
    replaced: bool          # an earlier window was still on disk and is now void


@dataclass(frozen=True)
class AccessRequest:
    """One press of "Request access", as the server and the CLI may see it: no handle, no code, no hash.

    `address` and `browser` are what the proxy and the browser said. They are for a person to read.
    """
    id: str
    tag: str
    address: str | None
    browser: str
    asked_at: float         # wall clock, as `expires_at`
    expires_at: float
    grant_id: str | None = None     # the three are set once the host has granted it
    role: str | None = None
    label: str | None = None

    @property
    def credential_id(self) -> str:
        return GRANT_ID + self.tag


@dataclass(frozen=True)
class GrantedAccess:
    code: str = field(repr=False)
    request: AccessRequest
    replaced: bool          # the request had a code already, which is now void


class AuditLog(NamedTuple):
    records: list[dict[str, Any]]
    damaged: int            # lines skipped because they are not whole records


# ---------------------------------------------------------------- disk

def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def _flush(fd: int) -> None:
    """To the platter. macOS's fsync stops at the drive's cache; F_FULLFSYNC does not, where the volume has it."""
    full = getattr(fcntl, "F_FULLFSYNC", None)
    if full is not None:
        try:
            fcntl.fcntl(fd, full)
            return
        except OSError as e:
            # Only "not supported here" falls back: a real I/O error must not turn into a success.
            if e.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL, errno.ENOTTY):
                raise
    os.fsync(fd)


def _fsync_file(fd: int) -> None:
    _flush(fd)


def _fsync_folder(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        _flush(fd)
    finally:
        os.close(fd)


def _save_json(target: Path, obj: object) -> None:
    """Temp file, fsync, rename, folder fsync. After a crash `target` is the old file or the new one.

    Call with the store lock held. If only the folder fsync fails this raises although the new file is
    already in place: the caller may not promise that the change is durable.
    """
    temp = target.with_name(f".{target.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
            _write_all(fd, (json.dumps(obj, indent=1) + "\n").encode())
            _fsync_file(fd)
        finally:
            os.close(fd)
        os.replace(temp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise
    _fsync_folder(target.parent)


def _check_owner_and_mode(st: os.stat_result, name: Path) -> None:
    if st.st_uid != os.geteuid():
        raise StoreUntrusted(f"{name} belongs to another user")
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise StoreUntrusted(f"{name} can be written by other users (mode {stat.S_IMODE(st.st_mode):04o})")


def _open_trusted(name: Path, flags: int) -> int:
    """Open one of our files, 0600, or refuse. FileNotFoundError passes through: absent is not damaged."""
    try:
        # O_NONBLOCK: a FIFO put in this place must not hang the start.
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except FileNotFoundError:
        raise
    except OSError as e:
        what = "is a symlink" if e.errno == errno.ELOOP else f"cannot be opened ({e.strerror})"
        raise StoreUntrusted(f"{name} {what}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StoreUntrusted(f"{name} is not a regular file")
        _check_owner_and_mode(st, name)
        if stat.S_IMODE(st.st_mode) != 0o600:
            os.fchmod(fd, 0o600)        # ours and only readable by others: tighten it
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_json(name: Path) -> Any:
    """The parsed file, or None when there is none."""
    try:
        fd = _open_trusted(name, os.O_RDONLY)
    except FileNotFoundError:
        return None
    with open(fd, "rb") as f:
        raw = f.read(_MAX_FILE + 1)
    if len(raw) > _MAX_FILE:
        raise StoreUntrusted(f"{name} is too large")
    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError):
        raise StoreUntrusted(f"{name} is not valid JSON") from None
    if obj is None:
        raise StoreUntrusted(f"{name} does not have the expected shape")
    return obj


# ---------------------------------------------------------------- values

def _iso(t: float) -> str:
    return time.strftime(_TIME, time.gmtime(t))


def _is_time(v: object) -> bool:
    try:
        time.strptime(v, _TIME)         # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return True


def _is_id(v: object) -> bool:
    """Canonical base64url, 1 to 1023 bytes: one credential has exactly one spelling."""
    try:
        b64u_dec(v, 1023)               # type: ignore[arg-type]
    except Bad:
        return False
    return True


def _is_label(v: object) -> bool:
    return isinstance(v, str) and 1 <= len(v) <= 64 and v.isprintable() and v == v.strip()


def _is_counter(v: object) -> bool:
    return type(v) is int and 0 <= v < 1 << 32


def _is_role(role: object, kind: object) -> bool:
    """A roaming key says nothing about the machine it is plugged into, so only a device can be an owner's."""
    return role == "guest" or (role == "owner" and kind == "device")


def _check_credential(c: Credential) -> None:
    """ValueError unless every field is what the docstring of the module promises."""
    bad = [name for name, ok in (
        ("id", _is_id(c.id)),
        ("x, y", type(c.x) is int and type(c.y) is int and on_curve(c.x, c.y)),
        ("counter", _is_counter(c.counter)),
        ("label", _is_label(c.label)),
        ("kind", c.kind in KINDS),
        ("rp_id", isinstance(c.rp_id, str) and _RP_ID.fullmatch(c.rp_id) is not None),
        ("enrolled_at", _is_time(c.enrolled_at)),
        ("clone_warning_at", c.clone_warning_at is None or _is_time(c.clone_warning_at)),
        ("role", _is_role(c.role, c.kind)),
    ) if not ok]
    if bad:
        raise ValueError("bad credential: " + ", ".join(bad))


def _address(v: str | None) -> str | None:
    """The forwarded address is a header somebody else wrote: log it only if it is an address."""
    if v is None:
        return None
    try:
        # An IPv6 zone ("%...") is free text.
        return str(ipaddress.ip_address(v.strip())) if "%" not in v else "not-an-address"
    except ValueError:
        return "not-an-address"


def address_group(address: str | None) -> str | None:
    """What the limits count by. One IPv6 customer has at least a /64."""
    if address is None or ":" not in address:
        return address
    return str(ipaddress.ip_network(f"{address}/64", strict=False))


def _new_code() -> str:
    plain = "".join(secrets.choice(_CODE_CHARS) for _ in range(_CODE_LEN))
    return "-".join(plain[i:i + 4] for i in range(0, _CODE_LEN, 4))


def _hash_handle(handle: str) -> str:
    """No salt: a handle is 32 random bytes, not something a person types."""
    return hashlib.sha256(handle.encode("utf-8", "replace")).hexdigest()


def _hash_code(code: str, salt: str) -> str:
    """Of the code as typed: case, spaces and hyphens do not matter, nor O for 0 and I or L for 1."""
    plain = re.sub(r"[\s-]", "", code[:200]).upper().translate(str.maketrans("OIL", "011"))
    return hashlib.sha256(f"{salt}:{plain}".encode("utf-8", "replace")).hexdigest()


def _is_request(row: object) -> bool:
    hexes = lambda n: lambda v: isinstance(v, str) and re.fullmatch(rf"[0-9a-f]{{{n}}}", v) is not None  # noqa: E731
    number = lambda v: type(v) in (int, float)      # noqa: E731
    grant: dict[str, Callable[[Any], bool]] = {
        "id": hexes(16), "role": lambda v: v in ROLES, "label": lambda v: v is None or _is_label(v),
        "salt": hexes(32), "code_sha256": hexes(64)}
    shape: dict[str, Callable[[Any], bool]] = {
        "id": hexes(16), "handle_sha256": hexes(64),
        "tag": lambda v: isinstance(v, str) and len(v) == _TAG_LEN and set(v) <= set(_TAG_CHARS),
        "address": lambda v: v is None or (isinstance(v, str) and _address(v) == v),
        "browser": lambda v: _is_label(v) and len(v) <= 40,
        "opened_at": number, "opened_mono": number, "expires_at": number, "expires_mono": number,
        "wrong_codes": lambda v: type(v) is int and 0 <= v < MAX_WRONG_CODES,
        "grant": lambda v: v is None or fits(v, grant)}

    def fits(v: object, shape: dict[str, Callable[[Any], bool]]) -> bool:
        return isinstance(v, dict) and set(v) == set(shape) and all(ok(v[k]) for k, ok in shape.items())

    return fits(row, shape)


def _public_request(row: dict[str, Any]) -> AccessRequest:
    grant = row["grant"] or {}
    return AccessRequest(row["id"], row["tag"], row["address"], row["browser"], row["opened_at"],
                         row["expires_at"], grant.get("id"), grant.get("role"), grant.get("label"))


class Store:
    """`folder` defaults to `<luxe home>/webui`. Instances hold no state: each call reads the disk."""

    def __init__(self, folder: Path | None = None, *, wall: Callable[[], float] = time.time,
                 mono: Callable[[], float] = time.monotonic):
        self.folder = folder if folder is not None else luxe_home() / "webui"
        self._wall, self._mono = wall, mono

    # ------------------------------------------------------------ folder and lock

    def _check_folder(self) -> bool:
        """False when there is no folder yet; StoreUntrusted when it is not safely ours."""
        try:
            st = os.lstat(self.folder)
        except FileNotFoundError:
            return False
        except OSError as e:
            raise StoreUntrusted(f"{self.folder} cannot be read ({e.strerror})") from None
        if not stat.S_ISDIR(st.st_mode):
            what = "a symlink" if stat.S_ISLNK(st.st_mode) else "not a folder"
            raise StoreUntrusted(f"{self.folder} is {what}")
        _check_owner_and_mode(st, self.folder)
        if stat.S_IMODE(st.st_mode) != 0o700:
            os.chmod(self.folder, 0o700)
        return True

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        """The exclusive lock. Not re-entrant: public methods take it, `_` methods expect it held."""
        if not self._check_folder():
            self.folder.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(FileExistsError):      # the other process was faster
                os.mkdir(self.folder, 0o700)
            self._check_folder()
            _fsync_folder(self.folder.parent)
        name = self.folder / LOCK
        while True:
            fd = _open_trusted(name, os.O_RDWR | os.O_CREAT)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                # If the folder was deleted and made again while we waited, this lock guards nothing.
                try:
                    current = os.lstat(name)
                except FileNotFoundError:
                    continue
                if not os.path.samestat(current, os.fstat(fd)):
                    continue
                self._sweep()
                yield
                return
            finally:
                os.close(fd)            # releases the flock

    def _sweep(self) -> None:
        """Temp files of killed runs. Writers hold the lock, and we hold it now, so none of them is in use."""
        for name in os.listdir(self.folder):
            if _TEMP.fullmatch(name):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(self.folder / name)

    # ------------------------------------------------------------ credentials

    def load(self) -> dict[str, Credential]:
        """Every credential by id, in the order of enrollment. Empty only when there is no file.

        No lock: the file is replaced in one step, so a reader sees the old or the new one.

        An entry written before roles existed has no `role` and is read as a guest. The file says "v": 1 as
        before; the field gets into it with the next save. Any other missing, extra or bad field refuses.
        """
        if not self._check_folder():
            return {}
        name = self.folder / CREDENTIALS
        obj = _read_json(name)
        if obj is None:
            return {}
        out: dict[str, Credential] = {}
        try:
            if set(obj) != {"v", "credentials"} or type(obj["v"]) is not int or obj["v"] != 1 \
                    or not isinstance(obj["credentials"], list):
                raise ValueError("unknown layout")
            for entry in obj["credentials"]:
                entry = {"role": "guest", **entry}
                if set(entry) != {f.name for f in fields(Credential)}:
                    raise ValueError("unknown fields")
                x, y = entry["x"], entry["y"]
                if not all(isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v) for v in (x, y)):
                    raise ValueError("bad coordinates")
                c = Credential(**{**entry, "x": int(x, 16), "y": int(y, 16)})
                _check_credential(c)
                if c.id in out:
                    raise ValueError("a credential is there twice")
                out[c.id] = c
        except (ValueError, TypeError, KeyError) as e:
            raise StoreUntrusted(f"{name} does not have the expected shape: {e}") from None
        return out

    def _save(self, creds: dict[str, Credential]) -> None:
        rows = [{**asdict(c), "x": f"{c.x:064x}", "y": f"{c.y:064x}"} for c in creds.values()]
        _save_json(self.folder / CREDENTIALS, {"v": 1, "credentials": rows})

    def add(self, *, credential_id: str, x: int, y: int, counter: int, label: str, kind: str, rp_id: str,
            role: str = "guest", recovered: bool = False, forwarded_for: str | None = None) -> Credential:
        """Enroll a key. ValueError for a bad field, DuplicateCredential for an id that is already there.

        `recovered` marks the audit record of a key that got in through a recovery window.
        """
        cred = Credential(credential_id, x, y, counter, label, kind, rp_id, _iso(self._wall()), role=role)
        _check_credential(cred)
        with self._locked():
            creds = self.load()
            if cred.id in creds:
                raise DuplicateCredential("this key is already enrolled")
            self._save({**creds, cred.id: cred})
            self._append("enrollment", cred=cred, forwarded_for=forwarded_for, saved="the key is enrolled",
                         reason="recover" if recovered else None)
        return cred

    def revoke(self, credential_id: str) -> Credential:
        """Remove a key and return what it was. CredentialGone when there is no such key."""
        with self._locked():
            creds = self.load()
            cred = creds.pop(credential_id, None)
            if cred is None:
                raise CredentialGone("no such credential")
            self._save(creds)
            self._append("revocation", cred=cred, saved="the key is revoked")
        return cred

    def bump_counter(self, credential_id: str, new_counter: int, *,
                     forwarded_for: str | None = None) -> Credential:
        """Record the counter of a verified login. Returning means it is on disk: only then issue a session.

        0 after 0 is accepted: many passkeys never count, and for those there is no clone detection.
        CredentialGone when the key was revoked meanwhile. CounterRefused when the counter did not rise:
        that is marked and logged, but the key stays, or a holder of a copy could lock the owner out.
        """
        if not _is_counter(new_counter):
            raise ValueError("bad counter")
        with self._locked():
            creds = self.load()
            cred = creds.get(credential_id)
            if cred is None:
                raise CredentialGone("no such credential")
            if cred.counter == new_counter == 0:
                return cred
            if new_counter > cred.counter:
                cred = replace(cred, counter=new_counter)
                self._save({**creds, cred.id: cred})
                return cred
            cred = replace(cred, clone_warning_at=_iso(self._wall()))
            self._save({**creds, cred.id: cred})
            refused = CounterRefused("the key's counter did not rise; a copy of it may exist")
            try:
                self._append("counter_warning", cred=cred, forwarded_for=forwarded_for)
            except AuditFailed as e:
                raise refused from e
            raise refused

    # ------------------------------------------------------------ the enrollment window

    def open_window(self, kind: str, label: str, ttl_s: float = WINDOW_TTL_S, *,
                    recover: bool = False, role: str = "guest") -> OpenedWindow:
        """Let one key be enrolled within `ttl_s`. Any earlier window is void. Only the caller sees the code.

        `recover` marks a window whose code alone is enough, without the touch of an enrolled key. It is for
        hardware keys only, because a device passkey can never authorize the next enrollment. `role` is what
        the new credential gets: "owner" is for device passkeys only.
        """
        if kind not in KINDS or not _is_label(label):
            raise ValueError("bad kind or label")
        if not 0 < ttl_s <= MAX_TTL_S:
            raise ValueError("bad time limit")
        if recover and kind != "hardware":
            raise ValueError("a recovery window enrolls a hardware key")
        if not _is_role(role, kind):
            raise ValueError("only a device passkey can have the owner role")
        code, salt = _new_code(), secrets.token_hex(16)
        with self._locked():
            try:
                old = self._read_window()
                replaced = old is not None
            except StoreUntrusted:
                old, replaced = None, True      # whatever it was, the rename below puts ours in its place
            wall, mono = self._wall(), self._mono()
            row = {"v": 1, "id": secrets.token_hex(8), "kind": kind, "label": label, "recover": recover, "role": role,
                   "salt": salt, "code_sha256": _hash_code(code, salt), "wrong_codes": 0,
                   "opened_mono": mono, "expires_mono": mono + ttl_s, "expires_at": wall + ttl_s}
            _save_json(self.folder / WINDOW, row)
            try:
                if old is not None:
                    self._append("window_closed", window=old, reason="replaced")
                self._append("window_opened", window=row, reason="recover" if recover else None)
            except AuditFailed:
                self._remove_window()           # nobody will learn this code
                raise
        return OpenedWindow(code, self._public(row), replaced)

    def peek_window(self) -> Window | None:
        """The open window, without trying a code: what the page shows and what the waiting CLI polls."""
        if not self._check_folder() or not os.path.lexists(self.folder / WINDOW):
            return None
        with self._locked():
            row = self._live_window()
        return None if row is None else self._public(row)

    def consume_window(self, code: str, kind: str, label: str, *, forwarded_for: str | None = None) -> Window:
        """Spend the window. Succeeds once, for the right code, kind and label, in time; else WindowRefused.

        The window is gone from the disk before this returns, and a wrong try is counted on disk before it
        is answered, so neither parallel guesses nor a restart give extra tries. A right code for another
        kind or label counts as a wrong try too.
        """
        with self._locked():
            row = self._live_window(expired_raises=True)
            if row is None:
                raise WindowRefused("no-window")
            right = hmac.compare_digest(_hash_code(code, row["salt"]), row["code_sha256"])
            if right and (kind, label) == (row["kind"], row["label"]):
                self._remove_window()
                self._append("window_closed", window=row, reason="used", forwarded_for=forwarded_for)
                return self._public(row)
            reason = "wrong-kind-or-label" if right else "wrong-code"
            row["wrong_codes"] += 1
            left = MAX_WRONG_CODES - row["wrong_codes"]
            if left > 0:
                _save_json(self.folder / WINDOW, row)
            else:
                self._remove_window()
            self._append("window_failed", window=row, reason=reason, forwarded_for=forwarded_for)
            if left <= 0:
                self._append("window_closed", window=row, reason="too-many-wrong-codes",
                             forwarded_for=forwarded_for)
            raise WindowRefused(reason, left)

    def close_window(self, window_id: str | None = None) -> bool:
        """Close it without enrolling (Ctrl-C). False when there was nothing to close.

        With `window_id`, only that window: a CLI that was replaced must not close its successor's.
        """
        if not self._check_folder() or not os.path.lexists(self.folder / WINDOW):
            return False
        with self._locked():
            try:
                row = self._read_window()
            except StoreUntrusted:
                if window_id is not None:
                    raise
                self._remove_window()
                self._append("window_closed", reason="cancelled")
                return True
            if row is None or window_id not in (None, row["id"]):
                return False
            self._remove_window()
            self._append("window_closed", window=row, reason="cancelled")
            return True

    def why_closed(self, label: str) -> str | None:
        """The reason in the last `window_closed` record for this label.

        Under the lock: a window leaves the disk just before its record is written, and `peek_window` can
        look between the two.
        """
        with self._locked():
            records = self.read_audit().records
        return next((r.get("reason") for r in reversed(records)
                     if r.get("event") == "window_closed" and r.get("label") == label), None)

    def _read_window(self) -> dict[str, Any] | None:
        name = self.folder / WINDOW
        row = _read_json(name)
        if row is None:
            return None
        if isinstance(row, dict):
            row = {"role": "guest", **row}              # as in `load`
        number = lambda v: type(v) in (int, float)      # noqa: E731
        shape: dict[str, Callable[[Any], bool]] = {
            "v": lambda v: type(v) is int and v == 1,
            "id": lambda v: isinstance(v, str) and re.fullmatch(r"[0-9a-f]{16}", v) is not None,
            "kind": lambda v: v in KINDS,
            "label": _is_label,
            "recover": lambda v: type(v) is bool,
            "role": lambda v: v in ROLES,
            "salt": lambda v: isinstance(v, str) and re.fullmatch(r"[0-9a-f]{32}", v) is not None,
            "code_sha256": lambda v: isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v) is not None,
            "wrong_codes": lambda v: type(v) is int and 0 <= v < MAX_WRONG_CODES,
            "opened_mono": number, "expires_mono": number, "expires_at": number,
        }
        if not isinstance(row, dict) or set(row) != set(shape) \
                or not all(ok(row[k]) for k, ok in shape.items()) or not _is_role(row["role"], row["kind"]):
            raise StoreUntrusted(f"{name} does not have the expected shape")
        return row

    def _live_window(self, expired_raises: bool = False) -> dict[str, Any] | None:
        """The window if it can still be used. An expired one is removed on sight.

        Both clocks, whichever ends first: the monotonic one can stop while a Mac sleeps, the wall clock can
        be set back. It is system-wide, so the CLI's reading means something to the server; a reading below
        the opening one means the host restarted.
        """
        row = self._read_window()
        if row is None:
            return None
        if self._in_time(row):
            return row
        self._remove_window()
        self._append("window_closed", window=row, reason="expired")
        if expired_raises:
            raise WindowRefused("expired")
        return None

    def _in_time(self, row: dict[str, Any]) -> bool:
        # Written as "still inside", so that a NaN in the file counts as expired.
        return self._wall() < row["expires_at"] and row["opened_mono"] <= self._mono() < row["expires_mono"]

    def _remove_window(self) -> None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.folder / WINDOW)
        _fsync_folder(self.folder)

    @staticmethod
    def _public(row: dict[str, Any]) -> Window:
        return Window(row["id"], row["kind"], row["label"], row["recover"], row["expires_at"],
                      MAX_WRONG_CODES - row["wrong_codes"], row["role"])

    # ------------------------------------------------------------ access requests

    def add_request(self, *, address: str | None, browser: str) -> tuple[str, AccessRequest]:
        """A browser asks for access. Returns the handle, which only that page may learn, and the request.

        RequestRefused when the table is full. Nobody's request is dropped for another's: a flood stops new
        ones for some minutes, but never the one the owner is about to grant.
        """
        handle, address = secrets.token_urlsafe(32), _address(address)
        with self._locked():
            rows = self._live_requests()
            group = address_group(address)
            if group is not None and sum(address_group(r["address"]) == group for r in rows) \
                    >= MAX_REQUESTS_PER_ADDRESS:
                raise RequestRefused("rate-limited")
            if len(rows) >= MAX_REQUESTS:
                raise RequestRefused("requests-full")
            tag = None
            while tag is None or any(r["tag"] == tag for r in rows):
                tag = "".join(secrets.choice(_TAG_CHARS) for _ in range(_TAG_LEN))
            wall, mono = self._wall(), self._mono()
            row = {"id": secrets.token_hex(8), "handle_sha256": _hash_handle(handle), "tag": tag,
                   "address": address, "browser": browser, "opened_at": wall, "opened_mono": mono,
                   "expires_at": wall + REQUEST_TTL_S, "expires_mono": mono + REQUEST_TTL_S,
                   "wrong_codes": 0, "grant": None}
            if not _is_request(row):
                raise ValueError("bad browser name")
            self._save_requests([*rows, row])
            try:
                self._append("access_request", request=row, forwarded_for=address, browser=browser)
            except AuditFailed:
                self._save_requests(rows)       # nobody will learn this handle
                raise
        return handle, _public_request(row)

    def requests(self) -> list[AccessRequest]:
        """Those that can still be used, oldest first. Changes nothing. No lock, as for `load`."""
        return [_public_request(r) for r in self._read_requests() if self._in_time(r)]

    def request_state(self, handle: str) -> str:
        """For the page that holds the handle: "pending", "granted" or "gone"."""
        row = self._find(self._read_requests(), handle)
        if row is None or not self._in_time(row):
            return "gone"
        return "granted" if row["grant"] else "pending"

    def grant_request(self, request_id: str, *, role: str = "guest", label: str | None = None) -> GrantedAccess:
        """Make the one-time code for a request that is there; RequestRefused("no-request") when it is not.

        For the command line on the host alone: role and label come from here and from nowhere else. The code
        lives as long as the request. An earlier code for it is void, but its wrong tries still count.
        """
        if role not in ROLES or not (label is None or _is_label(label)):
            raise ValueError("bad role or label")
        code, salt = _new_code(), secrets.token_hex(16)
        with self._locked():
            rows = self._live_requests()
            row = next((r for r in rows if r["id"] == request_id), None)
            if row is None:
                raise RequestRefused("no-request")
            replaced = row["grant"] is not None
            row["grant"] = {"id": secrets.token_hex(8), "role": role, "label": label, "salt": salt,
                            "code_sha256": _hash_code(code, salt)}
            self._save_requests(rows)
            try:
                self._append("access_granted", request=row)
            except AuditFailed:
                row["grant"] = None             # nobody will learn this code
                self._save_requests(rows)
                raise
        return GrantedAccess(code, _public_request(row), replaced)

    def withdraw_grant(self, grant_id: str) -> bool:
        """Void one code (Ctrl-C). The request stays and can be granted again. False when it was over already."""
        with self._locked():
            rows = self._live_requests()
            row = next((r for r in rows if r["grant"] and r["grant"]["id"] == grant_id), None)
            if row is None:
                return False
            self._save_requests([{**r, "grant": None} if r is row else r for r in rows])
            self._append("access_withdrawn", request=row)
            return True

    def deny_request(self, request_id: str) -> bool:
        """Remove a request, and its code if it has one. False when it is not there any more."""
        with self._locked():
            rows = self._live_requests()
            row = next((r for r in rows if r["id"] == request_id), None)
            if row is None:
                return False
            self._close_request(rows, row, "denied")
            return True

    def use_code(self, handle: str, code: str, *, forwarded_for: str | None = None) -> AccessRequest:
        """Spend a request with the code the host made FOR IT. Succeeds once; else RequestRefused.

        The code is compared with that of the request the handle names and no other, so the code of another
        request is a wrong try here. As in `consume_window`, all of it is on disk before it is answered.
        """
        with self._locked():
            rows = self._live_requests()
            row = self._find(rows, handle)
            if row is None:
                raise RequestRefused("no-request")
            grant = row["grant"]
            if grant is None:
                raise RequestRefused("not-granted")     # nothing to guess at yet, so not a try
            if hmac.compare_digest(_hash_code(code, grant["salt"]), grant["code_sha256"]):
                self._close_request(rows, row, "used", forwarded_for)
                return _public_request(row)
            row["wrong_codes"] += 1
            if row["wrong_codes"] < MAX_WRONG_CODES:
                self._save_requests(rows)
                self._append("access_failed", request=row, reason="wrong-code", forwarded_for=forwarded_for)
            else:
                self._close_request(rows, row, "too-many-wrong-codes", forwarded_for)
            raise RequestRefused("wrong-code")

    def request_outcome(self, tag: str) -> str | None:
        """What became of a request that is gone: "login", or the reason it was closed for.

        Under the lock, like `why_closed`, and after the expired ones got their records.
        """
        with self._locked():
            self._live_requests()
            records = self.read_audit().records
        last = next((r for r in reversed(records) if r.get("credential_id") == GRANT_ID + tag
                     and r.get("event") in ("login", "access_closed")), {})
        return "login" if last.get("event") == "login" else last.get("reason")

    @staticmethod
    def _find(rows: list[dict[str, Any]], handle: str) -> dict[str, Any] | None:
        digest = _hash_handle(handle)
        return next((r for r in rows if hmac.compare_digest(r["handle_sha256"], digest)), None)

    def _read_requests(self) -> list[dict[str, Any]]:
        if not self._check_folder():
            return []
        name = self.folder / REQUESTS
        obj = _read_json(name)
        if obj is None:
            return []
        if not isinstance(obj, dict) or set(obj) != {"v", "requests"} or type(obj["v"]) is not int \
                or obj["v"] != 1 or not isinstance(obj["requests"], list) or not all(map(_is_request, obj["requests"])):
            raise StoreUntrusted(f"{name} does not have the expected shape")
        return obj["requests"]

    def _save_requests(self, rows: list[dict[str, Any]]) -> None:
        _save_json(self.folder / REQUESTS, {"v": 1, "requests": rows})

    def _live_requests(self) -> list[dict[str, Any]]:
        """Those in time. Call with the lock held: expired ones are removed on sight."""
        rows = self._read_requests()
        live = [r for r in rows if self._in_time(r)]
        if len(live) < len(rows):
            self._save_requests(live)
            for row in rows:
                if row not in live:
                    self._append("access_closed", request=row, reason="expired")
        return live

    def _close_request(self, rows: list[dict[str, Any]], row: dict[str, Any], reason: str,
                       forwarded_for: str | None = None) -> None:
        self._save_requests([r for r in rows if r is not row])
        self._append("access_closed", request=row, reason=reason, forwarded_for=forwarded_for)

    # ------------------------------------------------------------ logout-all

    def end_all_sessions(self) -> None:
        """Ask a running server to end every session. It compares `logout_mark` with the last one it saw.

        The mark is random and nothing is read first, so this also works over a damaged file.
        """
        with self._locked():
            _save_json(self.folder / LOGOUT, {"v": 1, "mark": secrets.token_hex(8)})
            self._append("logout_all", saved="the sessions will end")

    def logout_mark(self) -> str | None:
        """Changes each time `end_all_sessions` runs. None when it never has. No lock, as for `load`."""
        if not self._check_folder():
            return None
        name = self.folder / LOGOUT
        obj = _read_json(name)
        if obj is None:
            return None
        if not isinstance(obj, dict) or set(obj) != {"v", "mark"} or obj["v"] != 1 \
                or not isinstance(obj["mark"], str) or not re.fullmatch(r"[0-9a-f]{16}", obj["mark"]):
            raise StoreUntrusted(f"{name} does not have the expected shape")
        return obj["mark"]

    # ------------------------------------------------------------ audit

    def audit(self, event: str, *, credential_id: str | None = None, reason: str | None = None,
              forwarded_for: str | None = None, access: AccessRequest | None = None) -> None:
        """Record a login or a refusal; the store records everything else itself.

        There is no free-text field. The label comes from the credential file, an id that is not enrolled is
        left out (a stranger chose it), and a forwarded address that is not an address is not repeated.
        `access` is the granted request behind a login without a key.
        Nothing here limits the rate: a flood of refusals is the caller's to thin out.
        """
        if event not in CALLER_EVENTS:
            raise ValueError("bad event")
        if (reason is not None) != (event == "refusal") or reason not in (None, *REFUSAL_REASONS):
            raise ValueError("a refusal, and only a refusal, has a reason from REFUSAL_REASONS")
        with self._locked():
            cred = None
            if credential_id is not None:
                with contextlib.suppress(StoreUntrusted):   # "the store is damaged" must still be loggable
                    cred = self.load().get(credential_id)
            self._append(event, cred=cred, reason=reason, forwarded_for=forwarded_for,
                         request=access and {"tag": access.tag, "grant": {"label": access.label, "role": access.role}})

    def _append(self, event: str, *, cred: Credential | None = None, window: dict[str, Any] | None = None,
                request: dict[str, Any] | None = None, reason: str | None = None, forwarded_for: str | None = None,
                browser: str | None = None, saved: str | None = None) -> None:
        """One line, then fsync. After a torn line (a crash in the middle) start on a fresh one."""
        about = (cred.label, cred.kind, cred.role) if cred else \
            (window["label"], window["kind"], window["role"]) if window else (None, None, None)
        name_of = cred.id if cred else None
        if request:
            grant = request["grant"] or {}
            name_of, about = GRANT_ID + request["tag"], (grant.get("label"), GRANT_KIND, grant.get("role"))
        values = (_iso(self._wall()), event, name_of, *about, _address(forwarded_for), browser, reason)
        record = {k: v for k, v in zip(AUDIT_KEYS, values, strict=True) if v is not None}
        data = (json.dumps(record) + "\n").encode()
        name = self.folder / AUDIT
        try:
            new = not os.path.lexists(name)
            fd = _open_trusted(name, os.O_RDWR | os.O_APPEND | os.O_CREAT)
            try:
                size = os.fstat(fd).st_size
                if size and os.pread(fd, 1, size - 1) != b"\n":
                    data = b"\n" + data
                _write_all(fd, data)
                _fsync_file(fd)
            finally:
                os.close(fd)
            if new:
                _fsync_folder(self.folder)
        except (OSError, StoreUntrusted) as e:
            done = f"{saved}, but " if saved else ""
            raise AuditFailed(f"{done}the audit record could not be written: {e}") from e

    def read_audit(self) -> AuditLog:
        """Every whole record, oldest first. A line cut off by a crash is counted, not fatal."""
        if not self._check_folder():
            return AuditLog([], 0)
        try:
            fd = _open_trusted(self.folder / AUDIT, os.O_RDONLY)
        except FileNotFoundError:
            return AuditLog([], 0)
        records, damaged = [], 0
        with open(fd, "rb") as f:
            for line in f:
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError):
                    record = None
                if isinstance(record, dict):
                    records.append(record)
                elif line.strip():
                    damaged += 1
        return AuditLog(records, damaged)
