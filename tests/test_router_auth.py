"""Authentication flow coverage for browser-style Cudy logins."""

from __future__ import annotations

import base64
import hashlib
import logging
from types import SimpleNamespace
from urllib.parse import parse_qs

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from tests.module_loader import load_cudy_module


router_module = load_cudy_module("router")


def _response(
    text: str,
    status_code: int = 200,
    *,
    headers: dict[str, str] | None = None,
    url: str,
    json_data: object | None = None,
) -> SimpleNamespace:
    def _json():
        if json_data is None:
            raise ValueError("no json body")
        return json_data

    return SimpleNamespace(
        text=text,
        status_code=status_code,
        ok=(200 <= status_code < 300),
        headers=headers or {},
        url=url,
        json=_json,
    )


def _requests_cookie_jar():
    return router_module.requests.cookies.RequestsCookieJar()


def test_request_logs_slow_router_endpoint_with_redacted_query(
    monkeypatch,
    caplog,
) -> None:
    """Slow router requests should identify the endpoint without leaking client data."""
    router = router_module.CudyRouter(None, "http://192.168.10.1", "admin", "demo")

    class FakeSession:
        def __init__(self) -> None:
            self.cookies = _requests_cookie_jar()

        def request(self, **kwargs):
            return _response("ok", url=kwargs["url"])

    monkeypatch.setattr(router, "_get_session", lambda: FakeSession())
    elapsed_times = iter([100.0, 112.5])
    monkeypatch.setattr(router_module.time, "monotonic", lambda: next(elapsed_times))

    caplog.set_level(logging.WARNING, logger=router_module._LOGGER.name)

    response = router._request(
        "GET",
        "http://192.168.10.1/cgi-bin/luci/admin/network/mesh/client/devstatus?embedded=&client=80AFCAF259A1&hostname=LivingRoom",
        timeout=15,
        headers={},
        silent=True,
    )

    assert response is not None
    assert "Slow router request: GET /cgi-bin/luci/admin/network/mesh/client/devstatus" in caplog.text
    assert "client=%3Credacted%3E" in caplog.text
    assert "hostname=%3Credacted%3E" in caplog.text
    assert "80AFCAF259A1" not in caplog.text
    assert "LivingRoom" not in caplog.text


def test_authenticate_new_discovers_root_login_form_and_posts_browser_payload(
    monkeypatch,
) -> None:
    """WR1200-style routers should use the root login form and browser payload."""
    router = router_module.CudyRouter(None, "http://192.168.10.1", "admin", "demo")
    session = SimpleNamespace(cookies=_requests_cookie_jar())
    monkeypatch.setattr(router, "_get_session", lambda: session)
    monkeypatch.setattr(router_module.time, "time", lambda: 1_700_000_000)

    login_html = """
    <html>
      <body>
        <form method="post" action="/cgi-bin/luci/">
          <input type="hidden" name="_csrf" value="csrf-token" />
          <input type="hidden" name="token" value="page-token" />
          <input type="hidden" name="salt" value="page-salt" />
          <input type="hidden" name="luci_username" value="admin" />
          <input type="hidden" name="luci_password" value="" />
          <select name="luci_language">
            <option value="auto" selected="selected">Auto (English)</option>
            <option value="en">English</option>
          </select>
          <input type="password" id="luci_password2" />
        </form>
        <footer><span>HW: WR1200 V2.0</span></footer>
      </body>
    </html>
    """

    calls: list[tuple[str, str]] = []

    def fake_request(method: str, url: str, **kwargs):
        calls.append((method, url))
        if method == "GET":
            assert url == "http://192.168.10.1/"
            assert kwargs["allow_redirects"] is True
            return _response(login_html, url=url)

        if method == "POST":
            assert url == "http://192.168.10.1/cgi-bin/luci/"
            assert kwargs["allow_redirects"] is True
            payload = parse_qs(kwargs["data"], keep_blank_values=True)
            assert payload["_csrf"] == ["csrf-token"]
            assert payload["token"] == ["page-token"]
            assert payload["salt"] == ["page-salt"]
            assert payload["luci_username"] == ["admin"]
            assert payload["luci_language"] == ["auto"]
            assert payload["timeclock"] == ["1700000000"]
            assert payload["zonename"][0]
            assert payload["luci_password"] == [
                router_module._compute_luci_password("demo", "page-salt", "page-token")
            ]
            session.cookies.set("sysauth", "cookie-value")
            return _response("ok", url="http://192.168.10.1/cgi-bin/luci/admin/panel")

        raise AssertionError(f"Unexpected request: {method} {url}")

    monkeypatch.setattr(router, "_request", fake_request)

    assert router._authenticate_new() is True
    assert router.auth_cookie == "cookie-value"
    assert calls == [
        ("GET", "http://192.168.10.1/"),
        ("POST", "http://192.168.10.1/cgi-bin/luci/"),
    ]


