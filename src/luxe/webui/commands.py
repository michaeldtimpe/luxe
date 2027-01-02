"""`luxe webui grant`, `requests`, `keys ...`, `logout-all` and `check`.

`luxe webui` is a plain command whose trailing arguments go to the chat, so these are not subcommands that click
finds: `luxe.cli.webui` hands over here when the first word is one of them. They talk to a running server only
through the store's folder, and work whether one runs or not.
"""

from __future__ import annotations

import json
import ssl
import sys
import time
import urllib.error
import urllib.request
from typing import NoReturn

import click

from luxe.webui.store import (
    WINDOW_TTL_S,
    AccessRequest,
    Credential,
    RequestRefused,
    Store,
    StoreError,
    Window,
)

POLL_SECONDS = 1.0
# After the code: the two minutes the server gives the ceremony (`auth.GRANT_SECONDS`), and a little.
CEREMONY_SECONDS = 130.0
LOGIN_SECONDS = 10.0    # between a code that was right and the record of its login
CHECK_TIMEOUT_S = 10.0
SHORT = 12

_sleep = time.sleep


class _Group(click.Group):
    def invoke(self, ctx: click.Context):
        try:
            return super().invoke(ctx)
        except StoreError as e:
            click.echo(f"refused: {e}", err=True)
            sys.exit(1)


@click.group(cls=_Group, name="webui")
def admin() -> None:
    """Access, keys and sessions of the gated port."""


# ---------------------------------------------------------------- requests, grant

def _table(rows: list[tuple[str, ...]]) -> None:
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    for row in rows:
        click.echo("  ".join(cell.ljust(w) for cell, w in zip(row, widths, strict=True)).rstrip())


def _show_requests(waiting: list[AccessRequest]) -> None:
    rows = [("TAG", "AGE", "ADDRESS", "BROWSER", "")]
    for r in waiting:
        age = max(0, int(time.time() - r.asked_at))
        rows.append((r.tag, f"{age // 60}m{age % 60:02d}s", r.address or "unknown", r.browser,
                     f"has a code ({r.role})" if r.grant_id else ""))
    _table(rows)


@admin.command(name="requests")
def requests() -> None:
    """Who is waiting for access. Changes nothing."""
    waiting = Store().requests()
    if not waiting:
        click.echo(NOBODY)
        return
    _show_requests(waiting)
    click.echo("The address and the browser are what the request claims. Let one in with: luxe webui grant TAG")


NOBODY = "No request is waiting. Open <public URL>/login in the browser and press \"Request access\"."


@admin.command(name="grant")
@click.argument("tag", required=False)
@click.option("--owner", is_flag=True, help="Open an owner session, not a guest's. Only for your own browser.")
@click.option("--label", default=None, help="A name for this login in the audit log.")
@click.option("--deny", is_flag=True, help="Remove the request TAG instead.")
def grant(tag: str | None, owner: bool, label: str | None, deny: bool) -> None:
    """Let in the browser that shows TAG: print a one-time code for it, and wait until it is used."""
    if deny and (tag is None or owner or label is not None):
        raise click.UsageError("--deny takes a TAG and nothing else")
    store = Store()
    waiting = store.requests()
    if tag is not None:
        chosen = next((r for r in waiting if r.tag == tag.strip().upper()), None)
        if chosen is None:
            _refuse(f"no request with the tag {tag.strip().upper()!r} is waiting. See: luxe webui requests")
    elif not waiting:
        _refuse(NOBODY)
    elif len(waiting) > 1:
        _show_requests(waiting)
        raise click.UsageError("several requests are waiting: say which TAG")
    else:
        chosen = waiting[0]
    if deny:
        if not store.deny_request(chosen.id):
            _refuse("that request is already over")
        click.echo(f"Removed: {chosen.tag}")
        return
    _show_requests([chosen])
    try:
        granted = store.grant_request(chosen.id, role="owner" if owner else "guest", label=label)
    except ValueError:
        raise click.UsageError("--label: 1 to 64 printable characters, no space at the ends") from None
    except RequestRefused:
        _refuse("that request is already over")
    if granted.replaced:
        click.echo("This request had a code already. That one no longer works.")
    click.echo(f"One-time code: {granted.code}")
    click.echo("Grant only a request whose tag you see in your own browser.")
    left = max(1, round((granted.request.expires_at - time.time()) / 60))
    click.echo(f"Type the code there within {left} min. It opens " + (
        "an OWNER session." if owner else "a guest session.") + " Ctrl-C here cancels.")
    try:
        _wait_for_use(store, granted.request)
    except KeyboardInterrupt:
        if store.withdraw_grant(granted.request.grant_id):
            click.echo("\nCancelled: the code no longer works.")
        else:
            click.echo("\nThe code was already over: used, replaced, denied or expired. If it was used and "
                       "should not have been: luxe webui logout-all")
        sys.exit(130)
    click.echo(f"Logged in: {chosen.tag} as {'owner' if owner else 'guest'}, for 12 hours at most.")


