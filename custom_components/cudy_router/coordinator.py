"""Coordinator for Cudy Router integration."""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_MODEL, CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .const import DEFAULT_SCAN_INTERVAL, DOMAIN, normalize_scan_interval
from .router import CertificateMismatchError, CudyRouter

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = 90


class _RefreshStillRunning(Exception):
    """The previous refresh's worker thread has not finished yet."""


class CudyRouterDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Get the latest data from the router."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, api: CudyRouter) -> None:
        """Initialize router data."""
        self.config_entry = entry
        self.host: str = entry.data[CONF_HOST]
        self.api = api
        self.router_device_id: str | None = None
        # A refresh that hits REQUEST_TIMEOUT keeps running in its worker thread
        # (threads cannot be cancelled). This lock stops the next refresh from
        # starting alongside it, so a hung router cannot pile up refreshes that
        # share one login session.
        self._collect_lock = threading.Lock()
        scan_interval = normalize_scan_interval(
            entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        )
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} - {self.host}",
            update_interval=timedelta(seconds=scan_interval),
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Get the latest data from the router."""
        options = dict(self.config_entry.options)
        device_model = self.config_entry.data.get(CONF_MODEL, "default")
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                return await self.hass.async_add_executor_job(
                    self._collect_in_worker_thread, options, device_model
                )
        except TimeoutError as err:
            raise UpdateFailed(f"Timeout communicating with router: {err}") from err
        except _RefreshStillRunning as err:
            _LOGGER.debug("Skipping refresh: the previous one is still running")
            raise UpdateFailed("Previous refresh of the router is still running") from err
        except CertificateMismatchError as err:
            # The router logged the details once already; do not repeat them every refresh.
            raise UpdateFailed(str(err)) from err
        except Exception as err:
            _LOGGER.error(err)
            raise UpdateFailed(f"Error communicating with router: {err}") from err

    def _collect_in_worker_thread(self, options: dict[str, Any], device_model: str) -> dict[str, Any]:
        """Fetch and parse all pages in a worker thread.

        Parsing the router's HTML with BeautifulSoup takes 1-2 s per refresh on slower hosts; run on the
        event loop, it stalls Home Assistant for that long. collect_router_data only needs
        hass.async_add_executor_job, so it runs here on a private event loop with a stand-in that calls
        the blocking functions directly.
        """
        if not self._collect_lock.acquire(blocking=False):
            raise _RefreshStillRunning
        try:
            return asyncio.run(self.api.get_data(_WorkerThreadHass(), options, device_model))
        finally:
            self._collect_lock.release()


class _WorkerThreadHass:
    """Stand-in for hass inside the worker thread: runs blocking calls directly."""

    async def async_add_executor_job(self, target: Any, *args: Any) -> Any:
        """Run the blocking call in the current (worker) thread."""
        return target(*args)
