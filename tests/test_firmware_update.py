"""Tests for the firmware update entity (issue #55)."""

from __future__ import annotations

import asyncio
import urllib.parse
from pathlib import Path
from types import SimpleNamespace

from tests.module_loader import load_cudy_module


const = load_cudy_module("const")
parser_settings = load_cudy_module("parser_settings")
router = load_cudy_module("router")
router_data = load_cudy_module("router_data")
update = load_cudy_module("update")

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "system" / "p5_autoupgrade.html"
PAGE = FIXTURE.read_text(encoding="utf-8")
LATEST_GROUP = (
    '<div class="form-group" id="cbi-upgrade-1-latest_version"><div class="col-sm-12">'
    '<p class="form-control-static hidden-xs">{text}</p><p class="visible-xs">{text}</p></div></div>'
)


def _checked_page(text: str) -> str:
    return PAGE.replace("<legend>Local Update</legend>", LATEST_GROUP.format(text=text) + "<legend>Local Update</legend>")


# Text captured from a real P5 on 2.4.25 after "Check for update".
UP_TO_DATE_PAGE = _checked_page("The current version is the latest.")


def test_parser_reads_installed_version_without_a_check() -> None:
    data = parser_settings.parse_firmware_update(PAGE)

    assert data == {"installed_version": {"value": "2.4.25-20260112-095317"}}


def test_parser_reports_up_to_date_from_real_p5_wording() -> None:
    data = parser_settings.parse_firmware_update(UP_TO_DATE_PAGE)

    assert data["update_available"]["value"] is False
    assert data["latest_version"]["value"] == "2.4.25-20260112-095317"


def test_parser_reports_up_to_date_from_hungarian_wording() -> None:
    data = parser_settings.parse_firmware_update(_checked_page("A jelenlegi verzió a legújabb."))

    assert data["update_available"]["value"] is False
    assert data["latest_version"]["value"] == data["installed_version"]["value"]


def test_parser_reports_newer_version_named_in_the_latest_line() -> None:
    data = parser_settings.parse_firmware_update(_checked_page("New version 2.4.31-20261201-101010 is available."))

    assert data["update_available"]["value"] is True
    assert data["latest_version"]["value"] == "2.4.31-20261201-101010"


def test_parser_treats_unknown_latest_wording_as_an_update() -> None:
    """The update-available wording is not captured yet, so other text must still flag an update."""
    data = parser_settings.parse_firmware_update(_checked_page("A new firmware is ready. Update now"))

    assert data["update_available"]["value"] is True
    assert data["latest_version"]["value"] is None


class _FakeCheckRouter:
    """Stands in for CudyRouter's HTTP helpers during an online check."""

    check_firmware_update = router.CudyRouter.check_firmware_update
    _run_firmware_check = router.CudyRouter._run_firmware_check

    def __init__(self, statuses: list[str]) -> None:
        self.base_url = "http://192.168.10.1"
        self._firmware_check_html = None
        self._firmware_checked_at = 0.0
        self._statuses = list(statuses)
        self.calls: list[tuple[str, str, str | None]] = []

    def get(self, path: str, silent: bool = False) -> str:
        self.calls.append(("GET", path, None))
        if path == "admin/system/autoupgrade":
            return PAGE
        if path.startswith("admin/system/autoupgrade/checkstatus/"):
            return self._statuses.pop(0)
        if path == "admin/system/autoupgrade?updatecheck=&nomodal=":
            return UP_TO_DATE_PAGE
        return ""

    def _luci_post(self, path, *, timeout=None, headers=None, data=None, silent=False):
        self.calls.append(("POST", path, data))
        return SimpleNamespace(ok=True, status_code=200, text="OK")


def test_router_check_posts_token_waits_for_checkdone_and_reloads(monkeypatch) -> None:
    monkeypatch.setattr(router.time, "sleep", lambda seconds: None)
    api = _FakeCheckRouter(["checking", "checkdone"])

    html = api.check_firmware_update()

    assert html == UP_TO_DATE_PAGE
    assert [call[:2] for call in api.calls] == [
        ("GET", "admin/system/autoupgrade"),
        ("POST", "admin/system/autoupgrade/updatecheck"),
        ("GET", "admin/system/autoupgrade/checkstatus/000000000000"),
        ("GET", "admin/system/autoupgrade/checkstatus/000000000000"),
        ("GET", "admin/system/autoupgrade?updatecheck=&nomodal="),
    ]
    assert dict(urllib.parse.parse_qsl(api.calls[1][2])) == {"token": "tok123"}