def test_get_model_falls_back_to_luci_login_page_when_root_has_no_form(monkeypatch) -> None:
    """Model discovery should retry /cgi-bin/luci/ when the root page is only a redirect stub."""
    router = router_module.CudyRouter(None, "http://192.168.10.1", "admin", "demo")
    session = SimpleNamespace(cookies=_requests_cookie_jar())
    monkeypatch.setattr(router, "_get_session", lambda: session)

    redirect_stub = """
    <html>
      <head>
        <meta http-equiv="refresh" content="0; URL=cgi-bin/luci/" />
      </head>
    </html>
    """
    login_html = """
    <html>
      <body>
        <form method="post" action="/cgi-bin/luci/">
          <input type="hidden" name="token" value="page-token" />
          <input type="hidden" name="salt" value="page-salt" />
          <input type="hidden" name="luci_password" value="" />
          <input type="password" id="luci_password2" />
        </form>
        <footer><span>HW: P5 V1.1</span></footer>
      </body>
    </html>
    """

    calls: list[tuple[str, str, bool]] = []

    def fake_request(method: str, url: str, **kwargs):
        calls.append((method, url, kwargs["allow_redirects"]))
        if method != "GET":
            raise AssertionError(f"Unexpected method: {method}")
        if url == "http://192.168.10.1/":
            return _response(redirect_stub, url=url)
        if url == "http://192.168.10.1/cgi-bin/luci/":
            return _response(login_html, url=url)
        raise AssertionError(f"Unexpected GET URL: {url}")

    monkeypatch.setattr(router, "_request", fake_request)

    assert router.get_model() == "P5 V1.1"
    assert calls == [
        ("GET", "http://192.168.10.1/", True),
        ("GET", "http://192.168.10.1/cgi-bin/luci/", True),
    ]


def test_authenticate_new_accepts_authenticated_panel_without_cookie(monkeypatch) -> None:
    """Routers that finalize auth after a redirect should pass via panel verification."""
    router = router_module.CudyRouter(None, "http://192.168.10.1", "admin", "demo")
    session = SimpleNamespace(cookies=_requests_cookie_jar())
    monkeypatch.setattr(router, "_get_session", lambda: session)
    monkeypatch.setattr(router_module.time, "time", lambda: 1_700_000_000)

    login_html = """
    <html>
      <body>
        <form method="post" action="/cgi-bin/luci/">
          <input type="hidden" name="token" value="page-token" />
          <input type="hidden" name="salt" value="page-salt" />
          <input type="hidden" name="luci_password" value="" />
          <select name="luci_language">
            <option value="en" selected="selected">English</option>
          </select>
          <input type="password" id="luci_password2" />
        </form>
      </body>
    </html>
    """
    panel_html = "<html><body><h1>Advanced Settings</h1></body></html>"

    calls: list[tuple[str, str]] = []

    def fake_request(method: str, url: str, **kwargs):
        calls.append((method, url))
        if method == "GET" and url == "http://192.168.10.1/":
            return _response(login_html, url=url)
        if method == "POST" and url == "http://192.168.10.1/cgi-bin/luci/":
            return _response("", status_code=200, url="http://192.168.10.1/cgi-bin/luci/admin/panel")
        if method == "GET" and url == "http://192.168.10.1/cgi-bin/luci/admin/panel":
            assert kwargs["allow_redirects"] is True
            return _response(panel_html, url=url)
        raise AssertionError(f"Unexpected request: {method} {url}")

    monkeypatch.setattr(router, "_request", fake_request)

    assert router._authenticate_new() is True
    assert router.auth_cookie is None
    assert calls == [
        ("GET", "http://192.168.10.1/"),
        ("POST", "http://192.168.10.1/cgi-bin/luci/"),
        ("GET", "http://192.168.10.1/cgi-bin/luci/admin/panel"),
    ]