def _wait_for_use(store: Store, granted: AccessRequest) -> None:
    """Until the code has logged somebody in. `SystemExit(1)` once that can no longer happen."""
    give_up = None
    while True:
        now = next((r for r in store.requests() if r.id == granted.id), None)
        if now is not None and now.grant_id != granted.grant_id:
            _refuse("another `luxe webui grant` has taken over this request, so this code no longer works")
        if now is None:
            outcome = store.request_outcome(granted.tag)
            if outcome == "login":
                return
            if outcome != "used":
                _refuse({"expired": "the request has expired", "denied": "the request was denied",
                         "too-many-wrong-codes": "five wrong codes were typed, so the request is over",
                         }.get(outcome or "", "the request is gone"))
            give_up = give_up or time.monotonic() + LOGIN_SECONDS
            if time.monotonic() >= give_up:
                _refuse("the code was used, but the login failed; the server's terminal and the page say why")
        _sleep(POLL_SECONDS)


def _refuse(why: str) -> NoReturn:
    click.echo(f"Not granted: {why}", err=True)
    sys.exit(1)


@admin.group(name="keys")
def keys() -> None:
    """The keys that can log in: add, list, revoke."""
    click.echo("Note: login with a key is off unless the server was started with --login key or --login both.", err=True)


# ---------------------------------------------------------------- keys add

@keys.command(name="add")
@click.option("--label", required=True, help="Its name in `keys list` and the audit log.")
@click.option("--device", is_flag=True, help="The passkey of a phone or computer instead of a security key.")
@click.option("--owner", is_flag=True,
              help="With --device: a login from it opens an owner session. Only for your own devices.")
@click.option("--recover", is_flag=True,
              help="The only security key is lost: the code alone enrolls a new one.")
def add(label: str, device: bool, owner: bool, recover: bool) -> None:
    """Let one key be enrolled in the browser, and wait for it."""
    if owner and not device:
        raise click.UsageError("--owner needs --device: a security key can be plugged into any machine, so a "
                               "login with it is always a guest")
    if recover and device:
        raise click.UsageError("--recover enrolls a security key, not a device")
    store = Store()
    before = store.load()
    if device and not any(c.kind == "hardware" for c in before.values()):
        raise click.UsageError("a device needs the touch of an enrolled security key: enroll one first, "
                               "without --device")
    kind = "device" if device else "hardware"
    try:
        opened = store.open_window(kind, label, recover=recover, role="owner" if owner else "guest")
    except ValueError:
        raise click.UsageError("--label: 1 to 64 printable characters, no space at the ends") from None
    window = opened.window
    if opened.replaced:
        click.echo("An earlier enrollment window was still open. Its code no longer works.")
    if recover:
        click.echo("RECOVERY: this code alone enrolls a security key, without the touch of an enrolled one. "
                   "Give it to nobody.")
    click.echo(f"One-time code: {opened.code}")
    click.echo(f"It enrolls one {_noun(kind)}, {label!r}, within {WINDOW_TTL_S // 60} minutes"
               + (", with the OWNER role." if owner else "."))
    click.echo("In the browser that will use the key, open the login page (<public URL>/login), type the code "
               "and follow the steps. Ctrl-C here cancels.")
    try:
        cred = _wait(store, window, set(before))
    except KeyboardInterrupt:
        if store.close_window(window.id):
            click.echo("\nCancelled: the code no longer works.")
        else:
            click.echo("\nThe code was already used or expired. An enrollment that has begun can still finish "
                       "within two minutes: look at `luxe webui keys list`.")
        sys.exit(130)
    click.echo(f"Enrolled: {_short(cred.id)}  {cred.label}  ({cred.kind}, {cred.role})")
    if recover:
        click.echo("Now revoke the lost key: luxe webui keys list, luxe webui keys revoke <id>")


def _wait(store: Store, window: Window, before: set[str]) -> Credential:
    """Until the key is in the store. `SystemExit(1)` once that can no longer happen."""
    give_up = None
    while True:
        # The window first: a key that is enrolled between the two reads is then still found.
        now = store.peek_window()
        for cred in store.load().values():
            if cred.id not in before and (cred.kind, cred.label) == (window.kind, window.label):
                return cred
        if now is not None and now.id != window.id:
            _fail("another `keys add` has opened a window, so this code no longer works")
        if now is None and give_up is None:
            why = store.why_closed(window.label)
            if why != "used":
                _fail({"expired": "the code has expired",
                       "too-many-wrong-codes": "five wrong codes were typed, so the code no longer works",
                       }.get(why, "the window was closed"))
            click.echo("The code was accepted. Waiting for the key.")
            give_up = time.monotonic() + CEREMONY_SECONDS
        if give_up is not None and time.monotonic() >= give_up:
            _fail("the enrollment was not finished in the browser; run this again for a new code")
        _sleep(POLL_SECONDS)


