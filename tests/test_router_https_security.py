"""Strict HTTPS and certificate fingerprint pinning (issue #53).

These tests talk to real local HTTPS and HTTP servers, so they prove the pin is checked
during the TLS handshake (before any request reaches the router) and that strict HTTPS
never lets a plain HTTP request leave Home Assistant.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import http.server
import ssl
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from tests.module_loader import load_cudy_module

router_module = load_cudy_module("router")


def _write_self_signed_certificate(directory: Path, common_name: str) -> tuple[Path, Path, str]:
    """Write a Cudy-style self-signed certificate (no subject alternative name)."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    cert_path = directory / f"{common_name}.pem"
    key_path = directory / f"{common_name}.key"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    fingerprint = hashlib.sha256(certificate.public_bytes(serialization.Encoding.DER)).hexdigest()
    return cert_path, key_path, router_module.format_certificate_fingerprint(fingerprint)


class _RecordingHandler(http.server.BaseHTTPRequestHandler):
    """Answers every request and records its path, so tests can see what reached the server."""

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        self.server.requests_seen.append(self.path)  # type: ignore[attr-defined]
        redirect = getattr(self.server, "redirect_to", None)
        if redirect and self.path.startswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", redirect)
            self.end_headers()
            return
        body = b"<html><body>ok</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        return


class _QuietServer(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address) -> None:
        # A refused TLS handshake is the expected outcome in several tests.
        return


@contextmanager
def _server(*, cert_path: Path | None = None, key_path: Path | None = None, redirect_to: str | None = None):
    server = _QuietServer(("127.0.0.1", 0), _RecordingHandler)
    server.requests_seen = []  # type: ignore[attr-defined]
    server.redirect_to = redirect_to  # type: ignore[attr-defined]
    scheme = "http"
    if cert_path is not None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert_path, key_path)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        scheme = "https"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, f"{scheme}://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def router_certificate(tmp_path):
    return _write_self_signed_certificate(tmp_path, "router")


@pytest.fixture
def other_certificate(tmp_path):
    return _write_self_signed_certificate(tmp_path, "impostor")


def _get(router, url: str):
    return router._request("GET", url, timeout=5, headers={}, retries=0, reauth_on_403=False)


# --- fingerprint parsing -------------------------------------------------------------------


def test_fingerprint_accepts_browser_openssl_and_bare_formats() -> None:
    digits = "ab" * 32
    expected = ":".join(["AB"] * 32)
    assert router_module.normalize_certificate_fingerprint(digits) == expected
    assert router_module.normalize_certificate_fingerprint(expected.lower()) == expected
    assert router_module.normalize_certificate_fingerprint(f"sha256 Fingerprint={expected}") == expected
    assert router_module.normalize_certificate_fingerprint(" ".join(["ab"] * 32)) == expected
    assert router_module.normalize_certificate_fingerprint("") is None
    assert router_module.normalize_certificate_fingerprint(None) is None


@pytest.mark.parametrize("value", ["ab" * 20, "zz" * 32, "ab" * 33, "not a fingerprint"])
def test_fingerprint_rejects_anything_but_sha256(value: str) -> None:
    with pytest.raises(ValueError):
        router_module.normalize_certificate_fingerprint(value)


def test_router_refuses_to_start_with_a_malformed_pin() -> None:
    """A broken pin must fail closed, not quietly connect without checking."""
    with pytest.raises(ValueError):
        router_module.CudyRouter(None, "192.168.10.1", "admin", "pw", certificate_fingerprint="abc")


# --- certificate pinning against a real TLS server -----------------------------------------


def test_pinned_router_connects_when_the_certificate_matches(router_certificate) -> None:
    cert_path, key_path, fingerprint = router_certificate
    with _server(cert_path=cert_path, key_path=key_path) as (server, base_url):
        router = router_module.CudyRouter(None, base_url, "admin", "pw", certificate_fingerprint=fingerprint)
        response = _get(router, f"{base_url}/cgi-bin/luci/")

    assert response is not None and response.status_code == 200
    assert server.requests_seen == ["/cgi-bin/luci/"]
    assert router.certificate_mismatch is False


def test_pinned_router_sends_nothing_to_a_different_certificate(router_certificate, other_certificate, caplog) -> None:
    _, _, pinned = router_certificate
    impostor_cert, impostor_key, presented = other_certificate
    with _server(cert_path=impostor_cert, key_path=impostor_key) as (server, base_url):
        router = router_module.CudyRouter(None, base_url, "admin", "pw", certificate_fingerprint=pinned)
        first = _get(router, f"{base_url}/cgi-bin/luci/?secret=1")
        second = _get(router, f"{base_url}/cgi-bin/luci/admin/panel")

    assert first is None and second is None
    # The handshake failed, so no HTTP request (and no cookie or password) reached the server.
    assert server.requests_seen == []
    assert router.certificate_mismatch is True
    assert router.presented_certificate_fingerprint == presented
    assert presented in router.certificate_mismatch_message()
    assert pinned in router.certificate_mismatch_message()
    # Logged once with both fingerprints, not once per request.
    assert caplog.text.count("does not match the saved fingerprint") == 1


def test_unpinned_router_still_accepts_self_signed_certificates(router_certificate) -> None:
    """Without a fingerprint, behaviour matches earlier releases."""
    cert_path, key_path, _ = router_certificate
    with _server(cert_path=cert_path, key_path=key_path) as (server, base_url):
        router = router_module.CudyRouter(None, base_url, "admin", "pw")
        response = _get(router, f"{base_url}/")

    assert response is not None and response.status_code == 200