def test_authenticate_new_falls_back_from_https_to_http_and_accepts_http_cookie(
    monkeypatch,
) -> None:
    """Routers stored as https should still authenticate when the login form only works over http."""
    router = router_module.CudyRouter(None, "192.168.10.1", "admin", "demo")
    session = SimpleNamespace(cookies=_requests_cookie_jar())
    monkeypatch.setattr(router, "_get_session", lambda: session)
    monkeypatch.setattr(router_module.time, "time", lambda: 1_700_000_000)

    login_html = """
    <html>
      <body>
        <form method="post" action="/cgi-bin/luci/">
          <input type="hidden" name="token" value="page-token" />
          <input type="hidden" name="salt" value="page-salt" />
          <input type="hidden" name="luci_password" value="" />
          <select name="luci_language">
            <option value="en" selected="selected">English</option>
          </select>
          <input type="password" id="luci_password2" />
        </form>
      </body>
    </html>
    """

    calls: list[tuple[str, str]] = []

    def fake_absolute_request(method: str, url: str, **kwargs):
        calls.append((method, url))
        if method == "GET" and url in {
            "https://192.168.10.1/",
            "https://192.168.10.1/cgi-bin/luci/",
        }:
            return None
        if method == "GET" and url == "http://192.168.10.1/":
            return _response(login_html, url=url)
        if method == "POST" and url == "http://192.168.10.1/cgi-bin/luci/":
            session.cookies.set("sysauth_http", "cookie-value")
            return _response("ok", url="http://192.168.10.1/cgi-bin/luci/admin/panel")
        raise AssertionError(f"Unexpected request: {method} {url}")

    monkeypatch.setattr(router, "_absolute_request", fake_absolute_request)

    assert router._authenticate_new() is True
    assert router.base_url == "http://192.168.10.1"
    assert router.auth_cookie_name == "sysauth_http"
    assert router.auth_cookie == "cookie-value"
    assert calls == [
        ("GET", "https://192.168.10.1/"),
        ("GET", "https://192.168.10.1/cgi-bin/luci/"),
        ("GET", "http://192.168.10.1/"),
        ("POST", "http://192.168.10.1/cgi-bin/luci/"),
    ]


def test_authenticate_nonce_rsa_hashes_password_and_encrypts_with_server_key(
    monkeypatch,
) -> None:
    """WR3000S 2.5.30+ style firmware should complete the nonce/RSA-OAEP login flow."""
    router = router_module.CudyRouter(None, "http://192.168.10.1", "admin", "demo")
    session = SimpleNamespace(cookies=_requests_cookie_jar())
    monkeypatch.setattr(router, "_get_session", lambda: session)
    monkeypatch.setattr(router_module.time, "time", lambda: 1_700_000_000)

    login_html = """
    <html>
      <body>
        <form method="post" action="/cgi-bin/luci/">
          <input type="hidden" name="_csrf" value="csrf-token" />
          <input type="hidden" name="luci_username" value="admin" />
          <input type="hidden" name="luci_password" value="" />
          <select name="luci_language">
            <option value="en" selected="selected">English</option>
          </select>
          <input type="password" id="luci_password_login" />
        </form>
        <footer><span>HW: WR3000S V1.0</span></footer>
      </body>
    </html>
    """

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    key_b64 = base64.b64encode(public_pem).decode()

    salt = "aabbccdd"
    kdfiter = 10000
    nonce = "deadbeef"

    calls: list[tuple[str, str]] = []

    def fake_absolute_request(method: str, url: str, **kwargs):
        calls.append((method, url))
        if method == "GET" and url == "http://192.168.10.1/":
            return _response(login_html, url=url)

        if method == "POST" and url == "http://192.168.10.1/admin/login":
            payload = parse_qs(kwargs["data"])
            assert payload["username"] == ["admin"]
            return _response(
                "",
                url=url,
                json_data={"salt": salt, "kdfiter": kdfiter, "nonce": nonce, "key": key_b64},
            )

        if method == "POST" and url == "http://192.168.10.1/cgi-bin/luci/":
            payload = parse_qs(kwargs["data"])
            assert payload["_csrf"] == ["csrf-token"]
            assert payload["luci_username"] == ["admin"]
            assert payload["luci_language"] == ["en"]
            assert payload["timeclock"] == ["1700000000"]

            expected_stage1 = hashlib.pbkdf2_hmac(
                "sha256", b"demo", bytes.fromhex(salt), kdfiter, dklen=32
            ).hex()
            expected_passhash = hashlib.sha256((expected_stage1 + nonce).encode()).hexdigest()

            ciphertext = base64.b64decode(payload["luci_password"][0])
            plaintext = private_key.decrypt(
                ciphertext,
                padding.OAEP(
                    mgf=padding.MGF1(algorithm=hashes.SHA256()),
                    algorithm=hashes.SHA256(),
                    label=None,
                ),
            )
            assert plaintext.decode() == expected_passhash

            session.cookies.set("sysauth", "cookie-value")
            return _response("ok", url="http://192.168.10.1/cgi-bin/luci/admin/panel")

        raise AssertionError(f"Unexpected _absolute_request call: {method} {url}")

    monkeypatch.setattr(router, "_absolute_request", fake_absolute_request)

    assert router._authenticate_nonce_rsa() is True
    assert router.auth_cookie == "cookie-value"
    assert calls == [
        ("GET", "http://192.168.10.1/"),
        ("POST", "http://192.168.10.1/admin/login"),
        ("POST", "http://192.168.10.1/cgi-bin/luci/"),
    ]


