"""Who may talk to `luxe webui`: the request rules of its two listeners.

* The **local port** has no login. It answers only a browser on this host, so anything that looks
  proxied is refused (`local_refusal`).
* The **gated port** sits behind the owner's reverse proxy. `gated_middleware` refuses by default:
  without a session only the routes in `is_public` answer, and a route nobody thought about is a 401.

The decision is made on the route aiohttp matched, never on the text of the path, so the two cannot
disagree about what will run. Every rule here fails closed. Nothing here logs request contents.

Design: docs/plans/2027-01-01-webui-login-and-guest-posture.md, sections 2, 3 and 7.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from aiohttp import web

from luxe.webui.sessions import SessionRecord, Sessions

log = logging.getLogger("luxe.webui")

COOKIE = "__Host-luxe"
MAX_BODY = 16 * 1024
MAX_DEPTH = 8
BODY_SECONDS = 10.0

LOGIN_STATIC = "/login/static"  # the one static folder that answers without a session
# The page theme of both pages (serve.theme_routes): three fixed routes, no folder, also without a session.
THEME_CSS, THEME_JS, THEME_FONT = "/theme/theme.css", "/theme/theme.js", "/theme/font"
THEME_PATHS = (THEME_CSS, THEME_JS, THEME_FONT)

# What the gate hands to a handler: `request[TOKEN]`, `request[SESSION]` and, for a POST, `request[BODY]`.
TOKEN = web.RequestKey("luxe_token", str | None)
SESSION = web.RequestKey("luxe_session", SessionRecord | None)
BODY = web.RequestKey("luxe_body", dict)


class Refusal(NamedTuple):
    status: int
    reason: str


# --- the public URL ---


@dataclass(frozen=True)
class PublicSite:
    """What `--public-url` means. There is no separate option for any of these to disagree with."""

    origin: str   # what a browser puts in Origin: https://chat.example.com:8443
    host: str     # what it puts in Host: chat.example.com:8443
    rp_id: str    # the WebAuthn relying-party id: chat.example.com


_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
# Browsers read a name whose last label is a number (also 0x..) as an IPv4 address.
_NUMERIC = re.compile(r"[0-9]+|0x[0-9a-f]*")


def parse_public_url(url: str) -> PublicSite:
    """Raises ValueError with a message for the user. A single trailing `/` is accepted."""
    if not url.isascii() or re.search(r"[\s\x00-\x1f\x7f\\]", url):
        # urlsplit silently drops some of these.
        raise ValueError("no spaces, control characters or non-ASCII letters (write xn-- names out)")
    parts = urlsplit(url)
    port = parts.port  # raises ValueError when it is not a port number
    if parts.scheme != "https":
        raise ValueError("must start with https:// (WebAuthn and the login cookie need it)")
    if "@" in parts.netloc:
        raise ValueError("must not contain a user name or password")
    if "?" in url or "#" in url:
        raise ValueError("must not have a query or a fragment")
    if parts.path not in ("", "/"):
        raise ValueError("must not have a path: the page is served at the root of the host name")
    name = parts.hostname or ""
    labels = name.split(".")
    if (len(labels) < 2 or len(name) > 253 or not all(_LABEL.fullmatch(part) for part in labels)
            or _NUMERIC.fullmatch(labels[-1]) or labels[-1] == "localhost"):
        raise ValueError("needs a DNS name with a dot, like chat.example.com "
                         "(not an IP address, not localhost)")
    if port == 0:
        raise ValueError("port 0 is not a port")
    host = name if port in (None, 443) else f"{name}:{port}"
    return PublicSite(origin=f"https://{host}", host=host, rp_id=name)


# --- header rules ---


def _one(headers: Any, name: str) -> str | None:
    """The value of a header that is there exactly once."""
    values = headers.getall(name, [])
    return values[0] if len(values) == 1 else None


def _forwarding_header(headers: Mapping[str, str]) -> bool:
    for name in headers:
        low = name.lower()
        if (low in ("forwarded", "x-real-ip", "via")
                or low.startswith(("x-forwarded", "cf-", "tailscale-"))):
            return True
    return False


def local_refusal(headers: Any, port: int, gated_port: int | None = None) -> Refusal | None:
    """Why the local port does not answer this request, or None. `/ws` has an Origin rule on top."""
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    if port == 80:  # browsers leave the default port out
        hosts |= {"127.0.0.1", "localhost"}
    host = _one(headers, "Host")
    if host is not None and host.lower() in hosts and not _forwarding_header(headers):
        return None
    where = (f"port {gated_port}" if gated_port else
             "the gated port, which exists with --public-url (default 8767)")
    return Refusal(403, f"this is the local port of luxe webui: it answers only a browser on this "
                        f"host. A reverse proxy must forward to {where}.")


def gated_refusal(headers: Any, site: PublicSite) -> Refusal | None:
    """The gated port's rules for every request, before any session is looked at."""
    host = _one(headers, "Host")
    if host is None or host.lower() != site.host:
        return Refusal(421, "wrong host name for this server")
    if any(v.strip().lower() != "https" for v in headers.getall("X-Forwarded-Proto", [])):
        return Refusal(403, "https only")
    return None


def origin_refusal(headers: Any, site: PublicSite) -> Refusal | None:
    """The gated port's Origin rule. A missing Origin is refused too: a browser always sends one
    with a websocket or a POST."""
    return None if _one(headers, "Origin") == site.origin else Refusal(403, "origin not allowed")


def post_refusal(headers: Any, site: PublicSite) -> Refusal | None:
    """Header rules for anything that is not GET or HEAD. A page on another site cannot send the
    custom header or this content type without a preflight, which is never granted."""
    if refused := origin_refusal(headers, site):
        return refused
    if _one(headers, "X-Luxe-Webui") != "1":
        return Refusal(403, "missing X-Luxe-Webui header")
    if (_one(headers, "Content-Type") or "").split(";")[0].strip().lower() != "application/json":
        return Refusal(415, "application/json only")
    return None