def test_authenticate_reports_a_certificate_mismatch(monkeypatch, router_certificate, other_certificate) -> None:
    monkeypatch.setattr(router_module.time, "sleep", lambda _seconds: None)
    _, _, pinned = router_certificate
    impostor_cert, impostor_key, presented = other_certificate
    with _server(cert_path=impostor_cert, key_path=impostor_key) as (server, base_url):
        router = router_module.CudyRouter(None, base_url, "admin", "pw", certificate_fingerprint=pinned)
        assert router.authenticate() is False

    assert router.last_auth_failure == router_module.AUTH_FAILURE_CERTIFICATE
    assert router.presented_certificate_fingerprint == presented
    assert server.requests_seen == []


def test_refresh_raises_instead_of_publishing_empty_data(monkeypatch, router_certificate, other_certificate) -> None:
    _, _, pinned = router_certificate
    impostor_cert, impostor_key, _ = other_certificate

    async def fake_collect(router, hass, options, device_model):
        return {"system": router.get("admin/system/status")}

    monkeypatch.setattr(router_module, "collect_router_data", fake_collect)
    with _server(cert_path=impostor_cert, key_path=impostor_key) as (_server_obj, base_url):
        router = router_module.CudyRouter(None, base_url, "admin", "pw", certificate_fingerprint=pinned)
        with pytest.raises(router_module.CertificateMismatchError, match="does not match the saved fingerprint"):
            asyncio.run(router.get_data(None, {}, "default"))


def test_refresh_recovers_once_the_certificate_matches_again(monkeypatch, router_certificate) -> None:
    """The mismatch flag is per refresh, so a fixed certificate needs no restart."""
    cert_path, key_path, fingerprint = router_certificate

    async def fake_collect(router, hass, options, device_model):
        return {"page": router.get("admin/system/status")}

    monkeypatch.setattr(router_module, "collect_router_data", fake_collect)
    with _server(cert_path=cert_path, key_path=key_path) as (_server_obj, base_url):
        router = router_module.CudyRouter(None, base_url, "admin", "pw", certificate_fingerprint=fingerprint)
        router.certificate_mismatch = True  # left over from an earlier failed refresh
        data = asyncio.run(router.get_data(None, {}, "default"))

    assert "ok" in data["page"]


def test_fetch_certificate_fingerprint_reads_the_presented_certificate(router_certificate) -> None:
    cert_path, key_path, fingerprint = router_certificate
    with _server(cert_path=cert_path, key_path=key_path) as (server, base_url):
        assert router_module.fetch_certificate_fingerprint(base_url, timeout=5) == fingerprint
    assert server.requests_seen == []


def test_fetch_certificate_fingerprint_returns_none_without_https() -> None:
    with _server() as (_server_obj, base_url):
        port = base_url.rsplit(":", 1)[1]
        assert router_module.fetch_certificate_fingerprint(f"https://127.0.0.1:{port}", timeout=5) is None


# --- strict HTTPS --------------------------------------------------------------------------


def test_strict_https_upgrades_an_http_address_and_drops_the_http_fallback() -> None:
    router = router_module.CudyRouter(None, "http://192.168.10.1", "admin", "pw", strict_https=True)
    assert router.base_url == "https://192.168.10.1"
    assert router._candidate_base_urls() == ["https://192.168.10.1"]


def test_default_mode_keeps_the_http_fallback() -> None:
    router = router_module.CudyRouter(None, "192.168.10.1", "admin", "pw")
    assert router._candidate_base_urls() == ["https://192.168.10.1", "http://192.168.10.1"]


def test_strict_https_never_sends_a_plain_http_request(caplog) -> None:
    with _server() as (server, base_url):
        router = router_module.CudyRouter(None, "192.168.10.1", "admin", "pw", strict_https=True)
        assert _get(router, f"{base_url}/cgi-bin/luci/") is None

    assert server.requests_seen == []
    assert router.plain_http_refused is True
    assert "Strict HTTPS is on" in caplog.text


def test_strict_https_refuses_a_redirect_from_https_to_http(router_certificate) -> None:
    cert_path, key_path, fingerprint = router_certificate
    with _server() as (plain_server, plain_url):
        with _server(cert_path=cert_path, key_path=key_path, redirect_to=f"{plain_url}/cgi-bin/luci/") as (
            tls_server,
            tls_url,
        ):
            router = router_module.CudyRouter(
                None, tls_url, "admin", "pw", strict_https=True, certificate_fingerprint=fingerprint
            )
            response = router._request(
                "GET",
                f"{tls_url}/redirect",
                timeout=5,
                headers={},
                retries=0,
                reauth_on_403=False,
                allow_redirects=True,
            )

    assert response is None
    assert tls_server.requests_seen == ["/redirect"]
    assert plain_server.requests_seen == []


def test_without_strict_https_the_same_redirect_is_followed(router_certificate) -> None:
    """Shows the redirect test above is meaningful: default mode does follow it."""
    cert_path, key_path, _ = router_certificate
    with _server() as (plain_server, plain_url):
        with _server(cert_path=cert_path, key_path=key_path, redirect_to=f"{plain_url}/cgi-bin/luci/") as (
            _tls_server,
            tls_url,
        ):
            router = router_module.CudyRouter(None, tls_url, "admin", "pw")
            response = router._request(
                "GET",
                f"{tls_url}/redirect",
                timeout=5,
                headers={},
                retries=0,
                reauth_on_403=False,
                allow_redirects=True,
            )

    assert response is not None and response.status_code == 200
    assert plain_server.requests_seen == ["/cgi-bin/luci/"]