def _fail(why: str) -> None:
    click.echo(f"Not enrolled: {why}.", err=True)
    sys.exit(1)


# ---------------------------------------------------------------- keys list, keys revoke

def _noun(kind: str) -> str:
    return "security key" if kind == "hardware" else "device passkey"


def _short(credential_id: str) -> str:
    return credential_id[:SHORT] + ("..." if len(credential_id) > SHORT else "")


@keys.command(name="list")
def list_keys() -> None:
    """Every enrolled key."""
    creds = list(Store().load().values())
    if not creds:
        click.echo("No key is enrolled. Add one with: luxe webui keys add --label NAME")
        return
    rows = [("ID", "LABEL", "KIND", "ROLE", "SITE", "ENROLLED", "")]
    rows += [(_short(c.id), c.label, c.kind, c.role, c.rp_id, c.enrolled_at,
              f"WARNING: its counter did not rise at {c.clone_warning_at}; a copy may exist"
              if c.clone_warning_at else "") for c in creds]
    _table(rows)


# An id can begin with "-", so what looks like an unknown option here is an id.
@keys.command(name="revoke", context_settings={"ignore_unknown_options": True})
@click.argument("key_id", metavar="ID", type=click.UNPROCESSED)
def revoke(key_id: str) -> None:
    """Remove a key, by its id or the unique start of it. Its sessions end within seconds."""
    store = Store()
    prefix = key_id.removesuffix("...")
    creds = store.load()
    found = [creds[prefix]] if prefix in creds else [c for i, c in creds.items() if prefix and i.startswith(prefix)]
    if len(found) != 1:
        raise click.UsageError(f"{len(found)} keys begin with that id: give more of it" if found else
                               "no key has that id; see `luxe webui keys list`")
    cred = store.revoke(found[0].id)
    click.echo(f"Revoked: {_short(cred.id)}  {cred.label}. A running server ends its sessions within seconds.")
    if cred.kind == "hardware" and not any(c.kind == "hardware" for c in store.load().values()):
        click.echo("No security key is left. The next one needs: luxe webui keys add --recover --label NAME")


# ---------------------------------------------------------------- logout-all, check

@admin.command(name="logout-all")
def logout_all() -> None:
    """End every browser's login on the gated port."""
    Store().end_all_sessions()
    click.echo("A running server ends every login within seconds. (One that is not running has none.)")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _health_url(public_url: str) -> str:
    from luxe.webui.gate import parse_public_url

    try:
        return parse_public_url(public_url).origin + "/healthz"
    except ValueError as e:
        raise click.BadParameter(str(e), param_hint="PUBLIC_URL") from None


def probe(url: str) -> str | None:
    """What is wrong with what answers at `url`, or None when it is the gated port."""
    # No proxy from the environment: this asks about the URL as a browser on the net sees it.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(url, timeout=CHECK_TIMEOUT_S) as answer:
            body = answer.read(4096)
    except urllib.error.HTTPError as e:
        with e:
            if b"local port of luxe webui" in e.read(4096):
                return _LOCAL
            return f"it answers with status {e.code}, which is not luxe's gated port"
    except urllib.error.URLError as e:
        if isinstance(e.reason, ssl.SSLCertVerificationError):
            return f"its certificate is not trusted here: {e.reason.verify_message}"
        return f"it is not reachable: {e.reason}"
    except (OSError, ValueError) as e:      # a timeout in the middle, an answer that is not HTTP
        return f"it is not reachable: {type(e).__name__}"
    try:
        listener = json.loads(body).get("listener")
    except (ValueError, AttributeError):
        listener = None
    if listener == "local":
        return _LOCAL
    return None if listener == "gated" else "something else than luxe webui answers there"


_LOCAL = ("THE PROXY FORWARDS TO THE LOCAL PORT, which has no login. Point it at the gated port "
          "(default 8767) now")


@admin.command(name="check")
@click.argument("public_url")
def check(public_url: str) -> None:
    """Ask PUBLIC_URL which port answers there. Exit 1 unless it is the gated one."""
    url = _health_url(public_url)
    if wrong := probe(url):
        click.echo(f"FAILED: {url}: {wrong}.", err=True)
        sys.exit(1)
    click.echo(f"ok: {url} reaches the gated port.")