def parse_body(raw: bytes) -> dict[str, Any] | Refusal:
    """A small, shallow JSON object. The depth is counted before the parser sees it."""
    if len(raw) > MAX_BODY:
        return Refusal(413, "request too large")
    depth, in_string, escaped = 0, False, False
    for byte in raw:
        if in_string:
            if escaped:
                escaped = False
            elif byte == 0x5C:
                escaped = True
            elif byte == 0x22:
                in_string = False
        elif byte == 0x22:
            in_string = True
        elif byte in b"[{":
            depth += 1
            if depth > MAX_DEPTH:
                return Refusal(400, "JSON nested too deeply")
        elif byte in b"]}":
            depth -= 1
    try:
        body = json.loads(raw.decode("utf-8"))
    except ValueError:  # also UnicodeDecodeError and JSONDecodeError
        return Refusal(400, "not valid JSON")
    return body if isinstance(body, dict) else Refusal(400, "expected a JSON object")


# --- the cookie ---


def set_session_cookie(response: web.StreamResponse, token: str) -> None:
    """No Max-Age: the browser forgets it when it closes, and the server has its own limits."""
    response.set_cookie(COOKIE, token, path="/", secure=True, httponly=True, samesite="Strict")


def clear_session_cookie(response: web.StreamResponse) -> None:
    # A browser ignores a __Host- cookie header without Secure and Path=/, also when deleting.
    response.del_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="Strict")


# --- response headers ---


def security_headers(site: PublicSite, *, inline_styles: bool) -> dict[str, str]:
    """`inline_styles` is for the terminal page only: xterm injects its styles."""
    style = "'self' 'unsafe-inline'" if inline_styles else "'self'"
    return {
        "Content-Security-Policy": (
            f"default-src 'none'; script-src 'self'; style-src {style}; font-src 'self'; "
            f"img-src 'self' data:; connect-src 'self' wss://{site.host}; base-uri 'none'; "
            "form-action 'none'; frame-ancestors 'none'"),
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "same-origin",
        "Cross-Origin-Opener-Policy": "same-origin",
        "Permissions-Policy": "publickey-credentials-get=(self), publickey-credentials-create=(self)",
    }


def _resource(request: web.Request) -> str | None:
    """The canonical path of the matched route, or None when nothing matched."""
    resource = request.match_info.route.resource
    return None if resource is None else resource.canonical


def header_hook(site: PublicSite) -> Callable[[web.Request, web.StreamResponse], Awaitable[None]]:
    """An `on_response_prepare` handler. Unlike a middleware it also sees aiohttp's own error pages
    and the 101 of a websocket."""

    async def add_headers(request: web.Request, response: web.StreamResponse) -> None:
        resource = _resource(request)
        response.headers.update(security_headers(site, inline_styles=resource == "/" and response.status == 200))
        is_file = isinstance(request.match_info.route.resource, web.StaticResource)
        # The theme's handlers answer like static files; the font one sets its own long Cache-Control.
        if not ((is_file or resource in THEME_PATHS) and response.status < 400):
            response.headers["Cache-Control"] = "no-store"

    return add_headers


# --- the middlewares ---


def refuse(request: web.Request, refusal: Refusal, listener: str) -> web.Response:
    # The route's pattern, not the path: a path is whatever the client typed.
    log.warning("%s port refused %s %s: %d %s", listener,
                request.method if request.method in ("GET", "HEAD", "POST") else "other",
                _resource(request) or "(no such route)", *refusal)
    return web.Response(status=refusal.status, text=refusal.reason + "\n")


def local_middleware(port: int, gated_port: int | None):
    @web.middleware
    async def gate(request: web.Request, handler):
        if refused := local_refusal(request.headers, port, gated_port):
            return refuse(request, refused, "local")
        return await handler(request)

    return gate


def is_public(request: web.Request) -> bool:
    """The whole list of what answers without a session. Everything else is refused."""
    resource = _resource(request)
    return resource is not None and (
        resource in ("/login", LOGIN_STATIC, "/healthz", *THEME_PATHS)
        or resource.startswith("/auth/"))


def gated_middleware(site: PublicSite, sessions: Sessions,
                     seen: Callable[[SessionRecord], None] = lambda record: None):
    """Default deny. `seen` is told about each live session that makes a request."""

    @web.middleware
    async def gate(request: web.Request, handler):
        def no(refusal: Refusal) -> web.Response:
            return refuse(request, refusal, "gated")

        if refused := gated_refusal(request.headers, site):
            return no(refused)
        token = request.cookies.get(COOKIE)
        record = sessions.lookup(token)
        if record is None and not is_public(request):
            if _resource(request) == "/":
                raise web.HTTPSeeOther("/login")
            return no(Refusal(401, "log in first"))
        if record is not None:
            seen(record)
        request[TOKEN], request[SESSION] = token, record
        if _resource(request) == "/ws" and (refused := origin_refusal(request.headers, site)):
            return no(refused)
        if request.method not in ("GET", "HEAD"):
            if refused := post_refusal(request.headers, site):
                return no(refused)
            try:
                async with asyncio.timeout(BODY_SECONDS):
                    raw = await request.read()  # the app's client_max_size bounds it
            except web.HTTPRequestEntityTooLarge:
                return no(Refusal(413, "request too large"))
            except TimeoutError:
                return no(Refusal(408, "request too slow"))
            body = parse_body(raw)
            if isinstance(body, Refusal):
                return no(body)
            request[BODY] = body
        return await handler(request)

    return gate
