"""Config flow for Cudy Router integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import (
    CONF_HOST,
    CONF_MODEL,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    CONF_USERNAME,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector

from .const import (
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    MODULE_DEVICES,
    MODULE_SMS,
    OPTIONS_AUTO_ADD_CONNECTED_DEVICES,
    OPTIONS_AUTO_ADD_DEVICE_TRACKERS,
    OPTIONS_CERTIFICATE_FINGERPRINT,
    OPTIONS_DEVICELIST,
    OPTIONS_SHOW_SMS_PANEL_IN_SIDEBAR,
    OPTIONS_STRICT_HTTPS,
    OPTIONS_TRACK_GUEST_NETWORK,
    OPTIONS_TRACKED_DEVICE_MACS,
    SECTION_DEVICE_LIST,
    normalize_scan_interval,
)
from .device_info import known_client_devices
from .device_tracking import (
    configured_tracked_macs,
    eligible_manual_picker_devices,
    eligible_tracker_picker_devices,
    manual_allowed_client_macs,
    next_options_flow_step,
    tracker_picker_options,
)
from .features import supports_sms_feature
from .model_names import resolve_model_name
from .router import (
    AUTH_FAILURE_CERTIFICATE,
    AUTH_FAILURE_NO_LOGIN_FORM,
    AUTH_FAILURE_UNREACHABLE,
    CudyRouter,
    fetch_certificate_fingerprint,
    normalize_certificate_fingerprint,
)

_LOGGER = logging.getLogger(__name__)

SECURITY_OPTION_KEYS = (OPTIONS_STRICT_HTTPS, OPTIONS_CERTIFICATE_FINGERPRINT)
# Shown in the mismatch error when the router's certificate could not be read at all.
UNKNOWN_FINGERPRINT = "-"

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST, default="192.168.10.1"): str,
        vol.Required(CONF_USERNAME, default="admin"): str,
        vol.Required(CONF_PASSWORD): str,
        vol.Optional(OPTIONS_STRICT_HTTPS, default=False): bool,
        vol.Optional(OPTIONS_CERTIFICATE_FINGERPRINT): str,
    }
)


def _normalize_host(host: str) -> str:
    """Normalize the host URL to ensure https:// prefix."""
    host = host.strip()
    if not host.startswith(("http://", "https://")):
        host = f"https://{host}"
    return host.rstrip("/")


