"""Which mesh node each client is connected to (issue #54).

The satellite client-list page layout is modelled on the RE1800 device-list page. The parser
reads MACs from anywhere in each row, so a different column order on M3000 firmware still works.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.module_loader import load_cudy_module

const = load_cudy_module("const")
parser = load_cudy_module("parser")
router_data = load_cudy_module("router_data")
debug_report = load_cudy_module("debug_report")

FIXTURES = Path(__file__).resolve().parent / "fixtures"

LIVING_ROOM = "80:AF:CA:00:00:01"
UPSTAIRS = "80:AF:CA:00:00:02"
MAIN_DEVLIST = "admin/network/devices/devlist?detail=1"
MESH_CLIENTS = "admin/network/mesh/clients?clients=all"


def _fixture(*parts: str) -> str:
    return FIXTURES.joinpath(*parts).read_text(encoding="utf-8")


def _node_devlist_path(node_mac: str) -> str:
    return f"admin/network/mesh/client/devlist?embedded=&client={node_mac.replace(':', '')}"


class _FakeHass:
    async def async_add_executor_job(self, func, *args):
        return func(*args)


class _FakeRouter:
    def __init__(self, pages: dict[str, str]) -> None:
        self._pages = pages
        self.requests: list[str] = []

    def get(self, path: str, silent: bool = False) -> str:
        self.requests.append(path)
        return self._pages.get(path, "")


def _mesh_clients_json(*, upstairs_state: str = "connected") -> str:
    return json.dumps(
        [
            {"id": "000000000000", "name": "Hallway", "state": "connected", "sysreport": {}},
            {"id": LIVING_ROOM.replace(":", ""), "name": "Living Room", "state": "connected", "sysreport": {}},
            {"id": UPSTAIRS.replace(":", ""), "name": "Upstairs", "state": upstairs_state, "sysreport": {}},
        ]
    )


def _collect(monkeypatch, pages: dict[str, str]) -> tuple[dict, _FakeRouter]:
    monkeypatch.setattr(
        router_data,
        "existing_feature",
        lambda model, module: module in (const.MODULE_DEVICES, const.MODULE_MESH),
    )
    router = _FakeRouter(pages)
    data = asyncio.run(router_data.collect_router_data(router, _FakeHass(), {}, "M3000"))
    return data, router


def _clients_by_hostname(data: dict) -> dict[str, dict]:
    return {device["hostname"]: device for device in data[const.MODULE_DEVICES][const.SECTION_DEVICE_LIST]}


# --- parser ---------------------------------------------------------------------------------


def test_node_client_macs_from_satellite_device_list() -> None:
    assert parser.parse_mesh_node_client_macs(_fixture("mesh", "node_devlist_living_room.html")) == [
        "02:00:00:00:00:0A"
    ]
    # Dash-separated MACs and a header row are both handled.
    assert parser.parse_mesh_node_client_macs(_fixture("mesh", "node_devlist_upstairs.html")) == [
        "02:00:00:00:00:0B"
    ]


def test_node_client_macs_from_repeater_layout_fixture() -> None:
    """The RE1800 device-list page has the same row shape as a satellite's list."""
    assert parser.parse_mesh_node_client_macs(_fixture("devices", "re1800_devlist.html")) == ["02:00:00:00:00:02"]


@pytest.mark.parametrize("html", ["", None, "<table><tbody></tbody></table>"])
def test_node_client_macs_empty_pages(html) -> None:
    assert parser.parse_mesh_node_client_macs(html) == []


# --- collect_router_data ------------------------------------------------------------------------


def _pages(**overrides: str) -> dict[str, str]:
    pages = {
        MAIN_DEVLIST: _fixture("mesh", "main_devlist.html"),
        MESH_CLIENTS: _mesh_clients_json(),
        _node_devlist_path(LIVING_ROOM): _fixture("mesh", "node_devlist_living_room.html"),
        _node_devlist_path(UPSTAIRS): _fixture("mesh", "node_devlist_upstairs.html"),
    }
    pages.update(overrides)
    return pages


