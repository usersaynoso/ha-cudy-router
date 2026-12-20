"""The Cudy Router integration."""

from __future__ import annotations

import logging
from typing import Any, Final

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_HOST,
    CONF_MODEL,
    CONF_PASSWORD,
    CONF_USERNAME,
    Platform,
)
from homeassistant.core import HomeAssistant, ServiceCall
try:
    from homeassistant.core import SupportsResponse
except ImportError:  # pragma: no cover - older Home Assistant versions
    SupportsResponse = None  # type: ignore[assignment]
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import config_validation as cv

from .const import (
    DOMAIN,
    MODULE_DEVICES,
    OPTIONS_AUTO_ADD_CONNECTED_DEVICES,
    OPTIONS_AUTO_ADD_DEVICE_TRACKERS,
    OPTIONS_CERTIFICATE_FINGERPRINT,
    OPTIONS_DEVICELIST,
    OPTIONS_STRICT_HTTPS,
    OPTIONS_TRACKED_DEVICE_MACS,
    SECTION_DEVICE_LIST,
)
from .coordinator import CudyRouterDataUpdateCoordinator
from .device_info import (
    async_cleanup_stale_client_entities,
    async_cleanup_stale_tracker_entities,
    async_register_router_device,
    known_client_devices,
    known_tracker_clients,
)
from .debug_report import async_generate_debug_report, log_debug_report
from .frontend import async_refresh_frontend
from .device_tracking import (
    configured_device_ids,
    configured_tracked_macs,
    connected_device_lookup,
    is_selected_device,
    manual_allowed_client_macs,
    normalize_mac,
    tracker_allowed_macs,
)
from .model_names import resolve_model_name
from .router import (
    AUTH_FAILURE_CERTIFICATE,
    AUTH_FAILURE_UNREACHABLE,
    CudyRouter,
    cellular_band_request,
)
from .sms import (
    SMS_FOLDERS,
    SmsReceivedTracker,
    SmsUnavailableError,
    async_delete_sms_messages,
    async_get_sms_messages,
    async_send_sms_message,
    coordinator_supports_sms,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: Final[list[Platform]] = [
    Platform.BINARY_SENSOR,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.SELECT,
    Platform.BUTTON,
    Platform.DEVICE_TRACKER,
    Platform.TEXT,
    Platform.UPDATE,
]

# Service constants
SERVICE_REBOOT: Final = "reboot_router"
SERVICE_RESTART_5G: Final = "restart_5g_connection"
SERVICE_SWITCH_BAND: Final = "switch_5g_band"
SERVICE_SET_CELLULAR_BANDS: Final = "set_cellular_bands"
SERVICE_SEND_SMS: Final = "send_sms"
SERVICE_SEND_AT_COMMAND: Final = "send_at_command"
SERVICE_GENERATE_DEBUG_REPORT: Final = "generate_debug_report"
SERVICE_GET_SMS: Final = "get_sms"
SERVICE_DELETE_SMS: Final = "delete_sms"

ATTR_ENTRY_ID: Final = "entry_id"
ATTR_BAND: Final = "band"
ATTR_LTE_BANDS: Final = "lte_bands"
ATTR_NR5G_BANDS: Final = "nr5g_bands"
ATTR_ENABLE: Final = "enable"
ATTR_DISABLE: Final = "disable"
ATTR_PHONE_NUMBER: Final = "phone_number"
ATTR_MESSAGE: Final = "message"
ATTR_COMMAND: Final = "command"
ATTR_INCLUDE_HTML: Final = "include_html"
ATTR_MAX_HTML_CHARS: Final = "max_html_chars"
ATTR_FOLDER: Final = "folder"
ATTR_UNREAD_ONLY: Final = "unread_only"
ATTR_CFG: Final = "cfg"

# Service schemas
SERVICE_REBOOT_SCHEMA: Final = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
    }
)

SERVICE_RESTART_5G_SCHEMA: Final = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
    }
)

SERVICE_SWITCH_BAND_SCHEMA: Final = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Required(ATTR_BAND): cv.string,
    }
)

_BAND_LIST = vol.All(cv.ensure_list, [vol.Coerce(str)])

