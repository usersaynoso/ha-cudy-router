"""Settings forms whose POST redirects to a separate apply page (issue #57, WR3000 V1.0)."""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

from tests.module_loader import load_cudy_module


router_module = load_cudy_module("router")

BASE_URL = "https://192.168.10.1"
CONFIG_PATH = "admin/network/vpn/config"
APPLY_STEP = "admin/network/vpn/apply?embedded=1"
FORM_HTML = """
<form method="post" action="/cgi-bin/luci/admin/network/vpn/config">
  <input type="hidden" name="token" value="page-token" />
  <input type="hidden" name="cbid.vpn.config.enabled" value="0" />
  <button type="submit" name="cbi.apply">Save &amp; Apply</button>
</form>
"""
APPLY_HTML = """
<script>
$.post('/cgi-bin/luci/admin/servicectl/restart/vpn', { token: 'apply-token' }, function() {
  $.get('/cgi-bin/luci/admin/servicectl/status', function(data) {});
});
</script>
"""


def _response(text: str = "", status_code: int = 200, location: str | None = None) -> SimpleNamespace:
    headers = {"Location": location} if location is not None else {}
    return SimpleNamespace(text=text, status_code=status_code, headers=headers)


def _router(monkeypatch, pages: dict, form_response):
    router = router_module.CudyRouter(None, BASE_URL, "user", "password")
    calls: list[tuple[str, str]] = []
    posts: dict[str, dict] = {}

    def fake_get(path: str, **kwargs):
        calls.append(("GET", path))
        return pages[path]

    def fake_post(path: str, **kwargs):
        calls.append(("POST", path))
        posts[path] = parse_qs(kwargs["data"], keep_blank_values=True)
        return form_response if path == CONFIG_PATH else _response("ok")

    monkeypatch.setattr(router, "_luci_get", fake_get)
    monkeypatch.setattr(router, "_luci_post", fake_post)
    return router, calls, posts


@pytest.mark.parametrize("prefix", ["", BASE_URL])
@pytest.mark.parametrize("enabled", [True, False])
def test_vpn_switch_loads_the_redirected_page_and_applies(monkeypatch, prefix: str, enabled: bool) -> None:
    """The POST only saves; the redirected page's restart request is what starts or stops the VPN."""
    router, calls, posts = _router(
        monkeypatch,
        {
            CONFIG_PATH: _response(FORM_HTML),
            APPLY_STEP: _response(APPLY_HTML),
            "admin/servicectl/status": _response("finish"),
        },
        _response(status_code=302, location=f"{prefix}/cgi-bin/luci/{APPLY_STEP}"),
    )

    assert router.set_vpn_setting("enabled", enabled) == (200, "Configuration applied.")
    assert calls == [
        ("GET", CONFIG_PATH),
        ("POST", CONFIG_PATH),
        ("GET", APPLY_STEP),
        ("POST", "admin/servicectl/restart/vpn"),
        ("GET", "admin/servicectl/status"),
    ]
    assert posts[CONFIG_PATH]["cbid.vpn.config.enabled"] == ["1" if enabled else "0"]
    assert posts["admin/servicectl/restart/vpn"] == {"token": ["apply-token"]}


def test_failed_apply_page_is_not_reported_as_success(monkeypatch) -> None:
    router, _calls, _posts = _router(
        monkeypatch,
        {CONFIG_PATH: _response(FORM_HTML), APPLY_STEP: None},
        _response(status_code=302, location=f"/cgi-bin/luci/{APPLY_STEP}"),
    )

    status, message = router.set_vpn_setting("enabled", True)

    assert status == 0
    assert "failed to load the apply step" in message


def test_redirect_loop_is_bounded(monkeypatch) -> None:
    loop = _response(status_code=302, location=f"/cgi-bin/luci/{APPLY_STEP}")
    router, calls, _posts = _router(monkeypatch, {CONFIG_PATH: _response(FORM_HTML), APPLY_STEP: loop}, loop)

    router.set_vpn_setting("enabled", True)

    assert calls.count(("GET", APPLY_STEP)) == router_module.MAX_FORM_REDIRECTS


@pytest.mark.parametrize("location", [None, "https://example.com/elsewhere"])
def test_redirect_outside_the_router_pages_is_not_followed(monkeypatch, location: str | None) -> None:
    router, calls, _posts = _router(
        monkeypatch, {CONFIG_PATH: _response(FORM_HTML)}, _response(status_code=302, location=location)
    )

    assert router.set_vpn_setting("enabled", True)[0] == 302
    assert calls == [("GET", CONFIG_PATH), ("POST", CONFIG_PATH)]