def test_router_check_runs_at_most_once_per_interval(monkeypatch) -> None:
    monkeypatch.setattr(router.time, "sleep", lambda seconds: None)
    api = _FakeCheckRouter(["checkdone"])

    first = api.check_firmware_update()
    calls_after_first = len(api.calls)
    second = api.check_firmware_update()

    assert first == second == UP_TO_DATE_PAGE
    assert len(api.calls) == calls_after_first


def test_router_check_gives_up_when_router_cannot_reach_cudy(monkeypatch) -> None:
    monkeypatch.setattr(router.time, "sleep", lambda seconds: None)
    api = _FakeCheckRouter(["timeout"])

    assert api.check_firmware_update() == ""


class _FakeHass:
    async def async_add_executor_job(self, func, *args):
        return func(*args)


class _FakeCollectRouter:
    def __init__(self, check_html: str) -> None:
        self._check_html = check_html
        self.requests: list[str] = []

    def get(self, path: str, silent: bool = False) -> str:
        self.requests.append(path)
        return PAGE if path == "admin/system/autoupgrade" else ""

    def check_firmware_update(self) -> str:
        return self._check_html


def test_collect_router_data_adds_firmware_update_module(monkeypatch) -> None:
    monkeypatch.setattr(
        router_data,
        "existing_feature",
        lambda device_model, module: module == const.MODULE_AUTO_UPDATE_SETTINGS,
    )

    data = asyncio.run(router_data.collect_router_data(_FakeCollectRouter(UP_TO_DATE_PAGE), _FakeHass(), {}, "P5"))

    assert data[const.MODULE_AUTO_UPDATE_SETTINGS]["auto_update"]["value"] is True
    assert data[const.MODULE_FIRMWARE_UPDATE]["installed_version"]["value"] == "2.4.25-20260112-095317"
    assert data[const.MODULE_FIRMWARE_UPDATE]["update_available"]["value"] is False


def test_collect_router_data_keeps_installed_version_when_the_check_fails(monkeypatch) -> None:
    """A failed online check still reports the installed version, with nothing known about newer firmware."""
    monkeypatch.setattr(
        router_data,
        "existing_feature",
        lambda device_model, module: module == const.MODULE_AUTO_UPDATE_SETTINGS,
    )

    data = asyncio.run(router_data.collect_router_data(_FakeCollectRouter(""), _FakeHass(), {}, "P5"))

    assert data[const.MODULE_FIRMWARE_UPDATE]["installed_version"]["value"] == "2.4.25-20260112-095317"
    assert "update_available" not in data[const.MODULE_FIRMWARE_UPDATE]


def test_collect_router_data_skips_firmware_update_on_models_without_auto_update(monkeypatch) -> None:
    monkeypatch.setattr(router_data, "existing_feature", lambda device_model, module: False)

    data = asyncio.run(router_data.collect_router_data(_FakeCollectRouter(UP_TO_DATE_PAGE), _FakeHass(), {}, "WR1200"))

    assert const.MODULE_FIRMWARE_UPDATE not in data


def _setup(data: dict) -> list:
    config_entry = SimpleNamespace(entry_id="entry123", data={"model": "P5"}, options={}, title="P5")
    coordinator = SimpleNamespace(
        api=SimpleNamespace(base_url="http://192.168.10.1"),
        config_entry=config_entry,
        data=data,
        async_add_listener=lambda listener: (lambda: None),
    )
    hass = SimpleNamespace(data={const.DOMAIN: {"entry123": coordinator}})
    added: list = []
    update.build_router_device_info = lambda coordinator: {"identifiers": {("cudy_router", "entry123")}}
    asyncio.run(update.async_setup_entry(hass, config_entry, added.extend))
    return added


def test_update_platform_adds_entity_reporting_up_to_date() -> None:
    entities = _setup({const.MODULE_FIRMWARE_UPDATE: parser_settings.parse_firmware_update(UP_TO_DATE_PAGE)})

    assert len(entities) == 1
    entity = entities[0]
    assert entity.unique_id == "entry123-firmware_update"
    assert entity.installed_version == "2.4.25-20260112-095317"
    assert entity.latest_version == entity.installed_version
    assert entity.release_summary is None


def test_update_platform_reports_update_without_a_named_version() -> None:
    entities = _setup(
        {const.MODULE_FIRMWARE_UPDATE: parser_settings.parse_firmware_update(_checked_page("Update now"))}
    )

    entity = entities[0]
    assert entity.latest_version == update.UNNAMED_UPDATE_VERSION
    assert entity.latest_version != entity.installed_version
    assert entity.release_summary == "Update now"


def test_update_platform_leaves_latest_unknown_before_any_check() -> None:
    entities = _setup({const.MODULE_FIRMWARE_UPDATE: parser_settings.parse_firmware_update(PAGE)})

    assert entities[0].latest_version is None


def test_update_platform_adds_nothing_without_firmware_data() -> None:
    assert _setup({}) == []
