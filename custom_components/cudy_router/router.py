"""Provides the backend for a Cudy router."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import ssl
import threading
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from http.cookies import SimpleCookie
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any

import requests
import urllib3
from requests.adapters import HTTPAdapter
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from .bs4_compat import BeautifulSoup
from .parser_settings import (
    CELLULAR_BAND_FIELDS,
    CELLULAR_BAND_SELECTION_FIELD,
    parse_cellular_band_groups,
)
from .router_data import collect_router_data

_LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

DEFAULT_GET_TIMEOUT = 30
DEFAULT_PAGE_TIMEOUT = 15
DEFAULT_POST_TIMEOUT = 30
MAX_FORM_REDIRECTS = 3
DEFAULT_RETRIES = 2
RETRY_BACKOFF_SECONDS = 0.35
RETRYABLE_STATUSES = {408, 429, 500, 502, 503, 504}
AUTH_COOKIE_NAMES = ("sysauth", "sysauth_http", "sysauth_https")
AUTH_FAILURE_UNREACHABLE = "unreachable"
AUTH_FAILURE_NO_LOGIN_FORM = "no_login_form"
AUTH_FAILURE_REJECTED = "rejected"
AUTH_FAILURE_CERTIFICATE = "certificate_mismatch"
SLOW_REQUEST_LOG_SECONDS = 10.0
REDACTED_QUERY_PARAMS = {"client", "cfg", "hostname", "mac", "macaddr"}
CERTIFICATE_FETCH_TIMEOUT = 10
_FINGERPRINT_MISMATCH_MARKER = "Fingerprints did not match"
# Online firmware checks ask Cudy's server, so run them twice a day rather than every refresh.
FIRMWARE_CHECK_INTERVAL_SECONDS = 12 * 60 * 60
FIRMWARE_CHECK_POLLS = 20
FIRMWARE_CHECK_POLL_SECONDS = 1.0
_FIRMWARE_CHECK_POST_RE = re.compile(
    r"""\$\.post\(\s*['"](?P<path>[^'"]*/updatecheck)['"]\s*,\s*\{\s*token\s*:\s*['"](?P<token>[^'"]+)['"]"""
)
_FIRMWARE_CHECK_STATUS_RE = re.compile(r"""['"](?P<path>[^'"]*/checkstatus/[^'"]*)['"]""")
_FIRMWARE_CHECK_RELOAD_RE = re.compile(
    r"""cbi_xhr_load\([^,]+,\s*['"]get['"]\s*,\s*['"](?P<path>[^'"]+)['"]\s*,\s*['"](?P<query>updatecheck=[^'"]*)['"]"""
)
_PRESENTED_FINGERPRINT_RE = re.compile(r'got "([0-9a-fA-F]{64})"')


class StrictHttpsError(requests.exceptions.RequestException):
    """A plain-HTTP request that strict HTTPS mode refused to send."""


class CertificateMismatchError(Exception):
    """The router presented an HTTPS certificate that does not match the saved fingerprint."""


def format_certificate_fingerprint(hex_digits: str) -> str:
    """Format a hex digest the way browsers and openssl show it: AA:BB:CC:..."""
    digits = hex_digits.replace(":", "").upper()
    return ":".join(digits[index : index + 2] for index in range(0, len(digits), 2))


def normalize_certificate_fingerprint(value: object) -> str | None:
    """Return a SHA-256 certificate fingerprint as AA:BB:..., or None when blank.

    Accepts colons, spaces or dashes between the pairs, either case, and openssl's
    "sha256 Fingerprint=AA:BB:..." output pasted as is. Raises ValueError for anything
    that is not 64 hex digits.
    """
    text = str(value or "").strip()
    if not text:
        return None
    if "=" in text:
        text = text.rsplit("=", 1)[1]
    digits = re.sub(r"[\s:\-]", "", text).lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digits):
        raise ValueError("Not a SHA-256 certificate fingerprint")
    return format_certificate_fingerprint(digits)


def fetch_certificate_fingerprint(base_url: str, timeout: float = CERTIFICATE_FETCH_TIMEOUT) -> str | None:
    """Return the SHA-256 fingerprint of the certificate the router presents over HTTPS.

    Only reads the certificate: the handshake carries no request, cookie or password.
    Returns None when the router does not answer over HTTPS.
    """
    parsed = urllib.parse.urlsplit(base_url if "://" in base_url else f"https://{base_url}")
    host = parsed.hostname
    if not host:
        return None
    port = (parsed.port if parsed.scheme == "https" else None) or 443
    try:
        pem = ssl.get_server_certificate((host, port), timeout=timeout)
        der = ssl.PEM_cert_to_DER_cert(pem)
    except (OSError, ValueError) as err:
        _LOGGER.debug("Could not read the router's HTTPS certificate: %s", err)
        return None
    return format_certificate_fingerprint(hashlib.sha256(der).hexdigest())


class _PinnedCertificateAdapter(HTTPAdapter):
    """HTTPS transport that rejects any certificate except the one with the saved fingerprint.

    urllib3 compares the fingerprint during the TLS handshake, before a request, cookie or
    password is sent. Cudy routers ship self-signed certificates without a usable host name,
    so the fingerprint replaces CA and host name checks rather than adding to them.
    """

    def __init__(self, fingerprint: str, **kwargs: Any) -> None:
        # HTTPAdapter.__init__ calls init_poolmanager, which needs the fingerprint.
        self._fingerprint = fingerprint
        super().__init__(**kwargs)

    def init_poolmanager(self, connections: int, maxsize: int, block: bool = False, **pool_kwargs: Any) -> None:
        pool_kwargs["assert_fingerprint"] = self._fingerprint
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)

    def proxy_manager_for(self, proxy: str, **proxy_kwargs: Any) -> Any:
        # A proxy set in Home Assistant's environment must not bypass the pin.
        proxy_kwargs["assert_fingerprint"] = self._fingerprint
        return super().proxy_manager_for(proxy, **proxy_kwargs)


class _RefusePlainHttpAdapter(HTTPAdapter):
    """Transport for http:// in strict HTTPS mode: refuses before anything is sent.

    Mounting it on the session also stops requests from following a redirect from
    HTTPS to HTTP, because each redirect hop goes back through the session's adapters.
    """

    def send(self, request: Any, *args: Any, **kwargs: Any) -> Any:
        raise StrictHttpsError(
            f"Strict HTTPS is on, so the plain HTTP request to {_safe_request_target(request.url)} was not sent"
        )


@dataclass(slots=True)
class _LoginFormInfo:
    """Resolved login form metadata for browser-style authentication."""

    page_url: str
    action_url: str
    html: str
    csrf: str
    token: str
    salt: str
    language: str


def _sha256_hex(s: str) -> str:
    """Compute SHA256 hash and return as hex string."""
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _sysauth_password_hash(password: str, salt_hex: str, kdfiter: int) -> str:
    """Mirror sysauth.js's sysauth_password_hash() for the nonce/RSA login flow.

    With kdfiter > 0 this is PBKDF2-HMAC-SHA256 over the raw salt bytes; with
    kdfiter == 0 it is a single SHA256 of password+salt (salt used as text,
    matching the JS `password + salt` string concatenation).
    """
    if kdfiter > 0:
        salt_bytes = bytes.fromhex(salt_hex)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt_bytes, kdfiter, dklen=32)
        return digest.hex()
    return _sha256_hex(password + salt_hex)