SERVICE_SET_CELLULAR_BANDS_SCHEMA: Final = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Optional(ATTR_LTE_BANDS): _BAND_LIST,
        vol.Optional(ATTR_NR5G_BANDS): _BAND_LIST,
        vol.Optional(ATTR_ENABLE): _BAND_LIST,
        vol.Optional(ATTR_DISABLE): _BAND_LIST,
    }
)

SERVICE_SEND_SMS_SCHEMA: Final = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Required(ATTR_PHONE_NUMBER): cv.string,
        vol.Required(ATTR_MESSAGE): cv.string,
    }
)

SERVICE_SEND_AT_COMMAND_SCHEMA: Final = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Required(ATTR_COMMAND): cv.string,
    }
)

SERVICE_GENERATE_DEBUG_REPORT_SCHEMA: Final = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Optional(ATTR_INCLUDE_HTML, default=True): cv.boolean,
        vol.Optional(ATTR_MAX_HTML_CHARS, default=3000): vol.All(
            vol.Coerce(int),
            vol.Range(min=0, max=20000),
        ),
    }
)

SERVICE_GET_SMS_SCHEMA: Final = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Optional(ATTR_FOLDER, default="inbox"): vol.In(SMS_FOLDERS),
        vol.Optional(ATTR_UNREAD_ONLY, default=False): cv.boolean,
    }
)

SERVICE_DELETE_SMS_SCHEMA: Final = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Required(ATTR_CFG): vol.All(cv.ensure_list, [cv.string]),
    }
)


MIGRATION_VERSION: Final = 3


def _normalize_host(host: str) -> str:
    """Normalize a host to include scheme and no trailing slash."""
    host = host.strip()
    if not host.startswith(("http://", "https://")):
        host = f"https://{host}"
    return host.rstrip("/")