def security_options_from_input(
    user_input: dict[str, Any],
    *,
    default_strict_https: bool = False,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Return the strict HTTPS and fingerprint options from a form, plus any field errors.

    Home Assistant leaves an emptied optional text box out of the submitted form, so a
    missing fingerprint means "no pin" rather than "keep the old one".
    """
    errors: dict[str, str] = {}
    fingerprint = ""
    try:
        fingerprint = normalize_certificate_fingerprint(user_input.get(OPTIONS_CERTIFICATE_FINGERPRINT)) or ""
    except ValueError:
        errors[OPTIONS_CERTIFICATE_FINGERPRINT] = "invalid_fingerprint"
    return (
        {
            OPTIONS_STRICT_HTTPS: bool(user_input.get(OPTIONS_STRICT_HTTPS, default_strict_https)),
            OPTIONS_CERTIFICATE_FINGERPRINT: fingerprint,
        },
        errors,
    )


def entry_security_options(entry: ConfigEntry) -> dict[str, Any]:
    """Return the connection security options saved on a config entry."""
    return {
        OPTIONS_STRICT_HTTPS: bool(entry.options.get(OPTIONS_STRICT_HTTPS, False)),
        OPTIONS_CERTIFICATE_FINGERPRINT: entry.options.get(OPTIONS_CERTIFICATE_FINGERPRINT) or "",
    }


def _security_error(err: HomeAssistantError) -> tuple[str, dict[str, str]]:
    """Map a connection-security failure to a form error and its placeholders."""
    if isinstance(err, CertificateMismatch):
        return "certificate_mismatch", {"presented_fingerprint": err.presented_fingerprint or UNKNOWN_FINGERPRINT}
    return "strict_https_unreachable", {}


async def validate_input(
    hass: HomeAssistant,
    data: dict[str, Any],
    security: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Validate the user input allows us to connect.

    Data has the keys from STEP_USER_DATA_SCHEMA with values provided by the user. Security holds the
    strict HTTPS and certificate fingerprint options to connect with; without it the router is
    reached the way earlier releases did.
    """
    security = security or {}
    strict_https = bool(security.get(OPTIONS_STRICT_HTTPS, False))
    host = _normalize_host(data[CONF_HOST])
    router = CudyRouter(
        hass,
        host,
        data[CONF_USERNAME],
        data[CONF_PASSWORD],
        strict_https=strict_https,
        certificate_fingerprint=security.get(OPTIONS_CERTIFICATE_FINGERPRINT) or None,
    )

    try:
        device_model: str = await hass.async_add_executor_job(router.get_model)
    except Exception as err:
        _LOGGER.exception("Error connecting to router: %s", err)
        raise CannotConnect from err

    device_model = resolve_model_name(device_model)

    try:
        authenticated = await hass.async_add_executor_job(router.authenticate)
    except Exception as err:
        _LOGGER.exception("Error connecting to router: %s", err)
        raise CannotConnect from err

    if not authenticated:
        failure = getattr(router, "last_auth_failure", None)
        if failure == AUTH_FAILURE_CERTIFICATE:
            presented = router.presented_certificate_fingerprint or await hass.async_add_executor_job(
                fetch_certificate_fingerprint, router.base_url
            )
            raise CertificateMismatch(presented)
        if failure == AUTH_FAILURE_UNREACHABLE and strict_https:
            _LOGGER.warning(
                "Could not reach the router at %s over HTTPS, and strict HTTPS stops the "
                "integration trying plain HTTP. Check HTTPS is turned on in the router's web interface",
                router.base_url,
            )
            raise StrictHttpsUnreachable
        if failure == AUTH_FAILURE_UNREACHABLE:
            _LOGGER.warning(
                "Could not reach the router at %s over HTTPS or HTTP. Check that "
                "Home Assistant can reach that address from its own network",
                host,
            )
            raise CannotConnect
        if failure == AUTH_FAILURE_NO_LOGIN_FORM:
            _LOGGER.warning(
                "The router at %s answered, but no Cudy login page was found there "
                "and the fallback login was refused. Check the address points at "
                "the router's web interface",
                host,
            )
        else:
            _LOGGER.warning(
                "The router at %s refused the login. Check the username and "
                "password work in the router's own web page from another device",
                host,
            )
        raise InvalidAuth

    # Default title to "Cudy Router"
    return {"title": "Cudy Router", "host": router.base_url, "device_model": device_model}


def _connected_devices(hass: HomeAssistant, config_entry: ConfigEntry) -> list[dict[str, Any]]:
    """Return connected devices from the active coordinator, if available."""
    coordinator = hass.data.get(DOMAIN, {}).get(config_entry.entry_id)
    if coordinator is None or not getattr(coordinator, "data", None):
        return []

    devices = coordinator.data.get(MODULE_DEVICES, {}).get(SECTION_DEVICE_LIST, [])
    return [device for device in devices if isinstance(device, dict)]


class CudyRouterConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Cudy Router."""

    VERSION = 3

    def __init__(self) -> None:
        """Initialize config flow."""
        self._reauth_entry: ConfigEntry | None = None

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> OptionsFlow:
        """Get the options flow for this handler."""
        return CudyRouterOptionsFlowHandler(config_entry)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {"presented_fingerprint": UNKNOWN_FINGERPRINT}

        if user_input is not None:
            security, errors = security_options_from_input(user_input)
            info: dict[str, str] | None = None
            if not errors:
                try:
                    info = await validate_input(self.hass, user_input, security)
                except (CertificateMismatch, StrictHttpsUnreachable) as err:
                    errors["base"], extra = _security_error(err)
                    placeholders.update(extra)
                except CannotConnect:
                    errors["base"] = "cannot_connect"
                except InvalidAuth:
                    errors["base"] = "invalid_auth"
                except Exception:
                    _LOGGER.exception("Unexpected exception")
                    errors["base"] = "unknown"
            if info is not None:
                # The security settings live in options so the options flow can change them.
                entry_data = {key: value for key, value in user_input.items() if key not in SECURITY_OPTION_KEYS}
                entry_data[CONF_HOST] = info["host"]
                await self.async_set_unique_id(info["host"])
                self._abort_if_unique_id_configured()
                entry_data[CONF_MODEL] = info["device_model"]
                return self.async_create_entry(
                    title=info["title"],
                    data=entry_data,
                    options={
                        OPTIONS_AUTO_ADD_CONNECTED_DEVICES: False,
                        OPTIONS_AUTO_ADD_DEVICE_TRACKERS: False,
                        OPTIONS_TRACKED_DEVICE_MACS: [],
                        **security,
                    },
                )

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Handle reauthentication flow."""
        del entry_data
        entry_id = self.context.get("entry_id")
        if entry_id is None:
            return self.async_abort(reason="unknown")

        self._reauth_entry = self.hass.config_entries.async_get_entry(entry_id)
        if self._reauth_entry is None:
            return self.async_abort(reason="unknown")

        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm and process updated credentials."""
        if self._reauth_entry is None:
            return self.async_abort(reason="unknown")

        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {"presented_fingerprint": UNKNOWN_FINGERPRINT}
        current_data = dict(self._reauth_entry.data)

        if user_input is not None:
            updated_data = dict(current_data)
            updated_data[CONF_USERNAME] = user_input[CONF_USERNAME]
            updated_data[CONF_PASSWORD] = user_input[CONF_PASSWORD]

            try:
                info = await validate_input(
                    self.hass,
                    updated_data,
                    entry_security_options(self._reauth_entry),
                )
            except (CertificateMismatch, StrictHttpsUnreachable) as err:
                errors["base"], extra = _security_error(err)
                placeholders.update(extra)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except Exception:
                _LOGGER.exception("Unexpected exception during reauth")
                errors["base"] = "unknown"
            else:
                updated_data[CONF_HOST] = info["host"]
                updated_data[CONF_MODEL] = info["device_model"]
                self.hass.config_entries.async_update_entry(
                    self._reauth_entry,
                    data=updated_data,
                )
                await self.hass.config_entries.async_reload(
                    self._reauth_entry.entry_id
                )
                return self.async_abort(reason="reauth_successful")

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_USERNAME,
                        default=current_data.get(CONF_USERNAME, "admin"),
                    ): str,
                    vol.Required(CONF_PASSWORD): str,
                }
            ),
            errors=errors,
            description_placeholders=placeholders,
        )


class CudyRouterOptionsFlowHandler(OptionsFlow):
    """Handle Cudy Router options flow."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        """Initialize options flow."""
        # Home Assistant now exposes `config_entry` as read-only on options
        # flows, so store our reference under a private attribute.
        self._config_entry = config_entry
        self._pending_options: dict[str, Any] | None = None

    def _default_pending_options(self) -> dict[str, Any]:
        """Return options state used to drive the multi-step flow."""
        options = self._config_entry.options
        pending = {
            OPTIONS_AUTO_ADD_CONNECTED_DEVICES: options.get(
                OPTIONS_AUTO_ADD_CONNECTED_DEVICES,
                True,
            ),
            OPTIONS_DEVICELIST: options.get(OPTIONS_DEVICELIST, []),
            OPTIONS_AUTO_ADD_DEVICE_TRACKERS: options.get(
                OPTIONS_AUTO_ADD_DEVICE_TRACKERS,
                False,
            ),
            OPTIONS_TRACKED_DEVICE_MACS: options.get(OPTIONS_TRACKED_DEVICE_MACS, []),
            OPTIONS_TRACK_GUEST_NETWORK: options.get(OPTIONS_TRACK_GUEST_NETWORK, False),
            CONF_SCAN_INTERVAL: normalize_scan_interval(
                options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            ),
            **entry_security_options(self._config_entry),
        }
        if self._supports_sms():
            pending[OPTIONS_SHOW_SMS_PANEL_IN_SIDEBAR] = options.get(
                OPTIONS_SHOW_SMS_PANEL_IN_SIDEBAR,
                True,
            )
        return pending

    def _supports_sms(self) -> bool:
        """Return whether this config entry supports SMS-specific options."""
        coordinator = self.hass.data.get(DOMAIN, {}).get(self._config_entry.entry_id)
        return supports_sms_feature(
            self._config_entry.data.get(CONF_MODEL),
            getattr(coordinator, "data", None),
        )

    def _pending_options_state(self) -> dict[str, Any]:
        """Return the in-progress options payload."""
        if self._pending_options is None:
            self._pending_options = self._default_pending_options()
        return self._pending_options

    def _next_step(self, *, after_manual_devices: bool = False) -> str | None:
        """Return the next step id for the current pending options."""
        pending_options = self._pending_options_state()
        return next_options_flow_step(
            auto_add_connected_devices=pending_options.get(
                OPTIONS_AUTO_ADD_CONNECTED_DEVICES,
                True,
            ),
            auto_add_device_trackers=pending_options.get(
                OPTIONS_AUTO_ADD_DEVICE_TRACKERS,
                False,
            ),
            after_manual_devices=after_manual_devices,
        )

    def _async_create_entry_from_pending_options(self) -> ConfigFlowResult:
        """Persist the current pending options without altering skipped fields."""
        return self.async_create_entry(
            title="",
            data=dict(self._pending_options_state()),
        )

    @staticmethod
    def _multi_select_dropdown(
        options: list[selector.SelectOptionDict],
    ) -> selector.SelectSelector:
        """Return a consistent multi-select dropdown selector."""
        return selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=options,
                multiple=True,
                mode=selector.SelectSelectorMode.DROPDOWN,
            )
        )

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage base connected-device, polling and connection security options."""
        options = self._config_entry.options
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {"presented_fingerprint": UNKNOWN_FINGERPRINT}

        if user_input is not None:
            current_security = entry_security_options(self._config_entry)
            security, errors = security_options_from_input(
                user_input,
                default_strict_https=current_security[OPTIONS_STRICT_HTTPS],
            )
            if not errors and security != current_security:
                # Prove the new settings reach the router before saving them, so a mistyped
                # fingerprint shows here instead of taking the integration offline.
                try:
                    await validate_input(self.hass, dict(self._config_entry.data), security)
                except (CertificateMismatch, StrictHttpsUnreachable) as err:
                    errors["base"], extra = _security_error(err)
                    placeholders.update(extra)
                except CannotConnect:
                    errors["base"] = "cannot_connect"
                except InvalidAuth:
                    errors["base"] = "invalid_auth"
                except Exception:
                    _LOGGER.exception("Unexpected exception while checking connection security options")
                    errors["base"] = "unknown"

        if user_input is not None and not errors:
            self._pending_options = self._default_pending_options()
            self._pending_options.update(security)
            self._pending_options[OPTIONS_AUTO_ADD_CONNECTED_DEVICES] = user_input.get(
                OPTIONS_AUTO_ADD_CONNECTED_DEVICES,
                options.get(OPTIONS_AUTO_ADD_CONNECTED_DEVICES, True),
            )
            self._pending_options[OPTIONS_AUTO_ADD_DEVICE_TRACKERS] = user_input.get(
                OPTIONS_AUTO_ADD_DEVICE_TRACKERS,
                options.get(OPTIONS_AUTO_ADD_DEVICE_TRACKERS, False),
            )
            self._pending_options[CONF_SCAN_INTERVAL] = normalize_scan_interval(
                user_input.get(
                    CONF_SCAN_INTERVAL,
                    options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                )
            )
            self._pending_options[OPTIONS_TRACK_GUEST_NETWORK] = user_input.get(
                OPTIONS_TRACK_GUEST_NETWORK,
                options.get(OPTIONS_TRACK_GUEST_NETWORK, False),
            )
            if self._supports_sms():
                self._pending_options[OPTIONS_SHOW_SMS_PANEL_IN_SIDEBAR] = user_input.get(
                    OPTIONS_SHOW_SMS_PANEL_IN_SIDEBAR,
                    options.get(OPTIONS_SHOW_SMS_PANEL_IN_SIDEBAR, True),
                )

            next_step = self._next_step()
            if next_step == "manual_devices":
                return await self.async_step_manual_devices()
            if next_step == "trackers":
                return await self.async_step_trackers()
            return self._async_create_entry_from_pending_options()

        schema_fields: dict[Any, Any] = {
            vol.Optional(OPTIONS_AUTO_ADD_CONNECTED_DEVICES): selector.BooleanSelector(),
            vol.Optional(OPTIONS_AUTO_ADD_DEVICE_TRACKERS): selector.BooleanSelector(),
            vol.Optional(OPTIONS_TRACK_GUEST_NETWORK): selector.BooleanSelector(),
            vol.Optional(CONF_SCAN_INTERVAL): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    mode=selector.NumberSelectorMode.BOX,
                    unit_of_measurement="seconds",
                    min=MIN_SCAN_INTERVAL,
                    max=MAX_SCAN_INTERVAL,
                    step=5,
                ),
            ),
        }
        if self._supports_sms():
            schema_fields[vol.Optional(OPTIONS_SHOW_SMS_PANEL_IN_SIDEBAR)] = (
                selector.BooleanSelector()
            )
        schema_fields[vol.Optional(OPTIONS_STRICT_HTTPS)] = selector.BooleanSelector()
        schema_fields[vol.Optional(OPTIONS_CERTIFICATE_FINGERPRINT)] = selector.TextSelector()

        schema = vol.Schema(schema_fields)

        suggested_values = {
            OPTIONS_AUTO_ADD_CONNECTED_DEVICES: options.get(
                OPTIONS_AUTO_ADD_CONNECTED_DEVICES,
                True,
            ),
            OPTIONS_AUTO_ADD_DEVICE_TRACKERS: options.get(
                OPTIONS_AUTO_ADD_DEVICE_TRACKERS,
                False,
            ),
            OPTIONS_TRACK_GUEST_NETWORK: options.get(OPTIONS_TRACK_GUEST_NETWORK, False),
            CONF_SCAN_INTERVAL: normalize_scan_interval(
                options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            ),
        }
        if self._supports_sms():
            suggested_values[OPTIONS_SHOW_SMS_PANEL_IN_SIDEBAR] = options.get(
                OPTIONS_SHOW_SMS_PANEL_IN_SIDEBAR,
                True,
            )
        suggested_values.update(entry_security_options(self._config_entry))
        if user_input is not None:
            # Showing the form again after an error: keep what was typed, including an emptied
            # fingerprint box (Home Assistant leaves that out of the submitted form).
            suggested_values.update(user_input)
            suggested_values[OPTIONS_CERTIFICATE_FINGERPRINT] = user_input.get(OPTIONS_CERTIFICATE_FINGERPRINT, "")

        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                schema,
                suggested_values,
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_manual_devices(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage manual connected-device selections."""
        pending_options = self._pending_options_state()

        if pending_options.get(OPTIONS_AUTO_ADD_CONNECTED_DEVICES, True):
            next_step = self._next_step()
            if next_step == "trackers":
                return await self.async_step_trackers()
            return self._async_create_entry_from_pending_options()

        connected_devices = _connected_devices(self.hass, self._config_entry)
        known_clients = known_client_devices(self.hass, self._config_entry)
        stored_manual_macs = manual_allowed_client_macs(
            connected_devices=connected_devices,
            device_list=pending_options.get(OPTIONS_DEVICELIST),
            known_clients=known_clients,
        )
        manual_device_names = {
            normalized_mac: known_clients.get(normalized_mac, {}).get("name")
            for normalized_mac in stored_manual_macs
        }
        manual_device_options = [
            selector.SelectOptionDict(label=option["label"], value=option["value"])
            for option in tracker_picker_options(
                eligible_manual_picker_devices(connected_devices),
                manual_device_names,
            )
        ]

        if user_input is not None:
            self._pending_options[OPTIONS_DEVICELIST] = sorted(
                configured_tracked_macs(user_input.get(OPTIONS_DEVICELIST))
            )
            next_step = self._next_step(after_manual_devices=True)
            if next_step == "trackers":
                return await self.async_step_trackers()
            return self._async_create_entry_from_pending_options()

        schema = vol.Schema(
            {
                vol.Optional(OPTIONS_DEVICELIST): self._multi_select_dropdown(
                    manual_device_options
                ),
            }
        )

        return self.async_show_form(
            step_id="manual_devices",
            data_schema=self.add_suggested_values_to_schema(
                schema,
                {
                    OPTIONS_DEVICELIST: sorted(stored_manual_macs),
                },
            ),
        )

    async def async_step_trackers(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage tracker selection options."""
        pending_options = self._pending_options_state()
        if pending_options.get(OPTIONS_AUTO_ADD_DEVICE_TRACKERS, False):
            return self._async_create_entry_from_pending_options()

        known_clients = known_client_devices(self.hass, self._config_entry)
        stored_tracked_macs = configured_tracked_macs(
            pending_options.get(OPTIONS_TRACKED_DEVICE_MACS)
        )
        eligible_tracker_macs = set(stored_tracked_macs)
        if not pending_options.get(OPTIONS_AUTO_ADD_CONNECTED_DEVICES, True):
            eligible_tracker_macs.update(
                manual_allowed_client_macs(
                    connected_devices=_connected_devices(self.hass, self._config_entry),
                    device_list=pending_options.get(OPTIONS_DEVICELIST),
                    known_clients=known_clients,
                )
            )
        tracker_names = {
            normalized_mac: known_clients.get(normalized_mac, {}).get("name")
            for normalized_mac in eligible_tracker_macs
        }
        tracked_device_options = [
            selector.SelectOptionDict(label=option["label"], value=option["value"])
            for option in tracker_picker_options(
                eligible_tracker_picker_devices(
                    auto_add_connected_devices=pending_options.get(
                        OPTIONS_AUTO_ADD_CONNECTED_DEVICES,
                        True,
                    ),
                    connected_devices=_connected_devices(self.hass, self._config_entry),
                    device_list=pending_options.get(OPTIONS_DEVICELIST),
                ),
                tracker_names,
            )
        ]
        suggested_tracked_macs = sorted(stored_tracked_macs)

        if user_input is not None:
            updated_options = dict(pending_options)
            updated_options[OPTIONS_TRACKED_DEVICE_MACS] = sorted(
                configured_tracked_macs(user_input.get(OPTIONS_TRACKED_DEVICE_MACS))
            )
            self._pending_options = updated_options
            return self._async_create_entry_from_pending_options()

        schema = vol.Schema(
            {
                vol.Optional(
                    OPTIONS_TRACKED_DEVICE_MACS
                ): self._multi_select_dropdown(tracked_device_options),
            }
        )

        return self.async_show_form(
            step_id="trackers",
            data_schema=self.add_suggested_values_to_schema(
                schema,
                {
                    OPTIONS_TRACKED_DEVICE_MACS: suggested_tracked_macs,
                },
            ),
        )


class CannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect."""


class InvalidAuth(HomeAssistantError):
    """Error to indicate there is invalid auth."""


class CertificateMismatch(HomeAssistantError):
    """The router's HTTPS certificate does not match the fingerprint entered."""

    def __init__(self, presented_fingerprint: str | None) -> None:
        super().__init__("The router's HTTPS certificate does not match the fingerprint")
        self.presented_fingerprint = presented_fingerprint


class StrictHttpsUnreachable(HomeAssistantError):
    """Strict HTTPS is on and the router did not answer over HTTPS."""