def _rsa_oaep_encrypt_b64(public_key_b64: str, plaintext: str) -> str:
    """Encrypt plaintext with an RSA public key using OAEP/SHA256, base64-encoded.

    Cudy's bundled jsencrypt.min.js overrides the OAEP padding to use its own
    SHA-256 implementation for both the OAEP hash and MGF1 (hLen=32, not the
    stock JSEncrypt SHA-1 default), so this must match SHA-256/MGF1-SHA256.
    """
    key_pem = base64.b64decode(public_key_b64)
    public_key = serialization.load_pem_public_key(key_pem)
    ciphertext = public_key.encrypt(
        plaintext.encode("utf-8"),
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    return base64.b64encode(ciphertext).decode("ascii")


def _normalize_band(band: object) -> str:
    """Turn ``B8``, ``n78``, ``8`` or ``"08"`` into the router's band value (``8``, ``78``)."""
    text = str(band).strip().upper()
    if text[:1] in {"B", "N"}:
        text = text[1:]
    text = text.strip()
    return str(int(text)) if text.isdigit() else text


def _band_sort_key(band: str) -> tuple[int, str]:
    """Sort band values numerically where possible."""
    return (int(band), "") if band.isdigit() else (10**6, band)


def _band_group_label(group: str) -> str:
    """Return the user-facing name for a band group."""
    return "5G" if group == "nr5g_bands" else "LTE"


def cellular_band_request(
    *,
    lte_bands: Iterable[object] | None = None,
    nr5g_bands: Iterable[object] | None = None,
    enable: Iterable[object] | None = None,
    disable: Iterable[object] | None = None,
) -> tuple[dict[str, list[str]], dict[str, dict[str, bool]]]:
    """Turn ``set_cellular_bands`` service data into ``update_cellular_bands`` arguments.

    ``lte_bands``/``nr5g_bands`` replace a group's allowed list. ``enable`` and
    ``disable`` take prefixed bands (``B8`` for LTE, ``N78`` for 5G) so one list
    can cover both groups. Raises ValueError for an unprefixed or empty request.
    """
    selections: dict[str, list[str]] = {}
    if lte_bands is not None:
        selections["lte_bands"] = [_normalize_band(band) for band in lte_bands]
    if nr5g_bands is not None:
        selections["nr5g_bands"] = [_normalize_band(band) for band in nr5g_bands]

    changes: dict[str, dict[str, bool]] = {}
    for bands, enabled in ((enable, True), (disable, False)):
        for band in bands or []:
            text = str(band).strip().upper()
            if text.startswith("B"):
                group = "lte_bands"
            elif text.startswith("N"):
                group = "nr5g_bands"
            else:
                raise ValueError(
                    f"Band '{band}' needs a prefix: B for LTE (B8) or N for 5G (N78)"
                )
            normalized = _normalize_band(text)
            previous = changes.get(group, {}).get(normalized)
            if previous is not None and previous != enabled:
                raise ValueError(f"Band '{band}' is listed under both enable and disable")
            changes.setdefault(group, {})[normalized] = enabled

    if not selections and not changes:
        raise ValueError("Give at least one of lte_bands, nr5g_bands, enable or disable")
    return selections, changes


def _extract_hidden(html: str, name: str) -> str:
    """Extract value from hidden input field."""
    match = re.search(r'name="%s"[^>]*value="([^"]*)"' % re.escape(name), html)
    return match.group(1) if match else ""


_SMS_SEND_PATH = "admin/network/gcom/sms/sendsms"


def _encode_sms_hex(value: str) -> str:
    """Encode text the way the LuCI SMS page does: UTF-16BE as uppercase hex."""
    return value.encode("utf-16-be").hex().upper()


def _sms_send_follow_up_path(location: str) -> str | None:
    """Return the LuCI path of a send-SMS redirect, or None if it is not one."""
    if _SMS_SEND_PATH not in location:
        return None
    parsed = urllib.parse.urlsplit(location)
    path = parsed.path
    marker = "/cgi-bin/luci/"
    if marker in path:
        path = path.split(marker, 1)[1]
    path = path.lstrip("/")
    if not path.startswith(_SMS_SEND_PATH):
        return None
    return f"{path}?{parsed.query}" if parsed.query else path


def _sms_form_is_multipart(html: str) -> bool:
    """Return whether the SMS form posts as multipart/form-data."""
    return bool(re.search(r'enctype=["\']multipart/form-data["\']', html, re.IGNORECASE))


def _extract_model(html: str) -> str:
    """Extract device model in page"""
    match = re.search(r"<span>HW: ([a-zA-Z0-9 \-\.]+)<\/span>", html)
    return match.group(1) if match else ""


def _safe_request_target(url: str) -> str:
    """Return a log-safe request target without host or client identifiers."""
    parsed = urllib.parse.urlsplit(url)
    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    safe_query = urllib.parse.urlencode(
        [
            (key, "<redacted>" if key.lower() in REDACTED_QUERY_PARAMS else value)
            for key, value in query_pairs
        ],
        doseq=True,
    )
    target = parsed.path or url
    return f"{target}?{safe_query}" if safe_query else target


def _find_form_field_name_by_suffix(
    html: str,
    field_name_suffix: str,
    *,
    tag_names: tuple[str, ...],
) -> str:
    """Find a form field by suffix in an HTML document."""
    soup = BeautifulSoup(html or "", "html.parser")
    normalized_suffix = field_name_suffix.strip().lower()

    for tag_name in tag_names:
        for field in soup.find_all(tag_name):
            field_name = (field.get("name") or "").strip()
            if field_name and field_name.lower().endswith(normalized_suffix):
                return field_name
    return ""


def _find_state_form_field_name_by_suffix(
    html: str,
    field_name_suffix: str,
    *,
    tag_names: tuple[str, ...],
) -> str:
    """Find a LuCI state field by suffix, preferring cbid over cbi.cbe widget fields."""
    soup = BeautifulSoup(html or "", "html.parser")
    normalized_suffix = field_name_suffix.strip().lower()
    fallback = ""

    for tag_name in tag_names:
        for field in soup.find_all(tag_name):
            field_name = (field.get("name") or "").strip()
            if not field_name or not field_name.lower().endswith(normalized_suffix):
                continue
            if field_name.startswith("cbid."):
                return field_name
            if not fallback:
                fallback = field_name
    return fallback


def _compute_luci_password(plain_password: str, salt: str, token: str) -> str:
    """Compute the LuCI password hash.

    h1 = sha256(password + salt)
    luci_password = sha256(h1 + token)
    """
    h1 = _sha256_hex(plain_password + salt)
    return _sha256_hex(h1 + token) if token else h1


class CudyRouter:
    """Represents a router and provides functions for communication."""

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        username: str,
        password: str,
        device_model: str = "default",
        *,
        strict_https: bool = False,
        certificate_fingerprint: str | None = None,
    ) -> None:
        """Initialize the router.

        strict_https stops the integration from ever talking to the router over plain HTTP.
        certificate_fingerprint, a SHA-256 fingerprint, makes every HTTPS connection check the
        router's certificate against it before anything is sent. Raises ValueError when the
        fingerprint is malformed, so a broken pin fails closed rather than being ignored.
        """
        self.host = host
        self.auth_cookie: str | None = None
        self.auth_cookie_name = "sysauth"
        self.hass = hass
        self.username = username
        self.password = password
        self.device_model = device_model
        self.strict_https = bool(strict_https)
        self.certificate_fingerprint = normalize_certificate_fingerprint(certificate_fingerprint)
        self._session: requests.Session | None = None
        # Serialises band-selection writes so two quick toggles cannot overwrite each other.
        self._cellular_band_lock = threading.Lock()
        # Why the most recent authenticate() call failed, or None if it worked.
        self.last_auth_failure: str | None = None
        self._auth_reached_router = False
        self._auth_found_login_form = False
        # Set when the router presents a certificate that does not match the pin. Cleared at the
        # start of each login and each refresh, so a fixed pin recovers without a restart.
        self.certificate_mismatch = False
        self.presented_certificate_fingerprint: str | None = None
        self._reported_certificate_fingerprint: str | None = None
        self.plain_http_refused = False
        # Last online firmware check: the refreshed page and when it was attempted.
        self._firmware_check_html: str | None = None
        self._firmware_checked_at = 0.0
        # Determine base URL - always use https if no scheme provided
        if host.startswith("https://"):
            self.base_url = host.rstrip("/")
        elif host.startswith("http://"):
            # Allow http but prefer https
            self.base_url = host.rstrip("/")
            if self.strict_https:
                self.base_url = f"https://{self.base_url[len('http://'):]}"
        else:
            # Default to https for security
            self.base_url = f"https://{host}"

    def _get_session(self) -> requests.Session:
        """Get or create the requests session.

        Cudy routers ship self-signed certificates, so CA checking stays off. With a saved
        fingerprint every HTTPS connection is pinned to that certificate instead; with strict
        HTTPS, plain HTTP requests and redirects to HTTP are refused before they are sent.
        """
        if self._session is None:
            session = requests.Session()
            session.verify = False
            # Suppress SSL warnings for self-signed certs
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            if self.certificate_fingerprint:
                session.mount("https://", _PinnedCertificateAdapter(self.certificate_fingerprint))
            if self.strict_https:
                session.mount("http://", _RefusePlainHttpAdapter())
            self._session = session
        return self._session

    def certificate_mismatch_message(self) -> str:
        """Explain a certificate mismatch in words a user can act on."""
        presented = self.presented_certificate_fingerprint or "an unknown fingerprint"
        return (
            f"The router at {self.base_url} presented an HTTPS certificate with SHA-256 fingerprint "
            f"{presented}, which does not match the saved fingerprint {self.certificate_fingerprint}. "
            "Nothing was sent to it. If you updated the router's firmware or replaced its certificate, "
            "check the new fingerprint and update it in the integration's Configure options"
        )

    def _note_certificate_mismatch(self, err: Exception) -> bool:
        """Record a pinned-certificate failure; return False for any other connection error."""
        if not self.certificate_fingerprint or _FINGERPRINT_MISMATCH_MARKER not in str(err):
            return False
        match = _PRESENTED_FINGERPRINT_RE.search(str(err))
        self.certificate_mismatch = True
        if match:
            self.presented_certificate_fingerprint = format_certificate_fingerprint(match.group(1))
        # Log once per certificate seen, not on every refresh.
        reported = self.presented_certificate_fingerprint or "unknown"
        if reported != self._reported_certificate_fingerprint:
            self._reported_certificate_fingerprint = reported
            _LOGGER.error(self.certificate_mismatch_message())
        return True

    def _luci_url(self, path: str) -> str:
        """Build a LuCI endpoint URL from a relative path."""
        return f"{self.base_url}/cgi-bin/luci/{path.lstrip('/')}"

    def _set_session_auth_cookie(self, session: requests.Session) -> None:
        """Ensure session has the latest sysauth cookie if available."""
        if self.auth_cookie:
            session.cookies.set(self.auth_cookie_name, self.auth_cookie)

    def _candidate_base_urls(self) -> list[str]:
        """Return base URLs to try when discovering the login form."""
        candidates = [self.base_url]
        parsed = urllib.parse.urlsplit(self.base_url)
        if parsed.scheme == "https" and not self.strict_https:
            http_base = urllib.parse.urlunsplit(
                ("http", parsed.netloc, parsed.path, parsed.query, parsed.fragment)
            ).rstrip("/")
            if http_base and http_base not in candidates:
                candidates.append(http_base)
        return candidates

    def _request(
        self,
        method: str,
        url: str,
        *,
        timeout: int,
        headers: dict[str, str],
        allow_redirects: bool = False,
        silent: bool = False,
        retries: int = DEFAULT_RETRIES,
        reauth_on_403: bool = True,
        data: Any = None,
        files: Any = None,
    ) -> requests.Response | None:
        """Execute an HTTP request with shared retry/backoff/auth-refresh behavior."""
        if self.certificate_mismatch:
            # The pinned certificate already failed in this login or refresh: every further
            # request would fail the same way, so do not open more connections.
            return None
        session = self._get_session()
        last_error: Exception | None = None
        started_at = time.monotonic()
        safe_target = _safe_request_target(url)

        def log_if_slow(status: int | str) -> None:
            elapsed = time.monotonic() - started_at
            if elapsed >= SLOW_REQUEST_LOG_SECONDS:
                _LOGGER.warning(
                    "Slow router request: %s %s finished with %s after %.1fs",
                    method,
                    safe_target,
                    status,
                    elapsed,
                )

        for attempt in range(retries + 1):
            self._set_session_auth_cookie(session)
            try:
                response = session.request(
                    method=method,
                    url=url,
                    timeout=timeout,
                    headers=headers,
                    allow_redirects=allow_redirects,
                    data=data,
                    files=files,
                )
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as err:
                if self._note_certificate_mismatch(err):
                    # Retrying cannot change the certificate the router presents.
                    log_if_slow("certificate mismatch")
                    return None
                last_error = err
                if attempt < retries:
                    time.sleep(RETRY_BACKOFF_SECONDS * (2**attempt))
                    continue
                if not silent:
                    _LOGGER.debug("HTTP %s %s failed: %s", method, url, err)
                log_if_slow("timeout")
                return None
            except StrictHttpsError as err:
                if not self.plain_http_refused:
                    _LOGGER.warning("%s. Check the router's web interface has HTTPS turned on", err)
                self.plain_http_refused = True
                log_if_slow("refused")
                return None
            except requests.RequestException as err:
                last_error = err
                if not silent:
                    _LOGGER.debug("HTTP %s %s request exception: %s", method, url, err)
                log_if_slow("error")
                return None

            self._auth_reached_router = True
            # A pinned connection worked, so log the next mismatch again if one happens.
            self._reported_certificate_fingerprint = None
            if response.status_code == 403 and reauth_on_403 and attempt < retries:
                if self.authenticate():
                    continue
                if not silent:
                    _LOGGER.error("Authentication refresh failed for %s", url)
                log_if_slow(response.status_code)
                return response

            if response.status_code in RETRYABLE_STATUSES and attempt < retries:
                time.sleep(RETRY_BACKOFF_SECONDS * (2**attempt))
                continue

            log_if_slow(response.status_code)
            return response

        if not silent and last_error:
            _LOGGER.debug("HTTP %s %s failed after retries: %s", method, url, last_error)
        log_if_slow("failed")
        return None

    def _luci_get(
        self,
        path: str,
        *,
        timeout: int = DEFAULT_PAGE_TIMEOUT,
        headers: dict[str, str] | None = None,
        silent: bool = False,
    ) -> requests.Response | None:
        """Issue a GET request to a LuCI path with standard behavior."""
        return self._request(
            "GET",
            self._luci_url(path),
            timeout=timeout,
            headers=headers
            or {
                "User-Agent": "Mozilla/5.0",
                "Referer": f"{self.base_url}/cgi-bin/luci/admin",
            },
            allow_redirects=False,
            silent=silent,
        )

    def _luci_post(
        self,
        path: str,
        *,
        timeout: int = DEFAULT_POST_TIMEOUT,
        headers: dict[str, str] | None = None,
        silent: bool = False,
        data: Any = None,
        files: Any = None,
    ) -> requests.Response | None:
        """Issue a POST request to a LuCI path with standard behavior."""
        return self._request(
            "POST",
            self._luci_url(path),
            timeout=timeout,
            headers=headers
            or {
                "User-Agent": "Mozilla/5.0",
                "Referer": f"{self.base_url}/cgi-bin/luci/admin",
            },
            allow_redirects=False,
            silent=silent,
            data=data,
            files=files,
        )

    def get_cookie_header(self, force_auth: bool) -> str:
        """Returns a cookie header that should be used for authentication."""

        if not force_auth and self.auth_cookie:
            return f"{self.auth_cookie_name}={self.auth_cookie}"
        if self.authenticate() and self.auth_cookie:
            return f"{self.auth_cookie_name}={self.auth_cookie}"
        else:
            return ""

    def _browser_headers(self) -> dict[str, str]:
        """Headers that match browser navigation of the login page."""
        return {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": f"{self.base_url}/",
        }

    def _absolute_request(
        self,
        method: str,
        url: str,
        *,
        timeout: int,
        headers: dict[str, str],
        allow_redirects: bool = False,
        data: Any = None,
        silent: bool = False,
    ) -> requests.Response | None:
        """Issue an absolute-URL request with the shared transport behavior."""
        response = self._request(
            method,
            url,
            timeout=timeout,
            headers=headers,
            allow_redirects=allow_redirects,
            silent=silent,
            retries=1,
            reauth_on_403=False,
            data=data,
        )
        if response is not None:
            return response
        if self.certificate_mismatch:
            return None

        session = self._get_session()
        try:
            response = session.request(
                method=method,
                url=url,
                timeout=timeout,
                headers=headers,
                data=data,
                allow_redirects=allow_redirects,
            )
            self._auth_reached_router = True
            return response
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as err:
            if not silent:
                _LOGGER.debug("Fallback HTTP %s %s failed: %s", method, url, err)
        except requests.RequestException as err:
            if not silent:
                _LOGGER.debug("Fallback HTTP %s %s request exception: %s", method, url, err)
        return None

    def _find_login_form(self, html: str):
        """Return the login form if present in the HTML."""
        soup = BeautifulSoup(html or "", "html.parser")
        for form in soup.find_all("form"):
            has_luci_password = form.find("input", attrs={"name": "luci_password"}) is not None
            has_prompt = (
                form.find("input", attrs={"id": "luci_password2"}) is not None
                or form.find("input", attrs={"type": "password"}) is not None
            )
            has_auth_fields = (
                form.find("input", attrs={"name": "token"}) is not None
                or form.find("input", attrs={"name": "salt"}) is not None
            )
            if has_luci_password and (has_prompt or has_auth_fields):
                return form
        return None

    def _looks_like_login_page(self, html: str) -> bool:
        """Return whether the page appears to be the login form."""
        return self._find_login_form(html) is not None

    def _extract_form_field_value(self, form: Any, name: str) -> str:
        """Extract an input value from a form."""
        field = form.find("input", attrs={"name": name})
        if field is None:
            return ""
        return field.get("value", "")

    def _extract_default_language(self, form: Any) -> str:
        """Extract the selected/default LuCI language value from the login form."""
        field = form.find("select", attrs={"name": "luci_language"})
        if field is None:
            return "en"

        selected = field.find("option", selected=True)
        if selected is not None:
            return selected.get("value", "") or "en"

        first = field.find("option")
        if first is not None:
            return first.get("value", "") or "en"

        return field.get("value", "") or "en"

    def _discover_login_form(self) -> _LoginFormInfo | None:
        """Discover the active login form, following redirects when necessary."""
        headers = self._browser_headers()
        for base_url in self._candidate_base_urls():
            candidates = [
                f"{base_url}/",
                urllib.parse.urljoin(f"{base_url}/", "cgi-bin/luci/"),
            ]

            for url in candidates:
                response = self._absolute_request(
                    "GET",
                    url,
                    timeout=DEFAULT_PAGE_TIMEOUT,
                    headers=headers,
                    allow_redirects=True,
                    silent=False,
                )
                if response is None:
                    continue

                form = self._find_login_form(response.text)
                if form is None:
                    continue

                self._auth_found_login_form = True
                page_url = getattr(response, "url", url)
                action = form.get("action") or ""
                action_url = urllib.parse.urljoin(page_url, action or page_url)

                info = _LoginFormInfo(
                    page_url=page_url,
                    action_url=action_url,
                    html=response.text,
                    csrf=self._extract_form_field_value(form, "_csrf"),
                    token=self._extract_form_field_value(form, "token"),
                    salt=self._extract_form_field_value(form, "salt"),
                    language=self._extract_default_language(form),
                )

                if self.base_url != base_url:
                    _LOGGER.debug(
                        "Switching router base URL from %s to %s for login flow",
                        self.base_url,
                        base_url,
                    )
                    self.base_url = base_url

                _LOGGER.debug(
                    "Discovered login form at %s -> %s (csrf=%s token=%s salt=%s language=%s)",
                    page_url,
                    action_url,
                    bool(info.csrf),
                    bool(info.token),
                    bool(info.salt),
                    info.language,
                )
                return info

        _LOGGER.debug("Could not discover login form")
        return None

    def _extract_session_auth_cookie(self, response: requests.Response | None = None) -> bool:
        """Store the session auth cookie if present."""
        session = self._get_session()
        for cookie in session.cookies:
            if cookie.name in AUTH_COOKIE_NAMES and cookie.value:
                self.auth_cookie_name = cookie.name
                self.auth_cookie = cookie.value
                return True

        if response is None:
            return False

        set_cookie = response.headers.get("set-cookie", "")
        if not set_cookie:
            return False

        cookie = SimpleCookie()
        cookie.load(set_cookie)
        for cookie_name in AUTH_COOKIE_NAMES:
            if cookie.get(cookie_name):
                self.auth_cookie_name = cookie_name
                self.auth_cookie = cookie.get(cookie_name).value
                return True
        return False

    def _local_zonename(self) -> str:
        """Best-effort system timezone name for browser-style login submissions."""
        tzinfo = datetime.now().astimezone().tzinfo
        if tzinfo is None:
            return "UTC"

        zone_key = getattr(tzinfo, "key", None) or getattr(tzinfo, "zone", None)
        if isinstance(zone_key, str) and zone_key:
            return zone_key

        zone_name = str(tzinfo)
        return zone_name or "UTC"

    def _origin_for_url(self, url: str) -> str:
        """Return the scheme://host origin for a URL."""
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
        return self.base_url

    def _login_confirmed_via_panel(self) -> bool:
        """Confirm auth by loading the admin panel and ensuring it is not the login page."""
        response = self._absolute_request(
            "GET",
            self._luci_url("admin/panel"),
            timeout=DEFAULT_PAGE_TIMEOUT,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Referer": f"{self.base_url}/cgi-bin/luci/admin",
            },
            allow_redirects=True,
            silent=True,
        )
        if response is None:
            return False

        if self._extract_session_auth_cookie(response):
            return True

        if response.status_code == 403:
            return False

        return not self._looks_like_login_page(response.text)

    def _authenticate_nonce_rsa(self) -> bool:
        """Nonce+RSA-OAEP authentication (newer LuCI firmware, e.g. WR3000S 2.5.30+).

        Mirrors sysauth.js: fetch the login form for its CSRF token, request a
        per-attempt nonce/salt/kdfiter/RSA-public-key bundle from
        admin/login, hash the password locally, RSA-OAEP encrypt the hash,
        then submit the login form with the encrypted value as luci_password.
        """
        try:
            form = self._discover_login_form()
            if form is None:
                return False

            login_headers = {
                **self._browser_headers(),
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": form.page_url,
                "Origin": self._origin_for_url(form.page_url),
                "Content-Type": "application/x-www-form-urlencoded",
            }
            challenge_response = self._absolute_request(
                "POST",
                urllib.parse.urljoin(form.page_url, "admin/login"),
                timeout=DEFAULT_PAGE_TIMEOUT,
                headers=login_headers,
                data=urllib.parse.urlencode({"username": self.username}),
                allow_redirects=False,
                silent=True,
            )
            if challenge_response is None or not challenge_response.ok:
                return False

            try:
                challenge = challenge_response.json()
            except (ValueError, json.JSONDecodeError):
                _LOGGER.debug("Nonce/RSA auth: admin/login did not return JSON")
                return False

            salt = challenge.get("salt")
            public_key_b64 = challenge.get("key")
            if not (salt and public_key_b64):
                _LOGGER.debug("Nonce/RSA auth: missing salt/key in login challenge")
                return False

            kdfiter = int(challenge.get("kdfiter") or 0)
            nonce = challenge.get("nonce")

            passhash = _sysauth_password_hash(self.password, salt, kdfiter)
            if nonce:
                passhash = _sysauth_password_hash(passhash, nonce, 0)
            else:
                pbkdf2_hash = _sysauth_password_hash(self.password, salt, 1000000)
                passhash = f"{passhash}:{pbkdf2_hash}"

            luci_password = _rsa_oaep_encrypt_b64(public_key_b64, passhash)

            post_data = {
                "_csrf": form.csrf,
                "zonename": self._local_zonename(),
                "timeclock": str(int(time.time())),
                "luci_language": form.language,
                "luci_username": self.username,
                "luci_password": luci_password,
            }
            post_headers = {
                **self._browser_headers(),
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": form.page_url,
                "Origin": self._origin_for_url(form.page_url),
            }

            response = self._absolute_request(
                "POST",
                form.action_url,
                timeout=DEFAULT_PAGE_TIMEOUT,
                headers=post_headers,
                data=urllib.parse.urlencode(post_data),
                allow_redirects=True,
                silent=False,
            )
            if response is None:
                return False

            if self._extract_session_auth_cookie(response):
                _LOGGER.debug("Nonce/RSA auth successful, got sysauth cookie")
                return True

            if self._login_confirmed_via_panel():
                _LOGGER.debug("Nonce/RSA auth confirmed by admin panel access")
                return True

            _LOGGER.debug(
                "Nonce/RSA auth: no sysauth cookie received, status=%s",
                response.status_code,
            )
            return False

        except requests.exceptions.ConnectionError as e:
            _LOGGER.debug("Connection error during nonce/RSA auth: %s", e)
        except requests.exceptions.Timeout as e:
            _LOGGER.debug("Timeout during nonce/RSA auth: %s", e)
        except Exception as e:
            _LOGGER.warning("Nonce/RSA auth error: %s", e, exc_info=True)
        return False

    def _authenticate_legacy(self) -> bool:
        """Legacy authentication method (plain password)."""
        data_url = f"{self.base_url}/cgi-bin/luci"
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Cookie": ""}
        body = f"luci_username={urllib.parse.quote(self.username)}&luci_password={urllib.parse.quote(self.password)}&luci_language=en"

        try:
            response = self._request(
                "POST",
                data_url,
                timeout=DEFAULT_POST_TIMEOUT,
                headers=headers,
                allow_redirects=False,
                silent=False,
                retries=1,
                reauth_on_403=False,
                data=body,
            )
            if response is None:
                # Keep legacy behavior available if shared request flow encounters
                # transport-specific issues on older router TLS stacks.
                session = self._get_session()
                response = session.post(
                    data_url,
                    timeout=DEFAULT_POST_TIMEOUT,
                    headers=headers,
                    data=body,
                    allow_redirects=False,
                )
                self._auth_reached_router = True
            if response and (response.ok or response.status_code == 302):
                if self._extract_session_auth_cookie(response):
                    return True
            _LOGGER.debug(
                "Legacy auth did not return sysauth cookie (status=%s)",
                response.status_code if response else "no-response",
            )
        except requests.exceptions.ConnectionError:
            _LOGGER.debug("Connection error during legacy auth")
        except requests.exceptions.Timeout:
            _LOGGER.debug("Timeout during legacy auth")
        except Exception as e:
            _LOGGER.debug("Legacy auth error: %s", e)
        return False

    def _authenticate_new(self) -> bool:
        """New authentication method with salt/token and SHA256 hashing (for 5G routers like P5)."""
        try:
            form = self._discover_login_form()
            if form is None:
                return False

            if not (form.salt and form.token):
                _LOGGER.debug("Could not extract salt/token from login page")
                return False

            # Compute hashed password
            luci_password = _compute_luci_password(self.password, form.salt, form.token)

            # POST login
            post_data = {
                "_csrf": form.csrf,
                "token": form.token,
                "salt": form.salt,
                "luci_username": self.username,
                "luci_password": luci_password,
                "luci_language": form.language,
                "zonename": self._local_zonename(),
                "timeclock": str(int(time.time())),
            }
            headers = self._browser_headers()
            post_headers = {
                **headers,
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": form.page_url,
                "Origin": self._origin_for_url(form.page_url),
            }

            response = self._absolute_request(
                "POST",
                form.action_url,
                timeout=DEFAULT_PAGE_TIMEOUT,
                headers=post_headers,
                data=urllib.parse.urlencode(post_data),
                allow_redirects=True,
                silent=False,
            )
            if response is None:
                return False

            if self._extract_session_auth_cookie(response):
                _LOGGER.debug("New auth successful, got sysauth cookie")
                return True

            if self._login_confirmed_via_panel():
                _LOGGER.debug("New auth confirmed by admin panel access")
                return True

            _LOGGER.debug("New auth: no sysauth cookie received, status=%s", response.status_code)
            return False

        except requests.exceptions.ConnectionError as e:
            _LOGGER.debug("Connection error during new auth: %s", e)
        except requests.exceptions.Timeout as e:
            _LOGGER.debug("Timeout during new auth: %s", e)
        except Exception as e:
            _LOGGER.warning("New auth error: %s", e, exc_info=True)
        return False

    def get_model(self) -> str:
        """Get the cudy router model displayed on login page."""

        try:
            form = self._discover_login_form()
            if form is None:
                _LOGGER.debug("Could not discover login page for model detection")
                return "default"

            device_model = _extract_model(form.html)

            _LOGGER.debug(
                "Login page model detection: device_model=%s",
                str(device_model),
            )

            if not (device_model):
                _LOGGER.debug("Could not extract device model from login page")
                return "default"

            return device_model

        except requests.exceptions.ConnectionError as e:
            _LOGGER.debug("Connection error during new auth: %s", e)
        except requests.exceptions.Timeout as e:
            _LOGGER.debug("Timeout during new auth: %s", e)
        except Exception as e:
            _LOGGER.warning("New auth error: %s", e, exc_info=True)
        return "default"

    def authenticate(self) -> bool:
        """Test if we can authenticate with the host. Tries newest method first, then falls back."""
        # Clear any existing session cookies
        if self._session:
            self._session.cookies.clear()
        self.auth_cookie = None
        self.last_auth_failure = None
        self._auth_reached_router = False
        self._auth_found_login_form = False
        self.certificate_mismatch = False

        if self._authenticate_any():
            return True

        if self.certificate_mismatch:
            self.last_auth_failure = AUTH_FAILURE_CERTIFICATE
        elif not self._auth_reached_router:
            self.last_auth_failure = AUTH_FAILURE_UNREACHABLE
        elif not self._auth_found_login_form:
            self.last_auth_failure = AUTH_FAILURE_NO_LOGIN_FORM
        else:
            self.last_auth_failure = AUTH_FAILURE_REJECTED
        _LOGGER.debug("Authentication failed: %s", self.last_auth_failure)
        return False

    def _authenticate_any(self) -> bool:
        """Try each supported login method, newest first."""
        # Try nonce+RSA-OAEP auth first (newer LuCI firmware, e.g. WR3000S 2.5.30+)
        if self._authenticate_nonce_rsa():
            return True

        # Try salt/token auth (for 5G routers like Cudy P5)
        if self._authenticate_new():
            return True

        # Retry new auth after short delay (token rotation / session weirdness)
        time.sleep(0.4)
        if self._authenticate_new():
            return True

        # Fall back to legacy authentication
        _LOGGER.debug("New auth failed, trying legacy auth")
        return self._authenticate_legacy()

    def get(self, url: str, silent: bool = False) -> str:
        """Retrieves data from the given URL using an authenticated session.

        Args:
            url: The URL path to fetch (relative to /cgi-bin/luci/)
            silent: If True, don't log errors for failed requests (for optional endpoints)
        """

        response = self._luci_get(
            url,
            timeout=DEFAULT_GET_TIMEOUT,
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Referer": f"{self.base_url}/cgi-bin/luci/admin",
            },
            silent=silent,
        )
        if response and response.ok:
            return response.text
        if not silent:
            status = response.status_code if response else "no-response"
            _LOGGER.debug("Failed to retrieve data from %s (status=%s)", url, status)
        return ""

    def debug_get(self, path: str) -> dict[str, Any]:
        """Fetch a LuCI path and return transport details for diagnostics."""
        response = self._luci_get(
            path,
            timeout=DEFAULT_PAGE_TIMEOUT,
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Referer": f"{self.base_url}/cgi-bin/luci/admin",
            },
            silent=True,
        )
        if response is None:
            return {
                "path": path,
                "status_code": None,
                "ok": False,
                "url": self._luci_url(path),
                "text": "",
            }

        return {
            "path": path,
            "status_code": response.status_code,
            "ok": bool(response.ok),
            "url": getattr(response, "url", self._luci_url(path)),
            "text": response.text or "",
        }

    def _resolve_luci_form_action(self, action: str | None, fallback_path: str) -> str:
        """Resolve a form action to a LuCI-relative path."""
        if not action or action == "#":
            return fallback_path
        return self._resolve_luci_request_path(action, fallback_path)

    def _resolve_luci_request_path(self, path_or_url: str | None, fallback_path: str) -> str:
        """Resolve a LuCI request path from a relative path, absolute path, or full URL."""
        if not path_or_url:
            return fallback_path

        candidate = path_or_url
        if candidate.startswith(self.base_url):
            candidate = candidate[len(self.base_url) :]

        parsed = urllib.parse.urlsplit(candidate)
        raw_path = parsed.path or candidate

        if "/cgi-bin/luci/" in raw_path:
            resolved_path = raw_path.split("/cgi-bin/luci/", 1)[-1]
        elif raw_path.startswith("/"):
            resolved_path = raw_path.lstrip("/")
        else:
            resolved_path = raw_path

        if parsed.query:
            return f"{resolved_path}?{parsed.query}"
        return resolved_path

    def _find_device_row(self, html: str, mac_address: str):
        """Locate the connected-device table row for a MAC address."""
        soup = BeautifulSoup(html, "html.parser")
        normalized_mac = mac_address.lower().replace("-", ":")
        for row in soup.select("tbody tr[id^='cbi-table-']"):
            row_text = row.get_text(" ", strip=True).lower()
            if normalized_mac in row_text:
                return row
        return None

    def _device_feature_value(self, html: str, mac_address: str, feature: str) -> str | None:
        """Read the current 0/1 feature value for a device from a devices page."""
        row = self._find_device_row(html, mac_address)
        if row is None:
            return None

        field_input = row.find(
            "input",
            attrs={"name": re.compile(rf"^cbid\.table\.\d+\.{feature}$")},
        )
        if field_input is None:
            return None
        return field_input.get("value")

    def _extract_form_payload(
        self,
        html: str,
        fallback_path: str,
        *,
        submit_hint: str = "save",
    ) -> tuple[str, dict[str, Any]]:
        """Extract the active form action and current field payload from a page."""
        soup = BeautifulSoup(html, "html.parser")
        form = soup.find("form")
        if form is None:
            raise RuntimeError(f"No form found on {fallback_path}")

        action_path = self._resolve_luci_form_action(form.get("action"), fallback_path)
        payload: dict[str, Any] = {}

        for field in form.find_all("input"):
            name = field.get("name")
            if not name:
                continue

            field_type = (field.get("type") or "text").lower()
            if field_type in {"submit", "button", "image", "file"}:
                continue

            value = field.get("value", "")
            if field_type in {"checkbox", "radio"}:
                if field.has_attr("checked"):
                    payload.setdefault(name, []).append(value)
                continue

            payload[name] = value

        for field in form.find_all("select"):
            name = field.get("name")
            if not name:
                continue

            selected_values = [
                option.get("value", "")
                for option in field.find_all("option")
                if option.has_attr("selected")
            ]
            if not selected_values:
                first_option = field.find("option")
                selected_values = [first_option.get("value", "")] if first_option else [""]

            payload[name] = selected_values if field.has_attr("multiple") else selected_values[0]

        for field in form.find_all("textarea"):
            name = field.get("name")
            if not name:
                continue
            payload[name] = field.text or ""

        submit_field_name = None
        submit_field_value = None
        hint = submit_hint.lower()

        for field in form.find_all(["button", "input"]):
            field_type = (field.get("type") or "").lower()
            if field_type and field_type not in {"submit", "button"}:
                continue

            text_value = " ".join(field.stripped_strings) or field.get("value", "")
            name = field.get("name")
            value = field.get("value", "")
            if not name:
                continue

            lowered = (text_value or value or name).lower()
            if name == "cbi.apply" or hint in lowered:
                submit_field_name = name
                submit_field_value = value
                break

        if submit_field_name:
            payload[submit_field_name] = submit_field_value

        return action_path, payload

    def _extract_apply_workflow(self, html: str) -> tuple[str, str, str] | None:
        """Extract follow-up apply endpoints from a LuCI AJAX response."""
        restart_match = re.search(
            r"""\$\.post\(\s*['"]([^'"]*servicectl/restart/[^'"]+)['"]\s*,\s*\{\s*token:\s*['"]([^'"]+)['"]\s*\}""",
            html,
        )
        if restart_match is None:
            return None

        status_match = re.search(
            r"""\$\.get\(\s*['"]([^'"]*servicectl/status[^'"]*)['"]""",
            html,
        )
        restart_path = self._resolve_luci_form_action(restart_match.group(1), restart_match.group(1))
        status_path = self._resolve_luci_form_action(
            status_match.group(1) if status_match else "admin/servicectl/status",
            "admin/servicectl/status",
        )
        return restart_path, restart_match.group(2), status_path

    def _run_apply_workflow(
        self,
        html: str,
        *,
        headers: dict[str, str],
    ) -> tuple[bool, str]:
        """Execute any follow-up apply workflow embedded in the response HTML."""
        workflow = self._extract_apply_workflow(html)
        if workflow is None:
            return True, html[:220]

        restart_path, token, status_path = workflow
        restart_resp = self._luci_post(
            restart_path,
            timeout=DEFAULT_POST_TIMEOUT,
            headers={
                **headers,
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": self.base_url,
            },
            data=urllib.parse.urlencode({"token": token}),
            silent=True,
        )
        if not restart_resp:
            return False, f"Failed to trigger apply action on {restart_path}"

        deadline = time.monotonic() + DEFAULT_POST_TIMEOUT
        last_status = restart_resp.text.strip()
        while time.monotonic() < deadline:
            status_resp = self._luci_get(
                status_path,
                timeout=DEFAULT_PAGE_TIMEOUT,
                headers=headers,
                silent=True,
            )
            if status_resp:
                last_status = status_resp.text.strip()
                if last_status == "finish":
                    return True, "Configuration applied."
            time.sleep(1)

        status_display = last_status or "pending"
        return False, f"Timed out waiting for apply completion on {status_path} ({status_display})"

    def _submit_form(
        self,
        fetch_path: str,
        overrides: dict[str, Any],
        *,
        submit_hint: str = "save",
        referer: str | None = None,
        payload_transform: Callable[[str, dict[str, Any]], tuple[int, str] | None] | None = None,
    ) -> tuple[int, str]:
        """Submit a router form using its current values plus targeted overrides.

        ``payload_transform`` receives the fetched page HTML and the payload after
        overrides, and may edit the payload in place. Returning a result tuple
        stops before submitting and returns it unchanged.
        """
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Referer": referer or f"{self.base_url}/cgi-bin/luci/admin",
        }

        resp = self._luci_get(fetch_path, timeout=DEFAULT_PAGE_TIMEOUT, headers=headers)
        if not resp:
            return 0, f"Failed to load page {fetch_path}"

        action_path, payload = self._extract_form_payload(
            resp.text,
            fetch_path,
            submit_hint=submit_hint,
        )
        if "timeclock" in payload:
            payload["timeclock"] = str(int(time.time()))
        payload.update(overrides)
        if payload_transform is not None:
            early_result = payload_transform(resp.text, payload)
            if early_result is not None:
                return early_result

        post_resp = self._luci_post(
            action_path,
            timeout=DEFAULT_POST_TIMEOUT,
            headers={
                **headers,
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": self.base_url,
            },
            data=urllib.parse.urlencode(payload, doseq=True),
        )
        if not post_resp:
            return 0, f"Failed to submit form on {action_path}"

        # Some firmware (WR3000 V1.0, 2.5.41) only saves the form on POST and redirects to
        # the page that applies it. A browser loads that page by itself, so do the same.
        final_resp = post_resp
        for _ in range(MAX_FORM_REDIRECTS):
            if final_resp.status_code not in (301, 302, 303):
                break
            location = (getattr(final_resp, "headers", None) or {}).get("Location", "") or ""
            step = location.split("/cgi-bin/luci/", 1)[1] if "/cgi-bin/luci/" in location else ""
            if not step:
                break
            _LOGGER.debug("Form %s redirected to its apply step", _safe_request_target(self._luci_url(action_path)))
            final_resp = self._luci_get(step, timeout=DEFAULT_POST_TIMEOUT, headers=headers)
            if not final_resp:
                return 0, f"Saved {action_path}, but failed to load the apply step"

        apply_ok, message = self._run_apply_workflow(final_resp.text, headers=headers)
        if not apply_ok:
            return 0, message[:220]

        return final_resp.status_code, message[:220]

    def _post_action_on_page(
        self,
        page: str,
        button_text_substring: str,
        extra_fields: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        """Fetch a page, find a button by text/value substring and POST the action.

        Returns (status_code, head_of_response).
        """
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Referer": f"{self.base_url}/cgi-bin/luci/admin",
        }

        code = 0
        try:
            resp = self._luci_get(page, timeout=DEFAULT_PAGE_TIMEOUT, headers=headers)
            if not resp:
                return 0, f"Failed to load page {page}"
            html = resp.text
            code = resp.status_code

            token = _extract_hidden(html, "token")
            if not token:
                raise RuntimeError("No token on page %s (HTTP %s)" % (page, code))

            # Find a button/input with a name/value we can submit
            # Try <button ... name="..." value="...">text</button>
            m = re.search(
                r'<button[^>]*name="([^\"]+)"[^>]*value="([^\"]*)"[^>]*>([^<]*)</button>',
                html,
            )
            name = None
            value = None
            if m:
                # if the button text or value matches substring, use it
                if (
                    button_text_substring.lower() in (m.group(2) or "").lower()
                    or button_text_substring.lower() in (m.group(3) or "").lower()
                ):
                    name, value = m.group(1), m.group(2)

            # Fallback: look for input type=submit
            if not name:
                m2 = re.search(
                    r'<input[^>]*type="submit"[^>]*name="([^\"]+)"[^>]*value="([^\"]*)"',
                    html,
                )
                if m2 and button_text_substring.lower() in (m2.group(2) or "").lower():
                    name, value = m2.group(1), m2.group(2)

            if not name:
                raise RuntimeError("Could not find action button containing '%s' on %s" % (button_text_substring, page))

            post_fields = {
                "token": token,
                "timeclock": "0",
                "cbi.submit": "1",
                name: value,
            }
            if extra_fields:
                post_fields.update(extra_fields)

            r = self._luci_post(
                page,
                timeout=DEFAULT_POST_TIMEOUT,
                headers={
                    **headers,
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": self.base_url,
                },
                data=urllib.parse.urlencode(post_fields),
            )
            if not r:
                return 0, f"Failed to post action on {page}"
            return r.status_code, r.text[:220]
        except Exception as e:
            _LOGGER.error("Action on %s failed: %s", page, e)
            return code or 0, str(e)[:220]

    def reboot_router(self) -> tuple[int, str]:
        """Trigger router reboot via the LuCI reboot action.

        Cudy's system page does not use the usual token-bearing CBI form for
        this action.  Its browser UI sends an empty multipart POST to the
        ``/reboot/reboot`` action, which redirects to the reboot page and then
        exposes its ``/apply`` progress endpoint.  The action returns either
        that redirect or the reboot page itself, depending on the router's
        HTTP client handling. Posting the generic CBI
        fields instead is accepted by some firmware versions but does not
        actually restart the router.
        """
        action = "admin/system/reboot/reboot"
        reboot_page = "admin/system/reboot"
        apply_page = "admin/system/reboot/apply"
        boundary = "----CudyRouterRebootBoundary"
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Referer": f"{self.base_url}/cgi-bin/luci/admin/panel",
            "Origin": self.base_url,
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        }

        try:
            r = self._luci_post(
                action,
                timeout=DEFAULT_POST_TIMEOUT,
                headers=headers,
                # Match the empty FormData body emitted by Cudy's own UI.
                data=f"--{boundary}--\r\n".encode(),
            )
            if not r:
                return 0, "Failed to submit reboot request"
            if r.status_code not in (200, 302):
                return 0, f"The router rejected the reboot request (HTTP {r.status_code})"

            if r.status_code == 302:
                location = r.headers.get("Location", "")
                expected_location = f"/cgi-bin/luci/{reboot_page}"
                if urllib.parse.urlsplit(location).path != expected_location:
                    return 0, "Unexpected redirect after the reboot request"

            # These requests mirror the router UI and let it start the reboot
            # workflow. Some firmware returns the reboot page directly (200)
            # instead of issuing the browser's redirect (302), but still
            # requires the apply request. It can go offline during either one.
            self._luci_get(reboot_page, timeout=DEFAULT_PAGE_TIMEOUT, headers=headers, silent=True)
            self._luci_get(apply_page, timeout=DEFAULT_PAGE_TIMEOUT, headers=headers, silent=True)
            _LOGGER.info("Router reboot initiated")
            return 200, "Router reboot initiated"
        except Exception as e:
            _LOGGER.error("Reboot failed: %s", e)
            return 0, str(e)[:220]

    def restart_5g_connection(self) -> tuple[int, str]:
        """Restart the 5G modem connection by triggering Modem Reset.

        Note: On Cudy P5, this is a modem factory reset which restarts the
        cellular connection.
        """
        # The reset page is at /admin/network/gcom/reset
        # Button name="cbid.reset.1.reset" value="Modem Reset"
        page = "admin/network/gcom/reset"
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Referer": f"{self.base_url}/cgi-bin/luci/admin/network/gcom/status",
        }

        try:
            resp = self._luci_get(page, timeout=DEFAULT_PAGE_TIMEOUT, headers=headers)
            if not resp:
                return 0, "Failed to load reset page"
            html = resp.text
            token = _extract_hidden(html, "token")
            if not token:
                return 0, "No token on reset page"

            post_fields = {
                "token": token,
                "timeclock": "0",
                "cbi.submit": "1",
                "cbid.reset.1.reset": "Modem Reset",
            }
            r = self._luci_post(
                page,
                timeout=DEFAULT_POST_TIMEOUT,
                headers={
                    **headers,
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": self.base_url,
                },
                data=urllib.parse.urlencode(post_fields),
            )
            if not r:
                return 0, "Failed to submit modem reset request"
            return r.status_code, r.text[:220]
        except Exception as e:
            _LOGGER.error("Restart 5G failed: %s", e)
            return 0, str(e)[:220]

    def switch_5g_band(self, band_value: str) -> tuple[int, str]:
        """Map the legacy service to the firmware's network-mode selector."""
        mapping = {
            "auto": "all",
            "5g-only": "5g",
            "lte-only": "lte",
            "5g-nsa": "5gnsa_lte",
            "5gnsa": "5gnsa_lte",
        }
        return self.set_cellular_setting("network_mode", mapping.get(band_value, band_value))

    def set_cellular_setting(self, key: str, value: str | bool) -> tuple[int, str]:
        """Set a cellular/APN configuration value."""
        field_map: dict[str, tuple[str, Any]] = {
            "enabled": ("cbid.network.4g.disabled", lambda enabled: "0" if enabled else "1"),
            "data_roaming": ("cbid.network.4g.roaming", lambda enabled: "1" if enabled else "0"),
            "sim_slot": ("cbid.network.4g.simslot", str),
            "network_mode": ("cbid.network.4g.service", str),
            "network_search": ("cbid.network.4g.search", str),
            "pdp_type": ("cbid.network.4g.pdptype", str),
            "apn_profile": ("cbid.network.4g.isp", str),
        }
        if key not in field_map:
            return 0, f"Unsupported cellular setting: {key}"

        field_name, serializer = field_map[key]
        return self._submit_form(
            "admin/network/gcom/config/apn",
            {field_name: serializer(value)},
            referer=f"{self.base_url}/cgi-bin/luci/admin/network/gcom/config",
        )

    def set_cellular_band(self, group: str, band: str, enabled: bool) -> tuple[int, str]:
        """Allow or block one LTE or 5G band, leaving every other band as it is."""
        return self.update_cellular_bands(changes={group: {band: enabled}})

    def update_cellular_bands(
        self,
        *,
        selections: Mapping[str, Iterable[str]] | None = None,
        changes: Mapping[str, Mapping[str, bool]] | None = None,
    ) -> tuple[int, str]:
        """Change the allowed LTE and 5G bands with a single Save & Apply.

        ``selections`` replaces a group's allowed bands outright; ``changes`` then
        turns individual bands on or off. Groups are ``lte_bands`` and
        ``nr5g_bands``; bands may be written as ``8``, ``B8`` or ``n78``. Each
        group must keep at least one band. Applying restarts the modem, so the
        call returns early without submitting when nothing would change.
        """
        selections = dict(selections or {})
        changes = dict(changes or {})
        for group in (*selections, *changes):
            if group not in CELLULAR_BAND_FIELDS:
                return 0, f"Unknown band group: {group}"
        if not selections and not changes:
            return 0, "No band changes requested"

        def transform(html: str, payload: dict[str, Any]) -> tuple[int, str] | None:
            groups = parse_cellular_band_groups(html)
            changed = False
            for group, field_name in CELLULAR_BAND_FIELDS.items():
                if group not in selections and group not in changes:
                    continue
                label = _band_group_label(group)
                offered = groups.get(group)
                if offered is None:
                    return 0, f"This router does not offer {label} band selection"
                available = offered["available"]
                current = set(offered["selected"])

                wanted = set(current)
                if group in selections:
                    wanted = {_normalize_band(band) for band in selections[group]}
                for band, enabled in changes.get(group, {}).items():
                    normalized = _normalize_band(band)
                    if enabled:
                        wanted.add(normalized)
                    else:
                        wanted.discard(normalized)

                unknown = sorted(wanted - set(available), key=_band_sort_key)
                if unknown:
                    return 0, f"{label} band(s) not offered by this router: {', '.join(unknown)}"
                if not wanted:
                    return 0, f"At least one {label} band must stay allowed"

                payload[field_name] = [band for band in available if band in wanted]
                changed = changed or wanted != current

            if not changed:
                return 200, "Bands already set; nothing to apply."
            # Band lists only take effect while band selection is switched on.
            payload[CELLULAR_BAND_SELECTION_FIELD] = "1"
            return None

        with self._cellular_band_lock:
            return self._submit_form(
                "admin/network/gcom/config/apn",
                {},
                referer=f"{self.base_url}/cgi-bin/luci/admin/network/gcom/config",
                payload_transform=transform,
            )

    def set_vpn_setting(self, key: str, value: str | bool) -> tuple[int, str]:
        """Set a VPN configuration value."""
        field_map: dict[str, tuple[str, Any]] = {
            "enabled": ("cbid.vpn.config.enabled", lambda enabled: "1" if enabled else "0"),
            "protocol": ("cbid.vpn.config._proto", str),
            "default_rule": ("cbid.vpn.config.filter", str),
            "client_access": ("cbid.vpn.config.access", str),
            "site_to_site": ("cbid.vpn.config.s2s", lambda enabled: "1" if enabled else "0"),
            "vpn_policy": ("cbid.vpn.config.policy", str),
        }
        if key not in field_map:
            return 0, f"Unsupported VPN setting: {key}"

        field_name, serializer = field_map[key]
        return self._submit_form(
            "admin/network/vpn/config",
            {field_name: serializer(value)},
            referer=f"{self.base_url}/cgi-bin/luci/admin/network/vpn/config",
        )

    def set_auto_update_setting(self, key: str, value: str | bool) -> tuple[int, str]:
        """Set an auto-update configuration value."""
        field_serializers: dict[str, Any] = {
            "auto_update": lambda enabled: "1" if enabled else "0",
            "update_time": str,
        }
        if key not in field_serializers:
            return 0, f"Unsupported auto-update setting: {key}"

        fetch_path = "admin/system/autoupgrade"
        referer = f"{self.base_url}/cgi-bin/luci/admin/system/autoupgrade"
        resolved_field_names = {
            "auto_update": "cbid.upgrade.1.auto_upgrade",
            "update_time": "cbid.upgrade.1.upgrade_time",
        }
        for candidate_path, candidate_referer in (
            ("admin/system/autoupgrade", f"{self.base_url}/cgi-bin/luci/admin/system/autoupgrade"),
            ("admin/setup", f"{self.base_url}/cgi-bin/luci/admin/setup"),
        ):
            html = self.get(candidate_path, True)
            if not html:
                continue

            candidate_field_names = {
                "auto_update": _find_form_field_name_by_suffix(
                    html,
                    "auto_upgrade",
                    tag_names=("input",),
                ),
                "update_time": _find_form_field_name_by_suffix(
                    html,
                    "upgrade_time",
                    tag_names=("select", "input"),
                ),
            }
            if any(candidate_field_names.values()):
                fetch_path = candidate_path
                referer = candidate_referer
                resolved_field_names.update(
                    {field_key: field_name for field_key, field_name in candidate_field_names.items() if field_name}
                )
                break

        field_name = resolved_field_names[key]
        serializer = field_serializers[key]
        return self._submit_form(
            fetch_path,
            {field_name: serializer(value)},
            referer=referer,
        )

    def check_firmware_update(self, max_age_seconds: float = FIRMWARE_CHECK_INTERVAL_SECONDS) -> str:
        """Return the firmware page after an online update check, at most once per max_age_seconds.

        Runs the same steps as the router's "Check for update" button: post the check, wait for
        "checkdone", then load the page again so it carries the latest-version line. The check only
        asks Cudy's server; it never installs anything. Between checks the cached page is returned.
        """
        now = time.monotonic()
        if self._firmware_check_html is not None and now - self._firmware_checked_at < max_age_seconds:
            return self._firmware_check_html
        # Record the attempt first, so a failing check waits for the next interval too.
        self._firmware_checked_at = now
        html = self._run_firmware_check()
        if html:
            self._firmware_check_html = html
        return self._firmware_check_html or ""

    def _run_firmware_check(self) -> str:
        """Run one online firmware check; return the refreshed page or "" on failure."""
        for page_path in ("admin/system/autoupgrade", "admin/setup"):
            page = self.get(page_path, True)
            check = _FIRMWARE_CHECK_POST_RE.search(page or "")
            if not check:
                continue
            check_path = check.group("path").split("/cgi-bin/luci/", 1)[-1]
            status_match = _FIRMWARE_CHECK_STATUS_RE.search(page)
            reload_match = _FIRMWARE_CHECK_RELOAD_RE.search(page)
            status_path = (
                status_match.group("path").split("/cgi-bin/luci/", 1)[-1]
                if status_match
                else f"{check_path.rsplit('/', 1)[0]}/checkstatus/000000000000"
            )
            reload_path = (
                f"{reload_match.group('path').split('/cgi-bin/luci/', 1)[-1]}?{reload_match.group('query')}"
                if reload_match
                else f"{page_path}?updatecheck=&nomodal="
            )
            referer = f"{self.base_url}/cgi-bin/luci/{page_path}"
            response = self._luci_post(
                check_path,
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Referer": referer,
                    "Origin": self.base_url,
                    "Content-Type": "application/x-www-form-urlencoded",
                    "X-Requested-With": "XMLHttpRequest",
                },
                data=urllib.parse.urlencode({"token": check.group("token")}),
                silent=True,
            )
            if response is None or not response.ok:
                _LOGGER.debug("Firmware update check was refused by the router")
                return ""
            for _ in range(FIRMWARE_CHECK_POLLS):
                time.sleep(FIRMWARE_CHECK_POLL_SECONDS)
                status = (self.get(status_path, True) or "").strip()
                if status == "checkdone":
                    return self.get(reload_path, True)
                if status == "timeout":
                    _LOGGER.debug("Router could not reach Cudy's update server")
                    return ""
            _LOGGER.debug("Firmware update check did not finish in time")
            return ""
        return ""

    def set_wisp_setting(self, key: str, value: str | bool) -> tuple[int, str]:
        """Set a WISP configuration value."""
        if key != "enabled":
            return 0, f"Unsupported WISP setting: {key}"

        for fetch_path in (
            "admin/network/wireless/wds/config/nomodal/wisp",
            "admin/network/wireless/wds/config?nomodal=&mode=wisp",
        ):
            html = self.get(fetch_path, True)
            if not html:
                continue

            field_name = _find_state_form_field_name_by_suffix(
                html,
                "enabled",
                tag_names=("input",),
            )
            if not field_name:
                continue

            return self._submit_form(
                fetch_path,
                {field_name: "1" if value else "0"},
                referer=f"{self.base_url}/cgi-bin/luci/admin/network/wireless/wds",
            )

        return 0, "WISP enabled field not found"

    def _wireless_setting_context(self) -> tuple[bool, str]:
        """Return the active smart-connect state and writable form path."""
        combo_html = self.get("admin/network/wireless/config/combo", True)
        smart_connect = _extract_hidden(combo_html, "cbid.wireless.smart.connect") == "1"
        page = "admin/network/wireless/config/combine" if smart_connect else "admin/network/wireless/config/uncombine"
        return smart_connect, page

    def set_smart_connect(self, enabled: bool) -> tuple[int, str]:
        """Enable or disable smart connect."""
        fetch_path = "admin/network/wireless/config/combine" if enabled else "admin/network/wireless/config/uncombine"
        return self._submit_form(
            fetch_path,
            {"cbid.wireless.smart.connect": "1" if enabled else "0"},
            referer=f"{self.base_url}/cgi-bin/luci/admin/network/wireless/config",
        )

    def set_wireless_setting(self, key: str, value: str | bool) -> tuple[int, str]:
        """Set a wireless configuration value."""
        smart_connect, fetch_path = self._wireless_setting_context()

        if smart_connect:
            prefix_2g = "cbid.wireless.wlan.wlan00"
            prefix_5g = "cbid.wireless.wlan.wlan10"
            shared_prefix = "cbid.wireless.wlan"
        else:
            prefix_2g = "cbid.wireless.wlan00"
            prefix_5g = "cbid.wireless.wlan10"
            shared_prefix = None

        bool_to_disabled = lambda enabled: "0" if enabled else "1"
        bool_to_flag = lambda enabled: "1" if enabled else "0"

        mapping: dict[str, dict[str, Any]] = {
            "wifi_2g_enabled": {
                "fields": [f"{shared_prefix}.disabled"] if shared_prefix else [f"{prefix_2g}.disabled"],
                "serializer": bool_to_disabled,
            },
            "wifi_5g_enabled": {
                "fields": [f"{shared_prefix}.disabled"] if shared_prefix else [f"{prefix_5g}.disabled"],
                "serializer": bool_to_disabled,
            },
            "wifi_2g_hidden": {
                "fields": [f"{shared_prefix}.hidden"] if shared_prefix else [f"{prefix_2g}.hidden"],
                "serializer": bool_to_flag,
            },
            "wifi_5g_hidden": {
                "fields": [f"{shared_prefix}.hidden"] if shared_prefix else [f"{prefix_5g}.hidden"],
                "serializer": bool_to_flag,
            },
            "wifi_2g_isolate": {
                "fields": [f"{shared_prefix}.isolate"] if shared_prefix else [f"{prefix_2g}.isolate"],
                "serializer": bool_to_flag,
            },
            "wifi_5g_isolate": {
                "fields": [f"{shared_prefix}.isolate"] if shared_prefix else [f"{prefix_5g}.isolate"],
                "serializer": bool_to_flag,
            },
            "wifi_2g_mode": {"fields": [f"{prefix_2g}.hwmode"], "serializer": str},
            "wifi_2g_channel_width": {"fields": [f"{prefix_2g}.htbw"], "serializer": str},
            "wifi_2g_channel": {"fields": [f"{prefix_2g}.channel"], "serializer": str},
            "wifi_2g_tx_power": {"fields": [f"{prefix_2g}.txpower"], "serializer": str},
            "wifi_5g_mode": {"fields": [f"{prefix_5g}.hwmode"], "serializer": str},
            "wifi_5g_channel_width": {
                "fields": [
                    f"{prefix_5g}.htbw1",
                    f"{prefix_5g}.htbw2",
                    f"{prefix_5g}.htbw3",
                ],
                "serializer": str,
            },
            "wifi_5g_channel": {
                "fields": [
                    f"{prefix_5g}.channel",
                    f"{prefix_5g}.channel2",
                    f"{prefix_5g}.channel3",
                    f"{prefix_5g}.channel4",
                ],
                "serializer": str,
            },
            "wifi_5g_tx_power": {"fields": [f"{prefix_5g}.txpower"], "serializer": str},
        }

        if key not in mapping:
            return 0, f"Unsupported wireless setting: {key}"

        serializer = mapping[key]["serializer"]
        serialized = serializer(value)
        overrides = {
            field_name: serialized
            for field_name in mapping[key]["fields"]
            if field_name is not None
        }
        return self._submit_form(
            fetch_path,
            overrides,
            referer=f"{self.base_url}/cgi-bin/luci/admin/network/wireless/config",
        )

    def set_device_access(self, device: dict[str, Any], feature: str, enabled: bool) -> tuple[int, str]:
        """Toggle per-device internet, DNS filter, or VPN access."""
        if feature not in {"internet", "dnsfilter", "vpn"}:
            return 0, f"Unsupported device feature: {feature}"

        mac_address = device.get("mac")
        if not mac_address:
            return 0, "Device MAC address is required"

        page_path = "admin/network/devices/devlist?detail=1"
        page_html = self.get(page_path, True)
        if not page_html:
            return 0, "Unable to load device list"

        soup = BeautifulSoup(page_html, "html.parser")
        token_input = soup.find("input", attrs={"name": "token"})
        if token_input is None:
            return 0, "Missing device-list token"

        matching_row = self._find_device_row(page_html, mac_address)
        if matching_row is None:
            return 0, f"Device row not found for {mac_address}"

        form = soup.find("form")
        action_path = self._resolve_luci_form_action(
            form.get("action") if form is not None else None,
            page_path,
        )
        field_input = matching_row.find(
            "input",
            attrs={"name": re.compile(rf"^cbid\.table\.\d+\.{feature}$")},
        )
        toggle_flag = matching_row.find(
            "input",
            attrs={"name": re.compile(rf"^cbi\.cbe\.table\.\d+\.{feature}$")},
        )
        toggle_button = matching_row.find(
            attrs={"onclick": re.compile(rf"/network/devices/{feature}\b")},
        )

        if field_input is None or toggle_flag is None:
            return 0, f"Toggle metadata not found for {feature}"

        current_value = field_input.get("value")
        desired_value = "1" if enabled else "0"
        if current_value == desired_value:
            return 200, "No change required"

        request_paths: list[str] = []
        if toggle_button is not None:
            onclick = toggle_button.get("onclick", "")
            match = re.search(r"""['"]([^'"]*/cgi-bin/luci/[^'"]+)['"]""", onclick)
            if match is not None:
                request_paths.append(
                    self._resolve_luci_request_path(match.group(1), action_path)
                )

        request_paths.append(action_path)

        unique_paths: list[str] = []
        for path in request_paths:
            if path and path not in unique_paths:
                unique_paths.append(path)

        headers = {
            "User-Agent": "Mozilla/5.0",
            "Referer": f"{self.base_url}/cgi-bin/luci/admin/network/devices/devlist",
            "Origin": self.base_url,
            "X-Requested-With": "XMLHttpRequest",
        }
        form_data = {
            "token": (None, token_input.get("value", "")),
            "cbi.submit": (None, "1"),
            "cbi.toggle": (None, "1"),
            toggle_flag.get("name", ""): (None, "1"),
            field_input.get("name", ""): (None, desired_value),
        }

        last_message = f"Failed to toggle device {feature}"
        for request_path in unique_paths:
            resp = self._luci_post(
                request_path,
                timeout=DEFAULT_POST_TIMEOUT,
                headers=headers,
                files=form_data,
            )
            if not resp:
                last_message = f"Failed to toggle device {feature} via {request_path}"
                continue

            verified_value = self._device_feature_value(resp.text, mac_address, feature)
            if verified_value is None:
                refreshed_html = self.get(page_path, True)
                if refreshed_html:
                    verified_value = self._device_feature_value(
                        refreshed_html,
                        mac_address,
                        feature,
                    )

            if verified_value == desired_value:
                # The router stages the change until its Apply step runs (it shows as an
                # "Apply" prompt in the web UI); without it the routing/filtering is unchanged.
                apply_ok, apply_message = self._run_apply_workflow(resp.text, headers=headers)
                if not apply_ok:
                    return 0, apply_message[:220]
                return resp.status_code, apply_message[:220]

            if verified_value is None:
                last_message = (
                    f"Unable to confirm device {feature} state after posting to {request_path}"
                )
            else:
                last_message = (
                    f"Device {feature} remained {verified_value} after posting to {request_path}"
                )

        return 0, last_message

    def send_sms(self, phone_number: str, message: str) -> tuple[int, str]:
        """Send an SMS via the router's LuCI web interface.

        Most firmware sends the message when the form is posted. Some, such as
        the LT450 on 1.15.x, only store it in the Outbox on that POST and send it
        with a follow-up GET to ``sendsms`` (the browser follows a redirect to
        it). That follow-up is only made when the router shows it uses this
        two-step flow, so firmware that already sends on POST never gets a
        second, duplicate send.

        Args:
            phone_number: The destination phone number (e.g. +441234567890)
            message: The SMS text content (max ~70 chars for single SMS)

        Returns:
            Tuple of (HTTP status code, response snippet or error message)
        """
        page = "admin/network/gcom/sms/smsnew"
        page_with_query = f"{page}?nomodal=&iface=4g"
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Referer": f"{self.base_url}/cgi-bin/luci/admin/network/gcom/sms",
        }

        try:
            # GET the form page to obtain token
            resp = self._luci_get(page_with_query, timeout=DEFAULT_PAGE_TIMEOUT, headers=headers)
            if not resp:
                return 0, "Failed to load SMS page"
            html = resp.text
            token = _extract_hidden(html, "token")
            if not token:
                _LOGGER.error("SMS send: no token found on smsnew page")
                return 0, "No token on SMS page"

            # Use the form's own timeclock value (the browser sends it empty on
            # firmware that has it); keep the historical "0" when it is absent.
            timeclock = _extract_hidden(html, "timeclock") if 'name="timeclock"' in html else "0"

            # POST the SMS
            # Form fields from router:
            #   name="cbid.smsnew.1.phone"   -> phone number
            #   name="cbid.smsnew.1.content" -> message text
            #   name="cbid.smsnew.1.send"    -> submit button value="Send"
            post_fields = {
                "token": token,
                "timeclock": timeclock,
                "cbi.submit": "1",
                "cbid.smsnew.1.phone": phone_number,
                "cbid.smsnew.1.content": message,
                "cbid.smsnew.1.send": "Send",
            }
            post_headers = {**headers, "Origin": self.base_url}
            if _sms_form_is_multipart(html):
                # Let requests build the multipart body and boundary header.
                r = self._luci_post(
                    page_with_query,
                    timeout=DEFAULT_POST_TIMEOUT,
                    headers=post_headers,
                    files={key: (None, value) for key, value in post_fields.items()},
                )
            else:
                r = self._luci_post(
                    page_with_query,
                    timeout=DEFAULT_POST_TIMEOUT,
                    headers={
                        **post_headers,
                        "Content-Type": "application/x-www-form-urlencoded",
                    },
                    data=urllib.parse.urlencode(post_fields),
                )
            if not r:
                return 0, "Failed to submit SMS request"
            _LOGGER.debug("SMS send response: %s", r.status_code)

            location = (getattr(r, "headers", None) or {}).get("Location", "") or ""
            follow_up = _sms_send_follow_up_path(location)
            if follow_up is None and _SMS_SEND_PATH in (r.text or ""):
                # The POST response sends via script rather than a redirect:
                # build the same request the web UI makes.
                follow_up = (
                    f"{_SMS_SEND_PATH}?iface=4g"
                    f"&phone={_encode_sms_hex(phone_number)}"
                    f"&content={_encode_sms_hex(message)}"
                )
            if follow_up is None:
                return r.status_code, r.text[:220]

            _LOGGER.debug("SMS send: router stores on POST, sending via sendsms")
            send_resp = self._request(
                "GET",
                self._luci_url(follow_up),
                timeout=DEFAULT_POST_TIMEOUT,
                headers=headers,
                allow_redirects=False,
                # Never repeat this request: a retry could send the SMS twice.
                retries=0,
                reauth_on_403=False,
            )
            if not send_resp:
                return 0, "The router saved the SMS but did not confirm sending it"
            return send_resp.status_code, send_resp.text[:220]
        except Exception as e:
            _LOGGER.error("SMS send failed: %s", e)
            return 0, str(e)[:220]

    def send_at_command(self, command: str) -> tuple[int, str]:
        """Send an AT command to the modem via the router's LuCI web interface.

        Args:
            command: The AT command to execute (e.g. 'AT+CSQ')

        Returns:
            Tuple of (HTTP status code, response text or error message)
        """
        page = "admin/network/gcom/atcmd"
        page_with_query = f"{page}?embedded=&iface=4g"
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Referer": f"{self.base_url}/cgi-bin/luci/admin/network/gcom/config",
        }

        try:
            # GET the form page to obtain token
            resp = self._luci_get(page_with_query, timeout=DEFAULT_PAGE_TIMEOUT, headers=headers)
            if not resp:
                return 0, "Failed to load AT command page"
            html = resp.text
            token = _extract_hidden(html, "token")
            if not token:
                _LOGGER.error("AT command: no token found on atcmd page")
                return 0, "No token on AT command page"

            # POST the AT command
            post_fields = {
                "token": token,
                "timeclock": "0",
                "cbi.submit": "1",
                "cbid.atcmd.1.command": command,
                "cbid.atcmd.1.refresh": "AT Command",
            }
            r = self._luci_post(
                page_with_query,
                timeout=DEFAULT_POST_TIMEOUT,
                headers={
                    **headers,
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": self.base_url,
                },
                data=urllib.parse.urlencode(post_fields),
            )
            if not r:
                return 0, "Failed to submit AT command request"

            # Extract the response from textarea
            response_html = r.text
            textarea_match = re.search(
                r'<textarea[^>]*id="cbid\.atcmd\.1\._custom"[^>]*>([^<]*)</textarea>',
                response_html,
            )
            if textarea_match:
                at_response = textarea_match.group(1).strip()
                return r.status_code, at_response

            _LOGGER.debug("AT command response: %s", r.status_code)
            return r.status_code, r.text[:500]
        except Exception as e:
            _LOGGER.error("AT command failed: %s", e)
            return 0, str(e)[:220]

    async def get_data(self, hass: HomeAssistant, options: dict[str, Any], device_model: str) -> dict[str, Any]:
        """Retrieve and parse data from the router.

        Raises CertificateMismatchError when the pinned certificate check failed during the
        refresh, so the coordinator reports it instead of publishing empty data.
        """
        self.certificate_mismatch = False
        data = await collect_router_data(self, hass, options, device_model)
        if self.certificate_mismatch:
            raise CertificateMismatchError(self.certificate_mismatch_message())
        return data

    def reboot_mesh_device(self, mac_address: str) -> tuple[int, str]:
        """Reboot a specific mesh node by MAC address.

        Sends what the main router's own web page sends (Mesh > the node > Operation > Reboot > OK),
        verified on a WR3000 V1.0 with firmware 2.4.19: GET the form at
        admin/network/mesh/reboot?client=<MAC without colons> for its token, then POST its fields (token,
        timeclock, cbi.submit, cbid.reboot.1.client) plus cbi.apply to the same address. The router answers with a
        redirect to admin/network/mesh/apply?command=reboot&client=<MAC>, and loading that step is what reboots
        the node (a browser follows it by itself; the POST alone does nothing). Its answer says "Configuration
        applied."; the node drops off within about 20 seconds and rejoins within about 2 minutes.

        Args:
            mac_address: The MAC address of the mesh device to reboot

        Returns:
            Tuple of (HTTP status code, response snippet or error message); status 0 when it was not confirmed
        """
        if not self.auth_cookie and not self.authenticate():
            _LOGGER.error("Failed to authenticate for mesh reboot")
            return 0, "Authentication failed"

        mac_no_colons = mac_address.replace(":", "").upper()
        page = f"admin/network/mesh/reboot?client={mac_no_colons}"
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Referer": f"{self.base_url}/cgi-bin/luci/admin/network/mesh",
        }
        _LOGGER.info("Initiating reboot for mesh device %s", mac_address)
        try:
            resp = self._luci_get(page, timeout=DEFAULT_PAGE_TIMEOUT, headers=headers)
            if not resp:
                return 0, "Failed to load the mesh reboot form"
            html = resp.text
            token = _extract_hidden(html, "token")
            if not token:
                return 0, "No token on the mesh reboot form"
            # The form names the node it reboots; never send it for another one.
            client = _extract_hidden(html, "cbid.reboot.1.client")
            if client.upper() != mac_no_colons:
                return 0, f"The mesh reboot form is for {client or 'no device'}, not {mac_no_colons}"
            post_fields = {
                "token": token,
                "timeclock": _extract_hidden(html, "timeclock"),
                "cbi.submit": "1",
                "cbid.reboot.1.client": mac_no_colons,
                "cbi.apply": "",
            }
            r = self._luci_post(
                page,
                timeout=DEFAULT_POST_TIMEOUT,
                headers={
                    **headers,
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": self.base_url,
                },
                data=urllib.parse.urlencode(post_fields),
            )
            if not r:
                return 0, "Failed to submit the mesh reboot form"
            if r.status_code in (301, 302, 303):
                # Follow only the apply step for this node; anything else is left alone.
                location = r.headers.get("Location", "")
                step = location.split("/cgi-bin/luci/", 1)[1] if "/cgi-bin/luci/" in location else ""
                if not (
                    step.startswith("admin/network/mesh/apply?")
                    and "command=reboot" in step
                    and f"client={mac_no_colons}" in step
                ):
                    return 0, f"Unexpected redirect after the mesh reboot form (HTTP {r.status_code})"
                r = self._luci_get(step, timeout=DEFAULT_PAGE_TIMEOUT, headers=headers)
                if not r:
                    return 0, "Failed to load the mesh reboot apply step"
            if "Configuration applied" not in r.text:
                return 0, f"The router did not confirm the mesh reboot (HTTP {r.status_code})"
            _LOGGER.info("Mesh reboot initiated for %s", mac_address)
            return r.status_code, f"Reboot initiated for {mac_address}"
        except Exception as e:
            _LOGGER.error("Mesh reboot failed for %s: %s", mac_address, e)
            return 0, str(e)[:220]

    def _set_led_state(self, device_id: str, enabled: bool, label: str) -> tuple[int, str]:
        """Set LED state via the per-device mesh LED CBI form.

        Uses ``admin/network/mesh/leds?client=<id>`` (the per-device "LED
        Control" modal), which is the only UI path that actually drives the
        LEDs on this firmware: for the main router (id ``000000000000``) it
        sets ``system.@system[0].leds`` locally, and for a mesh node it sends
        an ``ledctl`` command over the mesh. Both work regardless of the
        ``system.board.ledctl`` flag. The older ``mesh/ledctl/<mac>`` endpoint
        only acts when the router reports ``ledstatus`` (i.e. the board flag is
        set), which it is not on firmware that was upgraded in place - it
        silently returns HTTP 200 and does nothing.
        """
        if not self.auth_cookie and not self.authenticate():
            _LOGGER.error("Failed to authenticate for %s LED control", label)
            return 0, "Authentication failed"

        led_value = "1" if enabled else "0"
        led_status = "on" if enabled else "off"
        form_path = f"admin/network/mesh/leds?embedded=1&client={device_id}"
        apply_path = f"admin/network/mesh/apply?command=leds&client={device_id}"
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Referer": f"{self.base_url}/cgi-bin/luci/admin/network/mesh",
            "X-Requested-With": "XMLHttpRequest",
        }

        try:
            resp = self._luci_get(form_path, timeout=DEFAULT_PAGE_TIMEOUT, headers=headers, silent=True)
            if not resp or resp.status_code == 404:
                _LOGGER.debug("LED form unavailable for %s, using legacy LED endpoint", label)
                return self._set_led_state_legacy(device_id, enabled, label)
            html = resp.text
            _LOGGER.debug("LED form HTTP status for %s: %d, length: %d", label, resp.status_code, len(html))

            if "luci_password" in html or "cbi-modal-auth" in html:
                _LOGGER.warning("LED form returned login form - re-authenticating")
                if not self.authenticate():
                    return 0, "Re-authentication failed"
                resp = self._luci_get(form_path, timeout=DEFAULT_PAGE_TIMEOUT, headers=headers, silent=True)
                if not resp:
                    return 0, "Failed to reload LED form after re-auth"
                html = resp.text

            token = _extract_hidden(html, "token")
            if not token or "cbid.leds.1.leds" not in html:
                _LOGGER.debug("No LED form fields for %s, using legacy LED endpoint", label)
                return self._set_led_state_legacy(device_id, enabled, label)

            form_data = {
                "token": token,
                "cbi.submit": "1",
                "cbi.cbe.leds.1.leds": "1",
                "cbid.leds.1.leds": led_value,
                "cbi.apply": "1",
            }

            r = self._luci_post(
                form_path,
                timeout=DEFAULT_POST_TIMEOUT,
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Referer": f"{self.base_url}/cgi-bin/luci/{form_path}",
                    "Origin": self.base_url,
                    "X-Requested-With": "XMLHttpRequest",
                },
                data=form_data,
                silent=True,
            )
            if not r:
                return 0, "Failed to submit LED control request"

            _LOGGER.debug(
                "LED control POST status for %s: %d, location: %s",
                label,
                r.status_code,
                r.headers.get("Location"),
            )

            # A successful submit redirects (302) to the apply handler; follow
            # it so the change is committed/applied on the router.
            if r.status_code in (200, 302):
                location = r.headers.get("Location") if r.status_code == 302 else None
                if location and "/cgi-bin/luci/" in location:
                    apply_path = location.split("/cgi-bin/luci/", 1)[1]
                self._luci_get(apply_path, timeout=DEFAULT_POST_TIMEOUT, headers=headers, silent=True)
                _LOGGER.info("%s LED set to %s successfully", label, led_status)
                return 200, f"LED {led_status} for {label}"
            _LOGGER.warning("LED control for %s returned status %d", label, r.status_code)
            return r.status_code, f"LED control returned {r.status_code}"
        except Exception as err:
            _LOGGER.error("LED control failed for %s: %s", label, err)
            return 0, str(err)[:220]

    def _set_led_state_legacy(self, device_id: str, enabled: bool, label: str) -> tuple[int, str]:
        """Set LED state on the older mesh LED control endpoint.

        Fallback for firmware that does not offer the per-device LED form.
        """
        if not self.auth_cookie and not self.authenticate():
            _LOGGER.error("Failed to authenticate for %s LED control", label)
            return 0, "Authentication failed"

        led_value = "1" if enabled else "0"
        led_status = "on" if enabled else "off"
        panel_url = f"{self.base_url}/cgi-bin/luci/admin/panel"
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Referer": panel_url,
            "X-Requested-With": "XMLHttpRequest",
        }

        try:
            resp = self._luci_get("admin/network/mesh/batled", timeout=DEFAULT_PAGE_TIMEOUT, headers=headers, silent=True)
            if not resp:
                return 0, "Failed to load batled page"
            html = resp.text
            _LOGGER.debug("Batled page HTTP status: %d, length: %d", resp.status_code, len(html))

            if "luci_password" in html or "cbi-modal-auth" in html:
                _LOGGER.warning("Batled page returned login form - re-authenticating")
                if not self.authenticate():
                    return 0, "Re-authentication failed"
                resp = self._luci_get("admin/network/mesh/batled", timeout=DEFAULT_PAGE_TIMEOUT, headers=headers, silent=True)
                if not resp:
                    return 0, "Failed to reload batled page after re-auth"
                html = resp.text

            token = _extract_hidden(html, "token")
            if not token:
                _LOGGER.error("No token found on batled page")
                return 0, "No token on batled page"

            form_data = {
                "token": (None, token),
                "cbi.submit": (None, "1"),
                "cbi.toggle": (None, "1"),
                "cbi.cbe.table.1.ledstatus": (None, led_value),
                "cbid.table.1.ledstatus": (None, led_value),
            }

            post_path = f"admin/network/mesh/ledctl/{device_id}"
            r = self._luci_post(
                post_path,
                timeout=DEFAULT_POST_TIMEOUT,
                headers={
                    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15",
                    "Referer": panel_url,
                    "Origin": self.base_url,
                    "X-Requested-With": "XMLHttpRequest",
                },
                files=form_data,
                silent=True,
            )
            if not r:
                return 0, "Failed to submit LED control request"

            _LOGGER.debug(
                "LED control POST status for %s: %d, response: %s",
                label,
                r.status_code,
                r.text[:200] if r.text else "empty",
            )

            if r.status_code == 200:
                _LOGGER.info("%s LED set to %s successfully", label, led_status)
                return r.status_code, f"LED {led_status} for {label}"
            _LOGGER.warning("LED control for %s returned status %d", label, r.status_code)
            return r.status_code, f"LED control returned {r.status_code}"
        except Exception as err:
            _LOGGER.error("LED control failed for %s: %s", label, err)
            return 0, str(err)[:220]

    def set_mesh_led(self, mac_address: str, enabled: bool) -> tuple[int, str]:
        """Set LED state for a specific mesh device."""
        mac_no_colons = mac_address.replace(":", "").upper()
        return self._set_led_state(mac_no_colons, enabled, mac_address)

    def set_main_router_led(self, enabled: bool) -> tuple[int, str]:
        """Set LED state for the main router."""
        return self._set_led_state("000000000000", enabled, "main router")

    def get_mesh_led_state(self, mac_address: str) -> bool | None:
        """Get current LED state for a mesh device.

        Args:
            mac_address: The MAC address of the mesh device

        Returns:
            True if LEDs are on, False if off, None if unknown
        """
        if not self.auth_cookie and not self.authenticate():
            return None

        endpoints = [
            "admin/network/mesh/led",
            "admin/network/mesh/settings",
            "admin/network/mesh/status",
        ]

        for endpoint in endpoints:
            headers = {
                "User-Agent": "Mozilla/5.0",
                "Referer": f"{self.base_url}/cgi-bin/luci/admin/network/mesh",
            }

            try:
                resp = self._luci_get(endpoint, timeout=DEFAULT_PAGE_TIMEOUT, headers=headers, silent=True)
                if not resp or resp.status_code == 404:
                    continue

                html = resp.text

                # Look for LED state indicators in HTML
                # Check for checked checkbox or selected option
                if mac_address.lower() in html.lower() or "led" in html.lower():
                    # Check various patterns for LED on state
                    if re.search(
                        r'led["\s]*[:=]\s*["\']?(?:on|1|true|enabled)',
                        html,
                        re.IGNORECASE,
                    ):
                        return True
                    if re.search(
                        r'led["\s]*[:=]\s*["\']?(?:off|0|false|disabled)',
                        html,
                        re.IGNORECASE,
                    ):
                        return False
                    # Check for checked checkbox
                    if re.search(r'name="[^"]*led[^"]*"[^>]*checked', html, re.IGNORECASE):
                        return True
                    if re.search(r'name="[^"]*led[^"]*"[^>]*(?!checked)', html, re.IGNORECASE):
                        return False

            except Exception as e:
                _LOGGER.debug("Get mesh LED state on %s failed: %s", endpoint, e)
                continue

        # Default to True (LEDs on) if we can't determine state.
        return True

    def delete_sms(self, cfg: str, iface: str = "4g") -> tuple[int, str]:
        """Delete an SMS from the router's inbox or outbox by cfg id.

        Args:
            cfg: message cfg id (e.g. 'cfg10a53f')
            iface: modem iface, usually '4g'

        Returns:
            (status_code, response snippet / message)
        """
        if not cfg:
            return 0, "Missing cfg"

        quoted_iface = urllib.parse.quote(iface)
        delete_path = (
            "admin/network/gcom/sms/delsms"
            f"?iface={quoted_iface}&cfg={urllib.parse.quote(cfg)}"
        )

        token_source = f"admin/network/gcom/sms/smslist?smsbox=rec&iface={quoted_iface}"
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Referer": f"{self.base_url}/cgi-bin/luci/admin/network/gcom/sms",
        }

        try:
            resp = self._luci_get(
                token_source,
                timeout=DEFAULT_PAGE_TIMEOUT,
                headers=headers,
                silent=True,
            )
            if not resp:
                return 0, f"Failed to load SMS list page for token ({token_source})"

            token = _extract_hidden(resp.text, "token")
            if not token:
                return 0, "No token on SMS list page"

            post_fields = {
                "token": token,
                "timeclock": "0",
                "cbi.submit": "1",
            }

            response = self._luci_post(
                delete_path,
                timeout=DEFAULT_POST_TIMEOUT,
                headers={
                    **headers,
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": self.base_url,
                },
                data=urllib.parse.urlencode(post_fields),
                silent=True,
            )
            if not response:
                return 0, "Failed to submit delete SMS request"

            return response.status_code, (response.text or "")[:220]
        except Exception as err:
            _LOGGER.error("SMS delete failed: %s", err)
            return 0, str(err)[:220]