def test_collect_tags_each_client_with_its_mesh_node(monkeypatch) -> None:
    data, router = _collect(monkeypatch, _pages())

    assert _node_devlist_path(LIVING_ROOM) in router.requests
    assert _node_devlist_path(UPSTAIRS) in router.requests

    clients = _clients_by_hostname(data)
    assert clients["Laptop"]["mesh_node"] == "Living Room"
    assert clients["Laptop"]["mesh_node_mac"] == LIVING_ROOM
    assert clients["Smart TV"]["mesh_node"] == "Upstairs"
    assert clients["Smart TV"]["mesh_node_mac"] == UPSTAIRS
    # Not listed by any satellite, and every satellite's list loaded: on the main unit.
    assert clients["Desktop"]["mesh_node"] == "M3000"
    assert "mesh_node_mac" not in clients["Desktop"]

    nodes = data[const.MODULE_MESH]["mesh_devices"]
    assert nodes[LIVING_ROOM]["clients"] == [{"mac": "02:00:00:00:00:0A", "hostname": "Laptop", "ip": "192.0.2.10"}]
    assert nodes[UPSTAIRS]["clients"] == [{"mac": "02:00:00:00:00:0B", "hostname": "Smart TV", "ip": "192.0.2.11"}]


def test_main_unit_uses_its_mesh_name_when_the_router_reports_one(monkeypatch) -> None:
    monkeypatch.setattr(
        router_data,
        "parse_mesh_devices",
        lambda html: {"mesh_count": {"value": 0}, "mesh_devices": {}, "main_router_name": "Hallway"},
    )
    data, _router = _collect(monkeypatch, _pages())

    assert _clients_by_hostname(data)["Desktop"]["mesh_node"] == "Hallway"


def test_failed_satellite_list_leaves_unmatched_clients_without_a_node(monkeypatch) -> None:
    """Never guess "main unit" for a client that might belong to a satellite we could not read."""
    data, _router = _collect(monkeypatch, _pages(**{_node_devlist_path(UPSTAIRS): ""}))

    clients = _clients_by_hostname(data)
    assert clients["Laptop"]["mesh_node"] == "Living Room"
    assert "mesh_node" not in clients["Smart TV"]
    assert "mesh_node" not in clients["Desktop"]
    assert "clients" not in data[const.MODULE_MESH]["mesh_devices"][UPSTAIRS]


def test_offline_satellite_does_not_block_main_unit_assignment(monkeypatch) -> None:
    data, _router = _collect(
        monkeypatch,
        _pages(
            **{
                MESH_CLIENTS: _mesh_clients_json(upstairs_state="disconnected"),
                _node_devlist_path(UPSTAIRS): "",
            }
        ),
    )

    clients = _clients_by_hostname(data)
    assert clients["Laptop"]["mesh_node"] == "Living Room"
    assert clients["Smart TV"]["mesh_node"] == "M3000"
    assert clients["Desktop"]["mesh_node"] == "M3000"


def test_satellite_with_no_clients_gets_an_empty_list(monkeypatch) -> None:
    data, _router = _collect(
        monkeypatch,
        _pages(**{_node_devlist_path(UPSTAIRS): _fixture("mesh", "node_devlist_empty.html")}),
    )

    assert data[const.MODULE_MESH]["mesh_devices"][UPSTAIRS]["clients"] == []
    assert _clients_by_hostname(data)["Smart TV"]["mesh_node"] == "M3000"


def test_without_mesh_no_client_gets_a_node(monkeypatch) -> None:
    monkeypatch.setattr(
        router_data,
        "existing_feature",
        lambda model, module: module == const.MODULE_DEVICES,
    )
    router = _FakeRouter({MAIN_DEVLIST: _fixture("mesh", "main_devlist.html")})
    data = asyncio.run(router_data.collect_router_data(router, _FakeHass(), {}, "WR3000"))

    assert all("mesh_node" not in device for device in data[const.MODULE_DEVICES][const.SECTION_DEVICE_LIST])


# --- entities ---------------------------------------------------------------------------------


