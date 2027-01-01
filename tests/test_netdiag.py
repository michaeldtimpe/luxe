"""netdiag — layered network probes, classifier, and the chat tool.

Everything runs against LOCAL synthetic servers (silent TCP for handshake
timeouts, http.server for HTTP/portal shapes, a self-signed TLS server for
the interception case) or monkeypatched resolvers — no test touches the real
network, and every probe must return within its declared deadline.
"""

from __future__ import annotations

import http.server
import socket
import socketserver
import ssl
import threading
import time

import pytest

from luxe import netdiag
from luxe.netdiag import (
    LadderReport,
    NetReport,
    Probe,
    classify,
    make_net_probe_tool,
    probe_dns,
    probe_endpoint,
    probe_http,
    probe_portal,
    probe_tcp,
    probe_tls,
)


# --- local server helpers ----------------------------------------------------


@pytest.fixture
def silent_server():
    """Accepts TCP connections and never sends a byte — the TLS-filtering
    signature (handshake sent, no reply)."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]
    stop = threading.Event()
    conns = []

    def _loop():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                c, _ = srv.accept()
                conns.append(c)  # hold open, never respond
            except socket.timeout:
                continue
            except OSError:
                break

    t = threading.Thread(target=_loop, daemon=True)
    t.start()
    yield port
    stop.set()
    for c in conns:
        c.close()
    srv.close()


class _Handler(http.server.BaseHTTPRequestHandler):
    """Path-keyed responses: /success (portal-free body), /portal (302),
    /health (200), anything else 200 'hello'."""

    def do_GET(self):  # noqa: N802 (stdlib naming)
        if self.path.startswith("/portal"):
            self.send_response(302)
            self.send_header("Location", "http://10.0.0.1/login")
            self.end_headers()
            return
        body = b"Success" if self.path.startswith("/success") else b"hello"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # keep pytest output clean
        pass


@pytest.fixture
def http_server():
    with socketserver.TCPServer(("127.0.0.1", 0), _Handler) as httpd:
        port = httpd.server_address[1]
        # poll_interval: shutdown() waits out one poll (0.5s by default).
        t = threading.Thread(target=httpd.serve_forever,
                             kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        yield port
        httpd.shutdown()


def _self_signed_cert(tmp_path):
    """Generate a self-signed localhost cert (cryptography is in the venv)."""
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now)
            .not_valid_after(now + datetime.timedelta(days=1))
            .sign(key, hashes.SHA256()))
    certfile = tmp_path / "cert.pem"
    keyfile = tmp_path / "key.pem"
    certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    keyfile.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption()))
    return str(certfile), str(keyfile)


@pytest.fixture
def selfsigned_tls_server(tmp_path):
    """A real TLS server whose cert no client trusts — the interception
    (captive portal / MITM) signature: handshake completes, verification
    fails."""
    certfile, keyfile = _self_signed_cert(tmp_path)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile, keyfile)
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def _loop():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                raw, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                tls = ctx.wrap_socket(raw, server_side=True)
                tls.close()
            except (ssl.SSLError, OSError):
                raw.close()

    t = threading.Thread(target=_loop, daemon=True)
    t.start()
    yield port
    stop.set()
    srv.close()


# --- individual probes -------------------------------------------------------


def test_tcp_probe_connects(http_server):
    p = probe_tcp("127.0.0.1", http_server, timeout=2.0)
    assert p.ok and p.layer == "tcp"


def test_tcp_probe_fails_fast_on_closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()  # nothing listening now
    t0 = time.monotonic()
    p = probe_tcp("127.0.0.1", port, timeout=2.0)
    assert not p.ok
    assert time.monotonic() - t0 < 3.0


def test_tls_probe_times_out_bounded_on_silent_server(silent_server):
    """The plane signature: TCP accepts, handshake never answered. The probe
    must return within its deadline — never hang like the curls did."""
    t0 = time.monotonic()
    p = probe_tls("127.0.0.1", silent_server, timeout=0.3)
    wall = time.monotonic() - t0
    assert not p.ok
    assert "timed out" in p.error
    assert wall < 4.0  # deadline + slack, nowhere near a hang


def test_tls_probe_flags_untrusted_cert(selfsigned_tls_server):
    p = probe_tls("127.0.0.1", selfsigned_tls_server, timeout=3.0)
    assert not p.ok
    assert "UNTRUSTED" in p.error


def test_http_probe_ok(http_server):
    p = probe_http(f"http://127.0.0.1:{http_server}/x", timeout=3.0)
    assert p.ok and "200" in p.detail and p.layer == "http"


def test_portal_probe_clean_network(http_server, monkeypatch):
    monkeypatch.setattr(netdiag, "PORTAL_URL",
                        f"http://127.0.0.1:{http_server}/success")
    p = probe_portal(timeout=3.0)
    assert p.ok


def test_portal_probe_detects_redirect(http_server, monkeypatch):
    monkeypatch.setattr(netdiag, "PORTAL_URL",
                        f"http://127.0.0.1:{http_server}/portal")
    p = probe_portal(timeout=3.0)
    assert not p.ok
    assert "portal" in p.error and "10.0.0.1" in p.error


def test_endpoint_probe_health(http_server):
    p = probe_endpoint("local", f"http://127.0.0.1:{http_server}", timeout=3.0)
    assert p.ok and p.detail == "healthy"


def test_dns_probe_resolves(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 443))])
    p = probe_dns("example.com", timeout=2.0)
    assert p.ok and "93.184.216.34" in p.detail


def test_dns_probe_reports_nxdomain(monkeypatch):
    def _raise(*a, **k):
        raise socket.gaierror(8, "nodename nor servname provided")

    monkeypatch.setattr(socket, "getaddrinfo", _raise)
    p = probe_dns("no-such-host.invalid", timeout=2.0)
    assert not p.ok and "resolution failed" in p.error


def test_dns_probe_bounded_when_resolver_hangs(monkeypatch):
    """getaddrinfo has no timeout parameter — a dead resolver must not hang
    the probe (the module runs it on an abandoned daemon thread)."""
    def _hang(*a, **k):
        time.sleep(5)
        return []

    monkeypatch.setattr(socket, "getaddrinfo", _hang)
    t0 = time.monotonic()
    p = probe_dns("example.com", timeout=0.2)
    assert not p.ok and "no answer" in p.error
    assert time.monotonic() - t0 < 2.0


# --- classifier (pure) -------------------------------------------------------


def _P(layer, ok, target="t", ms=10.0, error=""):
    return Probe(layer, target, ok, ms, error=error)


def test_classify_ok():
    probes = [_P("dns", True), _P("tcp", True), _P("tls", True),
              _P("https", True), _P("portal", True)]
    assert classify(probes) == netdiag.V_OK


def test_classify_offline_everything_dead():
    probes = [_P("dns", False), _P("tcp", False),
              _P("tcp", False, target=f"{netdiag.DNSLESS_IP}:443")]
    assert classify(probes) == netdiag.V_OFFLINE


def test_classify_dns_broken_when_raw_ip_works():
    probes = [_P("dns", False), _P("tcp", False),
              _P("tcp", True, target=f"{netdiag.DNSLESS_IP}:443")]
    assert classify(probes) == netdiag.V_DNS_BROKEN


def test_classify_tcp_blocked():
    probes = [_P("dns", True), _P("tcp", False),
              _P("tcp", True, target=f"{netdiag.DNSLESS_IP}:443")]
    assert classify(probes) == netdiag.V_TCP_BLOCKED


def test_classify_captive_portal_wins_over_tls():
    probes = [_P("dns", True), _P("tcp", True),
              _P("tls", False, error="handshake timed out after 5s"),
              _P("portal", False, error="HTTP 302 → http://x — a portal is "
                                        "answering for the internet")]
    assert classify(probes) == netdiag.V_PORTAL


def test_classify_tls_blocked_the_plane_case():
    """Session 5bb630813c21: DNS ✓, TCP ✓, handshake never completes."""
    probes = [_P("dns", True), _P("tcp", True),
              _P("tls", False, error="handshake timed out after 5s"),
              _P("portal", True)]
    assert classify(probes) == netdiag.V_TLS_BLOCKED


def test_classify_tls_intercepted():
    probes = [_P("dns", True), _P("tcp", True),
              _P("tls", False, error="handshake completed but cert UNTRUSTED: x"),
              _P("portal", True)]
    assert classify(probes) == netdiag.V_TLS_INTERCEPTED


def test_classify_degraded_when_https_slow():
    probes = [_P("dns", True), _P("tcp", True), _P("tls", True),
              _P("https", True, ms=8000.0), _P("portal", True)]
    assert classify(probes) == netdiag.V_DEGRADED


# --- ladder assembly + report ------------------------------------------------


def _fake_ladder_probes(monkeypatch):
    monkeypatch.setattr(netdiag, "probe_dns",
                        lambda host, timeout=0: _P("dns", True, host))
    monkeypatch.setattr(netdiag, "probe_tcp",
                        lambda host, port=443, timeout=0, ip="":
                        _P("tcp", True, f"{host}:{port}"))
    monkeypatch.setattr(netdiag, "probe_tls",
                        lambda host, port=443, timeout=0, ip="":
                        _P("tls", True, f"{host}:{port}"))
    monkeypatch.setattr(netdiag, "probe_http",
                        lambda url, timeout=0, layer=None:
                        _P(layer or ("https" if url.startswith("https")
                                     else "http"), True, url))
    monkeypatch.setattr(netdiag, "probe_portal",
                        lambda timeout=0: _P("portal", True))


def test_run_ladder_assembles_all_layers(monkeypatch):
    _fake_ladder_probes(monkeypatch)
    report = netdiag.run_ladder("example.com")
    layers = [p.layer for p in report.probes]
    assert layers == ["dns", "tcp", "tls", "http", "https", "portal", "tcp"]
    assert report.verdict == netdiag.V_OK
    assert report.advice


def test_full_report_probes_configured_backends(monkeypatch, http_server):
    from luxe.config import BackendEntry, PipelineConfig, RoleConfig

    _fake_ladder_probes(monkeypatch)
    cfg = PipelineConfig(
        models={"monolith": "M"},
        roles={"monolith": RoleConfig(model_key="monolith")},
        backends={"local": BackendEntry(
            base_url=f"http://127.0.0.1:{http_server}", default=True)},
    )
    report = netdiag.full_report(cfg, host="example.com")
    assert len(report.endpoints) == 1
    assert report.endpoints[0].ok
    assert "local" in report.endpoints[0].target


def test_full_report_without_config_is_ladder_only(monkeypatch):
    _fake_ladder_probes(monkeypatch)
    report = netdiag.full_report(None, host="example.com")
    assert report.endpoints == []
    assert report.ladder.verdict == netdiag.V_OK


# --- the chat tool -----------------------------------------------------------


def test_net_probe_tool_returns_verdict_first(monkeypatch):
    canned = LadderReport(host="h", probes=[_P("dns", True)],
                          verdict=netdiag.V_TLS_BLOCKED,
                          advice=netdiag._ADVICE[netdiag.V_TLS_BLOCKED])
    monkeypatch.setattr(netdiag, "run_ladder", lambda host: canned)
    defn, fn = make_net_probe_tool()
    assert defn.name == "net_probe"
    out, err = fn({"host": "h"})
    assert err is None
    assert out.splitlines()[0].startswith("verdict: tls-blocked")


def test_net_probe_tool_never_raises(monkeypatch):
    def _boom(host):
        raise RuntimeError("wires cut")

    monkeypatch.setattr(netdiag, "run_ladder", _boom)
    _defn, fn = make_net_probe_tool()
    out, err = fn({})
    assert out == "" and "wires cut" in err


def test_render_lines_marks_failures():
    report = NetReport(
        ladder=LadderReport(host="h", probes=[
            _P("dns", True), _P("tls", False, error="handshake timed out")]),
        endpoints=[_P("endpoint", False, target="remote1", error="unreachable")])
    lines = netdiag.render_lines(report)
    assert [ok for ok, _ in lines] == [True, False, False]
    assert "handshake timed out" in lines[1][1]


# --- bounded ladder (kit review 2026-09-26 #5) --------------------------------


def test_dns_failure_skips_every_name_rung(monkeypatch):
    """After the DNS rung times out, tcp/tls/http/https/portal would each
    re-run getaddrinfo with NO deadline. They are skipped; the DNS-free rung
    still runs and the verdict is unchanged."""
    _fake_ladder_probes(monkeypatch)
    monkeypatch.setattr(netdiag, "probe_dns",
                        lambda host, timeout=0: _P("dns", False, host,
                                                   error="no answer in 3s"))
    dialled: list[str] = []

    def _tcp(host, port=443, timeout=0, ip=""):
        dialled.append(host)
        return _P("tcp", True, f"{host}:{port}")
    monkeypatch.setattr(netdiag, "probe_tcp", _tcp)
    for name in ("probe_tls", "probe_http", "probe_portal"):
        monkeypatch.setattr(netdiag, name,
                            lambda *a, **k: pytest.fail("name rung ran"))

    report = netdiag.run_ladder("example.com")
    assert dialled == [netdiag.DNSLESS_IP]
    skipped = [p for p in report.probes if "skipped" in p.error]
    assert {p.layer for p in skipped} == {"tcp", "tls", "http", "https",
                                          "portal"}
    assert report.verdict == netdiag.V_DNS_BROKEN


def test_tcp_and_tls_dial_the_resolved_address(monkeypatch):
    _fake_ladder_probes(monkeypatch)
    monkeypatch.setattr(netdiag, "probe_dns",
                        lambda host, timeout=0: Probe("dns", host, True, 5.0,
                                                      detail="203.0.113.7, ::1"))
    seen: dict[str, str] = {}

    def _rec(layer):
        def _probe(host, port=443, timeout=0, ip=""):
            if host != netdiag.DNSLESS_IP:
                seen[layer] = ip
            return _P(layer, True, f"{host}:{port}")
        return _probe
    monkeypatch.setattr(netdiag, "probe_tcp", _rec("tcp"))
    monkeypatch.setattr(netdiag, "probe_tls", _rec("tls"))
    netdiag.run_ladder("example.com")
    assert seen == {"tcp": "203.0.113.7", "tls": "203.0.113.7"}


def test_a_hung_rung_cannot_hold_the_ladder_past_its_budget(monkeypatch):
    import threading
    import time as _time

    _fake_ladder_probes(monkeypatch)
    release = threading.Event()

    def _hang(*a, **k):
        release.wait(30)
        return _P("http", True)
    monkeypatch.setattr(netdiag, "probe_http", _hang)
    monkeypatch.setattr(netdiag, "_LADDER_BUDGET_S", 0.3)
    t0 = _time.monotonic()
    try:
        report = netdiag.run_ladder("example.com")
    finally:
        release.set()
    assert _time.monotonic() - t0 < 5
    http = [p for p in report.probes if p.layer in ("http", "https")]
    assert http and all(not p.ok and "no result" in p.error for p in http)


def test_ladder_budget_covers_the_worst_legitimate_probe():
    """httpx applies HTTP_TIMEOUT_S to connect AND read; TLS connects then
    handshakes. A slow-but-working probe must finish inside the budget."""
    assert netdiag._LADDER_BUDGET_S > 2 * netdiag.HTTP_TIMEOUT_S
    assert netdiag._LADDER_BUDGET_S > 2 * netdiag.TLS_TIMEOUT_S


def test_slow_but_working_https_is_degraded_not_tls_blocked(monkeypatch):
    """PR #14 review: with a 7s wall budget an https probe answering after
    8s was abandoned as a FAILURE and classify said tls-blocked — the
    in-flight Wi-Fi case, where main said degraded. Time is scaled down
    (budget 1.0s, answer at 0.3s reporting 8s) so the test stays fast."""
    import time as _time

    _fake_ladder_probes(monkeypatch)

    def _slow_https(url, timeout=0, layer=None):
        _time.sleep(0.3)
        return _P("https" if url.startswith("https") else "http", True, url,
                  ms=8000.0)
    monkeypatch.setattr(netdiag, "probe_http", _slow_https)
    monkeypatch.setattr(netdiag, "_LADDER_BUDGET_S", 1.0)
    assert netdiag.run_ladder("example.com").verdict == netdiag.V_DEGRADED


def test_budget_timeout_is_inconclusive_not_a_tls_failure(monkeypatch):
    import threading

    _fake_ladder_probes(monkeypatch)
    release = threading.Event()

    def _hang(url, timeout=0, layer=None):
        release.wait(30)
        return _P("https", True, url)
    monkeypatch.setattr(netdiag, "probe_http", _hang)
    monkeypatch.setattr(netdiag, "_LADDER_BUDGET_S", 0.3)
    try:
        report = netdiag.run_ladder("example.com")
    finally:
        release.set()
    https = next(p for p in report.probes if p.layer == "https")
    assert https.inconclusive
    assert report.verdict != netdiag.V_TLS_BLOCKED
