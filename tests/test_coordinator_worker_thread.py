"""Tests for the data update coordinator."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

from tests.module_loader import load_cudy_module


coordinator_module = load_cudy_module("coordinator")


class _RecordingApi:
    """Stands in for CudyRouter and records which thread fetches and parses."""

    def __init__(self) -> None:
        self.threads: dict[str, int] = {}

    async def get_data(self, hass, options, device_model):
        self.threads["parse"] = threading.get_ident()
        page = await hass.async_add_executor_job(self._fetch, "admin/system/status")
        return {"page": page, "options": options, "model": device_model}

    def _fetch(self, path: str) -> str:
        self.threads["fetch"] = threading.get_ident()
        return f"<html>{path}</html>"


class _ThreadedHass:
    """Runs executor jobs in a real worker thread, like Home Assistant does."""

    async def async_add_executor_job(self, func, *args):
        return await asyncio.get_running_loop().run_in_executor(None, func, *args)


def test_update_fetches_and_parses_off_the_event_loop() -> None:
    """Parsing the router pages must not run on (and stall) Home Assistant's event loop."""
    api = _RecordingApi()
    entry = SimpleNamespace(data={"host": "192.168.10.1", "model": "LT300V3"}, options={"scan_interval": 60})
    coordinator = coordinator_module.CudyRouterDataUpdateCoordinator(_ThreadedHass(), entry, api)

    async def run_update():
        return threading.get_ident(), await coordinator._async_update_data()

    loop_thread, data = asyncio.run(run_update())

    assert data == {"page": "<html>admin/system/status</html>", "options": {"scan_interval": 60}, "model": "LT300V3"}
    assert api.threads["parse"] != loop_thread
    assert api.threads["fetch"] == api.threads["parse"]


def test_update_failure_is_reported_as_update_failed() -> None:
    """Errors from the worker thread still surface as UpdateFailed."""

    class _FailingApi:
        async def get_data(self, hass, options, device_model):
            raise RuntimeError("router said no")

    entry = SimpleNamespace(data={"host": "192.168.10.1"}, options={})
    coordinator = coordinator_module.CudyRouterDataUpdateCoordinator(_ThreadedHass(), entry, _FailingApi())

    try:
        asyncio.run(coordinator._async_update_data())
    except coordinator_module.UpdateFailed as err:
        assert "router said no" in str(err)
    else:
        raise AssertionError("UpdateFailed was not raised")


def test_timed_out_refresh_blocks_the_next_one_until_it_finishes(monkeypatch) -> None:
    """A refresh still running after a timeout must not run alongside the next refresh."""
    import time

    monkeypatch.setattr(coordinator_module, "REQUEST_TIMEOUT", 0.2)
    state = {"active": 0, "peak": 0, "calls": 0}
    guard = threading.Lock()

    class _SlowApi:
        async def get_data(self, hass, options, device_model):
            with guard:
                state["calls"] += 1
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            try:
                for _ in range(6):
                    await hass.async_add_executor_job(time.sleep, 0.1)
            finally:
                with guard:
                    state["active"] -= 1
            return {"ok": True}

    entry = SimpleNamespace(data={"host": "192.168.10.1"}, options={})
    coordinator = coordinator_module.CudyRouterDataUpdateCoordinator(_ThreadedHass(), entry, _SlowApi())

    async def run_updates():
        messages = []
        for _ in range(3):
            try:
                await coordinator._async_update_data()
            except coordinator_module.UpdateFailed as err:
                messages.append(str(err))
        # Let the abandoned worker finish, then a fresh refresh must work again.
        await asyncio.sleep(0.8)
        monkeypatch.setattr(coordinator_module, "REQUEST_TIMEOUT", 5)
        return messages, await coordinator._async_update_data()

    messages, final = asyncio.run(run_updates())

    assert state["peak"] == 1
    assert messages[0].startswith("Timeout communicating with router")
    assert any("still running" in message for message in messages[1:])
    assert final == {"ok": True}