def test_device_tracker_exposes_the_mesh_node(monkeypatch) -> None:
    """Runs the device_tracker platform setup on collected data, as Home Assistant would."""
    device_tracker = load_cudy_module("device_tracker")
    data, _router = _collect(monkeypatch, _pages())

    config_entry = SimpleNamespace(
        entry_id="entry123",
        data={"model": "M3000"},
        options={const.OPTIONS_AUTO_ADD_DEVICE_TRACKERS: True},
        title="M3000",
    )
    coordinator = SimpleNamespace(config_entry=config_entry, data=data)
    hass = SimpleNamespace(data={const.DOMAIN: {"entry123": coordinator}})
    monkeypatch.setattr(device_tracker, "known_tracker_clients", lambda hass, config_entry: {})
    monkeypatch.setattr(device_tracker, "async_cleanup_stale_tracker_entities", lambda *args: None)
    monkeypatch.setattr(device_tracker, "async_ensure_client_entity_device", lambda *args: None)

    added = []
    asyncio.run(device_tracker.async_setup_entry(hass, config_entry, lambda entities: added.extend(entities)))

    trackers = {tracker._attr_unique_id: tracker for tracker in added}
    assert trackers["02:00:00:00:00:0A"].extra_state_attributes["mesh_node"] == "Living Room"
    assert trackers["02:00:00:00:00:0A"].extra_state_attributes["mesh_node_mac"] == LIVING_ROOM
    assert trackers["02:00:00:00:00:0C"].extra_state_attributes["mesh_node"] == "M3000"

    # Once the laptop leaves, its tracker must not keep claiming the unit it was on at startup.
    coordinator.data = {
        **data,
        const.MODULE_DEVICES: {
            const.SECTION_DEVICE_LIST: [
                device
                for device in data[const.MODULE_DEVICES][const.SECTION_DEVICE_LIST]
                if device["hostname"] != "Laptop"
            ]
        },
    }
    laptop = trackers["02:00:00:00:00:0A"]
    assert laptop.is_connected is False
    assert "mesh_node" not in laptop.extra_state_attributes
    assert "mesh_node_mac" not in laptop.extra_state_attributes
    assert laptop.extra_state_attributes["hostname"] == "Laptop"


def test_mesh_connected_devices_sensor_lists_the_nodes_clients(monkeypatch) -> None:
    sensor = load_cudy_module("sensor")
    sensor_descriptions = load_cudy_module("sensor_descriptions")
    data, _router = _collect(monkeypatch, _pages())
    coordinator = SimpleNamespace(
        config_entry=SimpleNamespace(entry_id="entry123", data={"model": "M3000"}, title="M3000"),
        data=data,
    )
    node = data[const.MODULE_MESH]["mesh_devices"][LIVING_ROOM]

    connected = sensor.CudyRouterMeshDeviceSensor(
        coordinator, LIVING_ROOM, node, sensor_descriptions.MESH_DEVICE_CONNECTED_SENSOR
    )
    status = sensor.CudyRouterMeshDeviceSensor(
        coordinator, LIVING_ROOM, node, sensor_descriptions.MESH_DEVICE_STATUS_SENSOR
    )

    assert connected.extra_state_attributes["clients"] == [
        {"mac": "02:00:00:00:00:0A", "hostname": "Laptop", "ip": "192.0.2.10"}
    ]
    assert "clients" not in status.extra_state_attributes


# --- debug report ---------------------------------------------------------------------------


def test_debug_report_probes_each_satellite_without_leaking_its_mac(monkeypatch) -> None:
    data, _router = _collect(monkeypatch, _pages())

    paths = debug_report.mesh_node_debug_paths(data)
    assert _node_devlist_path(LIVING_ROOM) in paths
    assert f"admin/network/mesh/client/devstatus?embedded=&client={UPSTAIRS.replace(':', '')}" in paths

    redactor = debug_report.Redactor()
    output = debug_report._parser_output(
        _node_devlist_path(LIVING_ROOM), _fixture("mesh", "node_devlist_living_room.html"), redactor
    )
    assert output == {"client_macs": ["<MAC_1>"]}
    assert "80AFCA000001" not in redactor.text(_node_devlist_path(LIVING_ROOM))


def test_debug_report_redacts_the_mesh_node_name() -> None:
    redacted = debug_report.Redactor().data({"mesh_node": "Living Room", "mesh_node_mac": LIVING_ROOM})
    assert redacted["mesh_node"].startswith("<NAME_")
    assert LIVING_ROOM not in json.dumps(redacted)