CudyRouterConfigEntry = ConfigEntry[CudyRouterDataUpdateCoordinator]


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate old config entries to the latest schema."""
    if entry.version > MIGRATION_VERSION:
        _LOGGER.error(
            "Config entry version %s is newer than supported version %s",
            entry.version,
            MIGRATION_VERSION,
        )
        return False

    if entry.version in (1, 2):
        new_data = dict(entry.data)
        host = new_data.get(CONF_HOST)
        if isinstance(host, str):
            new_data[CONF_HOST] = _normalize_host(host)
        new_data[CONF_MODEL] = resolve_model_name(new_data.get(CONF_MODEL))

        hass.config_entries.async_update_entry(
            entry,
            data=new_data,
            version=MIGRATION_VERSION,
        )
        _LOGGER.info(
            "Migrated %s config entry from version %s to %s",
            DOMAIN,
            entry.version,
            MIGRATION_VERSION,
        )

    return True


async def async_setup_entry(hass: HomeAssistant, entry: CudyRouterConfigEntry) -> bool:
    """Set up Cudy Router from a config entry."""
    data = entry.data
    try:
        api = CudyRouter(
            hass,
            data[CONF_HOST],
            data[CONF_USERNAME],
            data[CONF_PASSWORD],
            data.get(CONF_MODEL, "default"),
            strict_https=bool(entry.options.get(OPTIONS_STRICT_HTTPS, False)),
            certificate_fingerprint=entry.options.get(OPTIONS_CERTIFICATE_FINGERPRINT),
        )
    except ValueError as err:
        # Only a hand-edited config entry can hold a malformed fingerprint. Refuse to
        # connect rather than silently dropping the pin.
        raise ConfigEntryNotReady(
            "The saved HTTPS certificate fingerprint is not a valid SHA-256 fingerprint. "
            "Correct it in the integration's Configure options"
        ) from err

    # Verify we can authenticate
    try:
        authenticated = await hass.async_add_executor_job(api.authenticate)
    except Exception as err:
        raise ConfigEntryNotReady(
            f"Unable to connect to router at {data[CONF_HOST]}"
        ) from err

    if not authenticated:
        failure = getattr(api, "last_auth_failure", None)
        if failure == AUTH_FAILURE_CERTIFICATE:
            # Keep retrying: the entry recovers by itself once the fingerprint is updated.
            raise ConfigEntryNotReady(api.certificate_mismatch_message())
        if failure == AUTH_FAILURE_UNREACHABLE:
            # No HTTP answer at all is a network problem, not a bad password:
            # let Home Assistant retry instead of demanding new credentials.
            raise ConfigEntryNotReady(
                f"Unable to reach router at {data[CONF_HOST]}"
            )
        raise ConfigEntryAuthFailed("Invalid authentication credentials")

    coordinator = CudyRouterDataUpdateCoordinator(hass, entry, api)
    await coordinator.async_config_entry_first_refresh()

    coordinator.router_device_id = async_register_router_device(hass, coordinator)
    entry.runtime_data = coordinator
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if coordinator_supports_sms(coordinator):
        _async_track_received_sms(hass, entry, coordinator)

    # Register services
    await _async_setup_services(hass)
    await async_refresh_frontend(hass)

    # Reload entry when options are updated
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    return True


def _async_track_received_sms(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: CudyRouterDataUpdateCoordinator,
) -> None:
    """Fire cudy_router_sms_received for new inbox messages after each poll."""
    tracker = SmsReceivedTracker(hass, coordinator)

    def _schedule_check() -> None:
        if tracker.needs_check():
            entry.async_create_background_task(
                hass,
                tracker.async_check(),
                f"{DOMAIN} sms received check",
            )

    entry.async_on_unload(coordinator.async_add_listener(_schedule_check))
    # Record the messages already in the inbox so they are not reported as new.
    _schedule_check()


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle options update."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    connected_devices = []
    if coordinator is not None and getattr(coordinator, "data", None):
        connected_devices = [
            device
            for device in coordinator.data.get(MODULE_DEVICES, {}).get(
                SECTION_DEVICE_LIST,
                [],
            )
            if isinstance(device, dict)
        ]

    if entry.options.get(OPTIONS_AUTO_ADD_CONNECTED_DEVICES, True):
        allowed_client_macs = set(connected_device_lookup(connected_devices))
    else:
        allowed_client_macs = manual_allowed_client_macs(
            connected_devices=connected_devices,
            device_list=entry.options.get(OPTIONS_DEVICELIST),
            known_clients=known_client_devices(hass, entry),
        )

    # An empty client list under automatic adding means the device page failed to load
    # (a router always lists at least HA's own connection), so do not treat every
    # client as gone and delete their entities; the next reload will recreate nothing.
    if allowed_client_macs or not entry.options.get(OPTIONS_AUTO_ADD_CONNECTED_DEVICES, True):
        async_cleanup_stale_client_entities(
            hass,
            entry,
            Platform.SENSOR.value,
            allowed_client_macs,
        )
        async_cleanup_stale_client_entities(
            hass,
            entry,
            Platform.SWITCH.value,
            allowed_client_macs,
        )

    known_trackers = known_tracker_clients(hass, entry)
    tracker_options_configured = (
        OPTIONS_AUTO_ADD_DEVICE_TRACKERS in entry.options
        or OPTIONS_TRACKED_DEVICE_MACS in entry.options
    )
    legacy_tracked_macs = set(known_trackers)
    if not entry.options.get(OPTIONS_AUTO_ADD_CONNECTED_DEVICES, True):
        selected_ids = configured_device_ids(entry.options.get(OPTIONS_DEVICELIST))
        legacy_tracked_macs.update(
            normalize_mac(device.get("mac"))
            for device in connected_devices
            if is_selected_device(device, selected_ids) and normalize_mac(device.get("mac"))
        )

    async_cleanup_stale_tracker_entities(
        hass,
        entry,
        Platform.DEVICE_TRACKER.value,
        tracker_allowed_macs(
            auto_add_device_trackers=entry.options.get(
                OPTIONS_AUTO_ADD_DEVICE_TRACKERS,
                False,
            ),
            connected_devices=connected_devices,
            tracked_device_macs=configured_tracked_macs(
                entry.options.get(OPTIONS_TRACKED_DEVICE_MACS)
            ),
            legacy_tracked_macs=legacy_tracked_macs,
            tracker_options_configured=tracker_options_configured,
        ),
    )
    await hass.config_entries.async_reload(entry.entry_id)


def _get_coordinator(
    hass: HomeAssistant, entry_id: str | None
) -> CudyRouterDataUpdateCoordinator | None:
    """Get coordinator for the given entry_id or the first one if not specified."""
    if entry_id:
        return hass.data[DOMAIN].get(entry_id)
    # Return the first coordinator if no entry_id specified
    coordinators = hass.data.get(DOMAIN, {})
    if coordinators:
        return next(iter(coordinators.values()))
    return None


async def _async_setup_services(hass: HomeAssistant) -> None:
    """Set up services for Cudy Router integration."""

    async def handle_reboot(call: ServiceCall) -> None:
        """Handle the reboot service call."""
        coordinator = _get_coordinator(hass, call.data.get(ATTR_ENTRY_ID))
        if not coordinator:
            _LOGGER.error("No Cudy Router coordinator found")
            return
        await hass.async_add_executor_job(coordinator.api.reboot_router)

    async def handle_restart_5g(call: ServiceCall) -> None:
        """Handle the restart 5G service call."""
        coordinator = _get_coordinator(hass, call.data.get(ATTR_ENTRY_ID))
        if not coordinator:
            _LOGGER.error("No Cudy Router coordinator found")
            return
        await hass.async_add_executor_job(coordinator.api.restart_5g_connection)

    async def handle_switch_band(call: ServiceCall) -> None:
        """Handle the switch band service call."""
        coordinator = _get_coordinator(hass, call.data.get(ATTR_ENTRY_ID))
        if not coordinator:
            _LOGGER.error("No Cudy Router coordinator found")
            return
        band = call.data[ATTR_BAND]
        await hass.async_add_executor_job(coordinator.api.switch_5g_band, band)

    async def handle_set_cellular_bands(call: ServiceCall) -> None:
        """Change several allowed LTE/5G bands with one Save & Apply."""
        coordinator = _get_coordinator(hass, call.data.get(ATTR_ENTRY_ID))
        if not coordinator:
            raise HomeAssistantError("No Cudy Router coordinator found")
        try:
            selections, changes = cellular_band_request(
                lte_bands=call.data.get(ATTR_LTE_BANDS),
                nr5g_bands=call.data.get(ATTR_NR5G_BANDS),
                enable=call.data.get(ATTR_ENABLE),
                disable=call.data.get(ATTR_DISABLE),
            )
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
        status, message = await hass.async_add_executor_job(
            lambda: coordinator.api.update_cellular_bands(
                selections=selections,
                changes=changes,
            )
        )
        if status not in (200, 302):
            raise HomeAssistantError(f"Could not change cellular bands: {message}")
        await coordinator.async_request_refresh()

    async def handle_send_sms(call: ServiceCall) -> None:
        """Handle the send SMS service call."""
        coordinator = _get_coordinator(hass, call.data.get(ATTR_ENTRY_ID))
        if not coordinator:
            _LOGGER.error("No Cudy Router coordinator found")
            return
        if not coordinator_supports_sms(coordinator):
            raise HomeAssistantError("The selected Cudy Router does not support SMS")
        phone = call.data[ATTR_PHONE_NUMBER]
        message = call.data[ATTR_MESSAGE]
        result = await async_send_sms_message(hass, coordinator, phone, message)
        if not result["success"]:
            raise HomeAssistantError(result["message"])

    async def handle_send_at_command(call: ServiceCall) -> None:
        """Handle the send AT command service call."""
        coordinator = _get_coordinator(hass, call.data.get(ATTR_ENTRY_ID))
        if not coordinator:
            _LOGGER.error("No Cudy Router coordinator found")
            return
        command = call.data[ATTR_COMMAND]
        result = await hass.async_add_executor_job(
            coordinator.api.send_at_command, command
        )
        _LOGGER.info("AT command '%s' result: %s", command, result)

    def _sms_coordinator(call: ServiceCall) -> CudyRouterDataUpdateCoordinator:
        coordinator = _get_coordinator(hass, call.data.get(ATTR_ENTRY_ID))
        if not coordinator:
            raise HomeAssistantError("No Cudy Router coordinator found")
        if not coordinator_supports_sms(coordinator):
            raise HomeAssistantError("The selected Cudy Router does not support SMS")
        return coordinator

    async def handle_get_sms(call: ServiceCall) -> dict[str, Any]:
        """Return SMS messages with their full text."""
        coordinator = _sms_coordinator(call)
        try:
            return await async_get_sms_messages(
                hass,
                coordinator,
                call.data[ATTR_FOLDER],
                call.data[ATTR_UNREAD_ONLY],
            )
        except SmsUnavailableError as err:
            raise HomeAssistantError(str(err)) from err

    async def handle_delete_sms(call: ServiceCall) -> dict[str, Any]:
        """Delete one or more SMS messages by cfg id."""
        coordinator = _sms_coordinator(call)
        result = await async_delete_sms_messages(hass, coordinator, call.data[ATTR_CFG])
        if result["failed"]:
            details = ", ".join(f"{item['cfg']}: {item['message']}" for item in result["failed"])
            raise HomeAssistantError(f"Could not delete SMS ({details})")
        return result

    async def handle_generate_debug_report(call: ServiceCall) -> dict[str, str]:
        """Handle the generate debug report service call."""
        coordinator = _get_coordinator(hass, call.data.get(ATTR_ENTRY_ID))
        if not coordinator:
            raise HomeAssistantError("No Cudy Router coordinator found")

        report = await async_generate_debug_report(
            hass,
            coordinator,
            include_html=call.data.get(ATTR_INCLUDE_HTML, True),
            max_html_chars=call.data.get(ATTR_MAX_HTML_CHARS, 3000),
        )
        log_debug_report(report)
        return {"report": report}

    def _register_service_once(
        service: str,
        handler,
        schema: vol.Schema,
        *,
        supports_response=None,
    ) -> None:
        """Register a service only when it is not already present."""
        if hass.services.has_service(DOMAIN, service):
            return
        kwargs: dict[str, Any] = {"schema": schema}
        if supports_response is not None and SupportsResponse is not None:
            kwargs["supports_response"] = supports_response
        hass.services.async_register(DOMAIN, service, handler, **kwargs)

    _register_service_once(
        SERVICE_REBOOT,
        handle_reboot,
        SERVICE_REBOOT_SCHEMA,
    )

    _register_service_once(
        SERVICE_RESTART_5G,
        handle_restart_5g,
        SERVICE_RESTART_5G_SCHEMA,
    )

    _register_service_once(
        SERVICE_SWITCH_BAND,
        handle_switch_band,
        SERVICE_SWITCH_BAND_SCHEMA,
    )

    _register_service_once(
        SERVICE_SET_CELLULAR_BANDS,
        handle_set_cellular_bands,
        SERVICE_SET_CELLULAR_BANDS_SCHEMA,
    )

    _register_service_once(
        SERVICE_SEND_SMS,
        handle_send_sms,
        SERVICE_SEND_SMS_SCHEMA,
    )

    _register_service_once(
        SERVICE_SEND_AT_COMMAND,
        handle_send_at_command,
        SERVICE_SEND_AT_COMMAND_SCHEMA,
    )

    _register_service_once(
        SERVICE_GET_SMS,
        handle_get_sms,
        SERVICE_GET_SMS_SCHEMA,
        supports_response=SupportsResponse.ONLY if SupportsResponse is not None else None,
    )

    _register_service_once(
        SERVICE_DELETE_SMS,
        handle_delete_sms,
        SERVICE_DELETE_SMS_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL if SupportsResponse is not None else None,
    )

    _register_service_once(
        SERVICE_GENERATE_DEBUG_REPORT,
        handle_generate_debug_report,
        SERVICE_GENERATE_DEBUG_REPORT_SCHEMA,
        supports_response=SupportsResponse.ONLY if SupportsResponse is not None else None,
    )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data[DOMAIN].pop(entry.entry_id)
        await async_refresh_frontend(hass)
        # Unregister services if no more entries
        if not hass.data[DOMAIN]:
            del hass.data[DOMAIN]
            for service in (
                SERVICE_REBOOT,
                SERVICE_RESTART_5G,
                SERVICE_SWITCH_BAND,
                SERVICE_SET_CELLULAR_BANDS,
                SERVICE_SEND_SMS,
                SERVICE_SEND_AT_COMMAND,
                SERVICE_GENERATE_DEBUG_REPORT,
            ):
                hass.services.async_remove(DOMAIN, service)
    return unload_ok
