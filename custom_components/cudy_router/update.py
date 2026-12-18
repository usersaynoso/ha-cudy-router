"""Firmware update entity for Cudy routers (issue #55).

Read-only: it reports whether the router's own online check found newer firmware. Installing
stays in the router's web interface, because a failed firmware flash cannot be undone from here.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.update import UpdateDeviceClass, UpdateEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MODULE_FIRMWARE_UPDATE
from .coordinator import CudyRouterDataUpdateCoordinator
from .device_info import build_router_device_info

# Shown as the latest version when the router reports an update without naming its version.
UNNAMED_UPDATE_VERSION = "Newer firmware available"


def _firmware_data(coordinator: CudyRouterDataUpdateCoordinator) -> dict[str, Any]:
    data = (coordinator.data or {}).get(MODULE_FIRMWARE_UPDATE)
    return data if isinstance(data, dict) else {}


def _value(data: dict[str, Any], key: str) -> Any:
    entry = data.get(key)
    return entry.get("value") if isinstance(entry, dict) else None


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the firmware update entity when the router reports its firmware version."""
    coordinator: CudyRouterDataUpdateCoordinator = hass.data[DOMAIN][config_entry.entry_id]
    entities: list[UpdateEntity] = []
    if _value(_firmware_data(coordinator), "installed_version"):
        entities.append(CudyFirmwareUpdateEntity(coordinator))
    async_add_entities(entities)


class CudyFirmwareUpdateEntity(CoordinatorEntity[CudyRouterDataUpdateCoordinator], UpdateEntity):
    """Reports the router's installed firmware and whether a newer one is available."""

    _attr_has_entity_name = True
    _attr_name = "Firmware"
    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_title = "Cudy router firmware"

    def __init__(self, coordinator: CudyRouterDataUpdateCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}-firmware_update"
        self._attr_device_info = build_router_device_info(coordinator)

    @property
    def installed_version(self) -> str | None:
        return _value(_firmware_data(self.coordinator), "installed_version")

    @property
    def latest_version(self) -> str | None:
        data = _firmware_data(self.coordinator)
        update_available = _value(data, "update_available")
        if update_available is None:
            # No online check has finished yet, so nothing is known about newer firmware.
            return None
        if not update_available:
            return self.installed_version
        return _value(data, "latest_version") or UNNAMED_UPDATE_VERSION

    @property
    def release_summary(self) -> str | None:
        data = _firmware_data(self.coordinator)
        if not _value(data, "update_available"):
            return None
        return _value(data, "latest_text")

    @property
    def release_url(self) -> str | None:
        return f"{self.coordinator.api.base_url}/cgi-bin/luci/admin/system/autoupgrade"