def test_authenticate_nonce_rsa_returns_false_without_salt_or_key(monkeypatch) -> None:
    """Older firmware without a nonce/RSA challenge should fail closed, not crash."""
    router = router_module.CudyRouter(None, "http://192.168.10.1", "admin", "demo")
    session = SimpleNamespace(cookies=_requests_cookie_jar())
    monkeypatch.setattr(router, "_get_session", lambda: session)

    login_html = """
    <html>
      <body>
        <form method="post" action="/cgi-bin/luci/">
          <input type="hidden" name="token" value="page-token" />
          <input type="hidden" name="salt" value="page-salt" />
          <input type="hidden" name="luci_password" value="" />
          <input type="password" id="luci_password2" />
        </form>
      </body>
    </html>
    """

    def fake_absolute_request(method: str, url: str, **kwargs):
        if method == "GET" and url == "http://192.168.10.1/":
            return _response(login_html, url=url)
        if method == "POST" and url == "http://192.168.10.1/admin/login":
            return _response("{}", url=url, json_data={})
        raise AssertionError(f"Unexpected _absolute_request call: {method} {url}")

    monkeypatch.setattr(router, "_absolute_request", fake_absolute_request)

    assert router._authenticate_nonce_rsa() is False


def test_extract_session_auth_cookie_accepts_sysauth_http_header() -> None:
    """Legacy/new auth should accept LuCI's newer scheme-specific cookie names."""
    router = router_module.CudyRouter(None, "http://192.168.10.1", "admin", "demo")
    session = SimpleNamespace(cookies=_requests_cookie_jar())
    response = _response(
        "",
        headers={"set-cookie": "sysauth_http=http-cookie; path=/cgi-bin/luci/; HttpOnly"},
        url="http://192.168.10.1/cgi-bin/luci/",
    )

    # Use the helper against an empty session so the response header parsing path is exercised.
    router._session = session

    assert router._extract_session_auth_cookie(response) is True
    assert router.auth_cookie_name == "sysauth_http"
    assert router.auth_cookie == "http-cookie"


def test_authenticate_logs_in_to_a_wr3600h_challenge_login_page(monkeypatch) -> None:
    """The WR3600H 2.5.30 login page (issue #32) has no inline salt/token and uses the RSA challenge flow."""
    from pathlib import Path

    login_html = (Path(__file__).parent / "fixtures" / "auth" / "wr3600h_login.html").read_text()
    router = router_module.CudyRouter(None, "http://192.168.10.1", "admin", "demo")
    session = SimpleNamespace(cookies=_requests_cookie_jar())
    monkeypatch.setattr(router, "_get_session", lambda: session)

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    challenge = {
        "salt": "aabbccdd",
        "kdfiter": 1000,
        "nonce": "deadbeef",
        "key": base64.b64encode(public_pem).decode(),
    }
    submitted: dict[str, list[str]] = {}

    def fake_absolute_request(method: str, url: str, **kwargs):
        if method == "GET":
            return _response(login_html, url=url)
        if url.endswith("/admin/login"):
            return _response("", url=url, json_data=challenge)
        if method == "POST" and url.endswith("/cgi-bin/luci/"):
            submitted.update(parse_qs(kwargs["data"], keep_blank_values=True))
            session.cookies.set("sysauth", "cookie-value")
            return _response("ok", url=url)
        raise AssertionError(f"Unexpected request: {method} {url}")

    monkeypatch.setattr(router, "_absolute_request", fake_absolute_request)

    assert router.authenticate() is True
    assert submitted["_csrf"] == ["csrf-token"]
    assert submitted["luci_username"] == ["admin"]
    assert submitted["luci_password"][0] not in ("", "demo")
    assert router.auth_cookie == "cookie-value"


