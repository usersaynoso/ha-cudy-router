"""LTE/5G band selection: parsing, writing, service input and switch entities."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

from tests.module_loader import load_cudy_module


const = load_cudy_module("const")
parser_settings = load_cudy_module("parser_settings")
router_module = load_cudy_module("router")
router_data = load_cudy_module("router_data")
switch = load_cudy_module("switch")

FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "cellular" / "apn_band_selection.html"
).read_text(encoding="utf-8")
APN_PATH = "admin/network/gcom/config/apn"
LTE_FIELD = "cbid.network.4g.ltebands"
NR_FIELD = "cbid.network.4g.nr5g_sabands"
LTE_ALL = ["1", "3", "5", "7", "8", "20", "28", "32", "38", "40", "41", "42", "43", "71"]
NR_ALL = ["1", "3", "5", "7", "8", "20", "28", "38", "40", "41", "71", "75", "76", "77", "78"]


def _response(text: str, status_code: int = 200) -> SimpleNamespace:
    return SimpleNamespace(text=text, status_code=status_code, ok=200 <= status_code < 300)


def _router_with_fake_http(monkeypatch, page: str = FIXTURE):
    router = router_module.CudyRouter(None, "https://192.168.10.1", "user", "password")
    monkeypatch.setattr(router_module.time, "time", lambda: 1_700_000_000)
    posts: list[tuple[str, dict[str, list[str]]]] = []

    def fake_get(path: str, **kwargs):
        assert path == APN_PATH
        return _response(page)

    def fake_post(path: str, **kwargs):
        posts.append((path, parse_qs(kwargs["data"], keep_blank_values=True)))
        return _response("<html>saved</html>")

    monkeypatch.setattr(router, "_luci_get", fake_get)
    monkeypatch.setattr(router, "_luci_post", fake_post)
    return router, posts


# --- Parsing -------------------------------------------------------------


def test_parse_cellular_settings_reads_offered_and_allowed_bands() -> None:
    parsed = parser_settings.parse_cellular_settings(FIXTURE)

    lte = parsed["lte_bands"]
    nr = parsed["nr5g_bands"]
    assert lte["available"] == LTE_ALL
    assert lte["selected"] == [b for b in LTE_ALL if b not in {"42", "43"}]
    assert lte["value"] == ",".join(lte["selected"])
    assert nr["available"] == NR_ALL
    assert nr["selected"] == [b for b in NR_ALL if b not in {"75", "76"}]
    # Existing cellular settings are still parsed alongside the bands.
    assert parsed["enabled"]["value"] is True


def test_parse_cellular_settings_without_band_picker_adds_no_band_keys() -> None:
    html = '<input type="hidden" name="cbid.network.4g.disabled" value="0" />'

    parsed = parser_settings.parse_cellular_settings(html)

    assert "lte_bands" not in parsed
    assert "nr5g_bands" not in parsed


def test_collect_router_data_includes_band_selection(monkeypatch) -> None:
    """The APN page fetched for cellular settings also yields the band lists."""
    monkeypatch.setattr(
        router_data,
        "existing_feature",
        lambda device_model, module: module == const.MODULE_MODEM,
    )
    monkeypatch.setattr(router_data, "parse_modem_info", lambda html: {})
    requests: list[str] = []

    class _FakeRouter:
        def get(self, path: str, silent: bool = False) -> str:
            requests.append(path)
            return FIXTURE if path == APN_PATH else ""

    class _FakeHass:
        async def async_add_executor_job(self, func, *args):
            return func(*args)

    data = asyncio.run(router_data.collect_router_data(_FakeRouter(), _FakeHass(), {}, "P5"))

    assert APN_PATH in requests
    cellular = data[const.MODULE_CELLULAR_SETTINGS]
    assert cellular["lte_bands"]["available"] == LTE_ALL
    assert "78" in cellular["nr5g_bands"]["selected"]


# --- Writing -------------------------------------------------------------


def test_set_cellular_band_blocks_one_band_and_keeps_everything_else(monkeypatch) -> None:
    router, posts = _router_with_fake_http(monkeypatch)

    status, _ = router.set_cellular_band("lte_bands", "B32", False)

    assert status == 200
    assert len(posts) == 1
    path, payload = posts[0]
    assert path == APN_PATH
    assert payload[LTE_FIELD] == [b for b in LTE_ALL if b not in {"32", "42", "43"}]
    assert payload[NR_FIELD] == [b for b in NR_ALL if b not in {"75", "76"}]
    # Band selection is switched on so the list takes effect.
    assert payload["cbid.network.4g.selband"] == ["1"]
    # Every other field goes back exactly as the page had it.
    assert payload["cbid.network.4g.apn1"] == ["internet.example"]
    assert payload["cbid.network.4g.password1"] == ["not-a-real-secret"]
    assert payload["cbid.network.4g.service"] == ["all"]
    assert payload["cbid.network.4g.disabled"] == ["0"]
    assert payload["cbi.apply"] == ["1"]
    assert payload["timeclock"] == ["1700000000"]


def test_set_cellular_band_allows_a_5g_band(monkeypatch) -> None:
    router, posts = _router_with_fake_http(monkeypatch)

    status, _ = router.set_cellular_band("nr5g_bands", "n75", True)

    assert status == 200
    assert posts[0][1][NR_FIELD] == [b for b in NR_ALL if b != "76"]


def test_update_cellular_bands_changes_several_bands_in_one_save(monkeypatch) -> None:
    router, posts = _router_with_fake_http(monkeypatch)

    status, _ = router.update_cellular_bands(
        selections={"lte_bands": ["3", "B20", "7"]},
        changes={"nr5g_bands": {"78": False, "N76": True}},
    )

    assert status == 200
    assert len(posts) == 1
    payload = posts[0][1]
    # Written in the page's own order, whatever order they were given in.
    assert payload[LTE_FIELD] == ["3", "7", "20"]
    assert payload[NR_FIELD] == [b for b in NR_ALL if b not in {"75", "78"}]


def test_update_cellular_bands_skips_save_when_nothing_changes(monkeypatch) -> None:
    """Saving restarts the modem, so an unchanged request must not submit."""
    router, posts = _router_with_fake_http(monkeypatch)

    status, message = router.set_cellular_band("lte_bands", "8", True)

    assert status == 200
    assert "nothing to apply" in message
    assert posts == []


def test_update_cellular_bands_refuses_to_block_every_band(monkeypatch) -> None:
    router, posts = _router_with_fake_http(monkeypatch)

    status, message = router.update_cellular_bands(selections={"nr5g_bands": []})

    assert status == 0
    assert "At least one 5G band" in message
    assert posts == []


def test_update_cellular_bands_rejects_a_band_the_router_does_not_offer(monkeypatch) -> None:
    router, posts = _router_with_fake_http(monkeypatch)

    status, message = router.set_cellular_band("lte_bands", "B66", True)

    assert status == 0
    assert "66" in message
    assert posts == []


def test_update_cellular_bands_reports_a_router_without_band_picker(monkeypatch) -> None:
    page = '<form><input type="hidden" name="cbid.network.4g.disabled" value="0" /></form>'
    router, posts = _router_with_fake_http(monkeypatch, page)

    status, message = router.set_cellular_band("lte_bands", "8", False)

    assert status == 0
    assert "does not offer LTE band selection" in message
    assert posts == []


def test_update_cellular_bands_rejects_unknown_group(monkeypatch) -> None:
    router, posts = _router_with_fake_http(monkeypatch)

    status, message = router.update_cellular_bands(changes={"wifi": {"1": True}})

    assert status == 0
    assert "Unknown band group" in message
    assert posts == []


# --- Service input -------------------------------------------------------


def test_cellular_band_request_splits_prefixed_bands_by_group() -> None:
    selections, changes = router_module.cellular_band_request(
        enable=["B8", "n78"], disable=["b20"]
    )

    assert selections == {}
    assert changes == {
        "lte_bands": {"8": True, "20": False},
        "nr5g_bands": {"78": True},
    }


def test_cellular_band_request_takes_exact_lists() -> None:
    selections, changes = router_module.cellular_band_request(
        lte_bands=["B3", 7], nr5g_bands=["78"]
    )

    assert selections == {"lte_bands": ["3", "7"], "nr5g_bands": ["78"]}
    assert changes == {}


@pytest.mark.parametrize(
    "kwargs, error",
    [
        ({}, "at least one"),
        ({"enable": ["8"]}, "needs a prefix"),
        ({"enable": ["B8"], "disable": ["B8"]}, "both enable and disable"),
    ],
)
def test_cellular_band_request_rejects_bad_input(kwargs, error) -> None:
    with pytest.raises(ValueError, match=error):
        router_module.cellular_band_request(**kwargs)


# --- Switch entities -----------------------------------------------------


class _Registry:
    def __init__(self, entities: dict[str, SimpleNamespace] | None = None) -> None:
        self.entities = entities or {}
        self.removed: list[str] = []

    def async_get_entity_id(self, domain, platform, unique_id):
        for entity in self.entities.values():
            if entity.domain == domain and entity.platform == platform and entity.unique_id == unique_id:
                return entity.entity_id
        return None

    def async_remove(self, entity_id: str) -> None:
        self.removed.append(entity_id)
        self.entities.pop(entity_id, None)


def _registry_entry(entity_id: str, unique_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        domain="switch",
        platform=const.DOMAIN,
        entity_id=entity_id,
        unique_id=unique_id,
        config_entry_id="entry123",
    )


def _config_entry(model: str) -> SimpleNamespace:
    return SimpleNamespace(
        entry_id="entry123",
        data={"model": model},
        options={"auto_add_connected_devices": False},
        title=model,
        async_on_unload=lambda unload: None,
    )


def _coordinator(config_entry, data, api=None) -> SimpleNamespace:
    return SimpleNamespace(
        api=api or SimpleNamespace(),
        config_entry=config_entry,
        data=data,
        last_update_success=True,
        async_add_listener=lambda listener: (lambda: None),
    )


def _setup_switches(monkeypatch, model: str, data: dict, registry: _Registry):
    config_entry = _config_entry(model)
    coordinator = _coordinator(config_entry, data)
    hass = SimpleNamespace(data={const.DOMAIN: {"entry123": coordinator}})
    monkeypatch.setattr(switch, "async_get_entity_registry", lambda hass: registry)
    monkeypatch.setitem(
        switch.async_cleanup_stale_band_entities.__globals__,
        "async_get_entity_registry",
        lambda hass: registry,
    )
    added: list = []
    asyncio.run(switch.async_setup_entry(hass, config_entry, added.extend))
    return [e for e in added if isinstance(e, switch.CudyCellularBandSwitch)]


def test_switch_setup_adds_one_switch_per_offered_band(monkeypatch) -> None:
    data = {const.MODULE_CELLULAR_SETTINGS: parser_settings.parse_cellular_settings(FIXTURE)}

    bands = _setup_switches(monkeypatch, "P5", data, _Registry())

    assert len(bands) == len(LTE_ALL) + len(NR_ALL)
    by_name = {entity._attr_name: entity for entity in bands}
    assert by_name["LTE band B8"].is_on is True
    assert by_name["LTE band B42"].is_on is False
    assert by_name["5G band N78"].is_on is True
    assert by_name["5G band N75"].is_on is False
    assert by_name["5G band N78"].unique_id == "entry123-cellular_settings-band-nr5g_bands-78"
    # Off by default so 29 switches do not flood dashboards.
    assert all(entity._attr_entity_registry_enabled_default is False for entity in bands)
    assert all(entity.available for entity in bands)


def test_switch_setup_adds_no_band_switches_without_cellular_support(monkeypatch) -> None:
    """A model without 4G/5G gets no band switches and loses any stale ones."""
    registry = _Registry(
        {
            "switch.old_b8": _registry_entry(
                "switch.old_b8", "entry123-cellular_settings-band-lte_bands-8"
            )
        }
    )
    # Non-cellular models never fetch the cellular settings page, so there is no data.
    bands = _setup_switches(monkeypatch, "WR6500", {}, registry)

    assert bands == []
    assert registry.removed == ["switch.old_b8"]


def test_switch_setup_adds_no_band_switches_when_page_has_no_band_picker(monkeypatch) -> None:
    data = {const.MODULE_CELLULAR_SETTINGS: {"enabled": {"value": True}}}

    bands = _setup_switches(monkeypatch, "P5", data, _Registry())

    assert bands == []


def test_switch_setup_removes_bands_the_router_stopped_offering(monkeypatch) -> None:
    registry = _Registry(
        {
            "switch.b8": _registry_entry("switch.b8", "entry123-cellular_settings-band-lte_bands-8"),
            "switch.b66": _registry_entry("switch.b66", "entry123-cellular_settings-band-lte_bands-66"),
            "switch.cellular": _registry_entry("switch.cellular", "entry123-cellular_settings-enabled"),
        }
    )
    data = {const.MODULE_CELLULAR_SETTINGS: parser_settings.parse_cellular_settings(FIXTURE)}

    _setup_switches(monkeypatch, "P5", data, registry)

    assert "switch.b66" in registry.removed
    assert "switch.b8" not in registry.removed
    assert "switch.cellular" not in registry.removed


def test_switch_setup_keeps_band_switches_when_settings_page_failed(monkeypatch) -> None:
    registry = _Registry(
        {"switch.b8": _registry_entry("switch.b8", "entry123-cellular_settings-band-lte_bands-8")}
    )

    bands = _setup_switches(monkeypatch, "P5", {}, registry)

    assert bands == []
    assert registry.removed == []


def _band_switch(api, data=None):
    config_entry = _config_entry("P5")
    data = data or {
        const.MODULE_CELLULAR_SETTINGS: parser_settings.parse_cellular_settings(FIXTURE)
    }
    refreshes: list[bool] = []

    async def refresh():
        refreshes.append(True)

    coordinator = _coordinator(config_entry, data, api)
    coordinator.async_request_refresh = refresh
    entity = switch.CudyCellularBandSwitch(coordinator, "P5", "lte_bands", "32")

    async def run_in_executor(func, *args):
        return func(*args)

    entity.hass = SimpleNamespace(async_add_executor_job=run_in_executor)
    return entity, refreshes


def test_band_switch_turn_off_writes_band_and_refreshes() -> None:
    calls: list[tuple] = []
    api = SimpleNamespace(
        set_cellular_band=lambda group, band, enabled: calls.append((group, band, enabled))
        or (200, "Configuration applied.")
    )
    entity, refreshes = _band_switch(api)

    asyncio.run(entity.async_turn_off())

    assert calls == [("lte_bands", "32", False)]
    assert refreshes == [True]


def test_band_switch_raises_when_router_refuses() -> None:
    api = SimpleNamespace(
        set_cellular_band=lambda *args: (0, "At least one LTE band must stay allowed")
    )
    entity, refreshes = _band_switch(api)

    with pytest.raises(switch.HomeAssistantError, match="At least one LTE band"):
        asyncio.run(entity.async_turn_off())
    assert refreshes == []