class _ScriptedSession:
    """Session double that answers through the router's real request plumbing."""

    def __init__(self, handler) -> None:
        self.cookies = _requests_cookie_jar()
        self.verify = False
        self._handler = handler

    def request(self, **kwargs):
        return self._handler(kwargs["method"], kwargs["url"], kwargs)

    def post(self, url, **kwargs):
        return self._handler("POST", url, kwargs)


def _no_wait(monkeypatch) -> None:
    monkeypatch.setattr(router_module.time, "sleep", lambda _seconds: None)


def test_authenticate_reports_unreachable_router_separately_from_bad_password(monkeypatch) -> None:
    """No HTTP answer at all must not be reported as wrong credentials (issue #49)."""
    _no_wait(monkeypatch)
    router = router_module.CudyRouter(None, "192.168.10.1", "admin", "demo")

    def refuse(method, url, kwargs):
        raise router_module.requests.exceptions.ConnectionError("No route to host")

    session = _ScriptedSession(refuse)
    monkeypatch.setattr(router, "_get_session", lambda: session)

    assert router.authenticate() is False
    assert router.last_auth_failure == router_module.AUTH_FAILURE_UNREACHABLE


def test_authenticate_reports_rejected_login_when_router_shows_login_form(monkeypatch) -> None:
    """A router that serves its login page but refuses the password is a credential failure."""
    _no_wait(monkeypatch)
    router = router_module.CudyRouter(None, "http://192.168.10.1", "admin", "wrong")

    login_html = """
    <html><body>
      <form method="post" action="/cgi-bin/luci/">
        <input type="hidden" name="token" value="page-token" />
        <input type="hidden" name="salt" value="page-salt" />
        <input type="hidden" name="luci_password" value="" />
        <input type="password" id="luci_password2" />
      </form>
    </body></html>
    """

    def answer(method, url, kwargs):
        if method == "POST" and url.endswith("/cgi-bin/luci/admin/login"):
            return _response("not found", status_code=404, url=url)
        return _response(login_html, status_code=200, url=url)

    session = _ScriptedSession(answer)
    monkeypatch.setattr(router, "_get_session", lambda: session)

    assert router.authenticate() is False
    assert router.last_auth_failure == router_module.AUTH_FAILURE_REJECTED


def test_authenticate_reports_missing_login_form_when_router_answers_something_else(monkeypatch) -> None:
    """A reachable host with no Cudy login page is reported distinctly for diagnostics."""
    _no_wait(monkeypatch)
    router = router_module.CudyRouter(None, "http://192.168.10.1", "admin", "demo")

    def answer(method, url, kwargs):
        return _response("<html><body>Some other device</body></html>", status_code=200, url=url)

    session = _ScriptedSession(answer)
    monkeypatch.setattr(router, "_get_session", lambda: session)

    assert router.authenticate() is False
    assert router.last_auth_failure == router_module.AUTH_FAILURE_NO_LOGIN_FORM


def test_authenticate_clears_failure_reason_after_success(monkeypatch) -> None:
    """A later successful login should not leave a stale failure reason behind."""
    router = router_module.CudyRouter(None, "http://192.168.10.1", "admin", "demo")
    router.last_auth_failure = router_module.AUTH_FAILURE_UNREACHABLE
    monkeypatch.setattr(router, "_authenticate_any", lambda: True)

    assert router.authenticate() is True
    assert router.last_auth_failure is None


def test_setup_and_config_flow_treat_unreachable_router_as_connection_failure() -> None:
    """Setup retries and the config flow says 'cannot connect' when the router never answers."""
    from pathlib import Path

    package = Path(__file__).resolve().parents[1] / "custom_components" / "cudy_router"
    init_source = (package / "__init__.py").read_text(encoding="utf-8")
    flow_source = (package / "config_flow.py").read_text(encoding="utf-8")

    unreachable_branch = init_source.split("AUTH_FAILURE_UNREACHABLE:", 1)[1]
    assert unreachable_branch.index("raise ConfigEntryNotReady") < unreachable_branch.index(
        "raise ConfigEntryAuthFailed"
    )
    flow_branch = flow_source.split("if failure == AUTH_FAILURE_UNREACHABLE:", 1)[1]
    assert flow_branch.index("raise CannotConnect") < flow_branch.index("raise InvalidAuth")
