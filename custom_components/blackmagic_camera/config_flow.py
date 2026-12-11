"""Config flow for the Blackmagic Camera integration."""

from __future__ import annotations

from collections.abc import Mapping
from ipaddress import IPv4Address, IPv6Address
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .api import ApiError, CannotConnect, HttpsRequired, InvalidAuth
from .const import (
    CONF_CERT_FINGERPRINT,
    CONF_SCAN_INTERVAL,
    CONF_USE_HTTPS,
    CONF_USE_WEBSOCKET,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_USE_WEBSOCKET,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
)
from .helpers import async_create_api, async_get_fingerprint, pins_certificate
from .parsing import normalize_host, parse_camera_txt, split_host_port

_LOGGER = logging.getLogger(__name__)


def _connection_schema(defaults: Mapping[str, Any]) -> vol.Schema:
    """Return the connection form, pre-filled with defaults."""
    return vol.Schema(
        {
            vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, "")): TextSelector(),
            vol.Required(
                CONF_USE_HTTPS, default=defaults.get(CONF_USE_HTTPS, False)
            ): BooleanSelector(),
            vol.Required(
                CONF_VERIFY_SSL, default=defaults.get(CONF_VERIFY_SSL, False)
            ): BooleanSelector(),
            vol.Optional(
                CONF_USERNAME, description={"suggested_value": defaults.get(CONF_USERNAME)}
            ): TextSelector(TextSelectorConfig(autocomplete="username")),
            vol.Optional(
                CONF_PASSWORD, description={"suggested_value": defaults.get(CONF_PASSWORD)}
            ): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
            ),
        }
    )


def _clean_input(user_input: Mapping[str, Any]) -> dict[str, Any] | None:
    """Normalize the form input; None when the host is not valid."""
    host = normalize_host(str(user_input[CONF_HOST]))
    if host is None:
        return None
    data: dict[str, Any] = {
        CONF_HOST: host,
        CONF_USE_HTTPS: bool(user_input.get(CONF_USE_HTTPS, False)),
        CONF_VERIFY_SSL: bool(user_input.get(CONF_VERIFY_SSL, False)),
    }
    if username := str(user_input.get(CONF_USERNAME) or "").strip():
        data[CONF_USERNAME] = username
        data[CONF_PASSWORD] = str(user_input.get(CONF_PASSWORD) or "")
    return data


def _pick_address(info: ZeroconfServiceInfo) -> IPv4Address | IPv6Address | None:
    """Return the address to use for a discovered camera.

    IPv4 is preferred: a camera with an IPv6 address on the network does not
    necessarily answer its web API there. Link-local addresses are skipped.
    """
    usable = [
        address
        for address in (info.ip_address, *info.ip_addresses)
        if not (address.is_link_local or address.is_unspecified or address.is_loopback)
    ]
    for address in usable:
        if address.version == 4:
            return address
    return usable[0] if usable else None


def _credentials_schema() -> vol.Schema:
    """Return the login form for a discovered camera that needs HTTPS."""
    return vol.Schema(
        {
            vol.Required(CONF_USERNAME): TextSelector(TextSelectorConfig(autocomplete="username")),
            vol.Required(CONF_PASSWORD): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
            ),
        }
    )


async def _async_validate(hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, Any]:
    """Connect to the camera and return its product information."""
    api, cleanup = async_create_api(hass, data)
    try:
        return await api.get_product()
    finally:
        cleanup()


class BlackmagicCameraConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Blackmagic cameras."""

    VERSION = 1
    # 2: "Capture still" switched off once for entries made before 1.0.6.
    MINOR_VERSION = 2

    def __init__(self) -> None:
        """Initialize the flow."""
        self._discovered: dict[str, str] = {}

    async def _async_try_connect(
        self, data: dict[str, Any], errors: dict[str, str]
    ) -> dict[str, Any] | None:
        """Validate the connection, filling errors on failure.

        With HTTPS and a self signed certificate, the certificate seen now is
        pinned (stored in data) and the connection is validated with it.
        """
        try:
            if pins_certificate(data):
                data[CONF_CERT_FINGERPRINT] = await async_get_fingerprint(
                    self.hass, data[CONF_HOST]
                )
            return await _async_validate(self.hass, data)
        except InvalidAuth:
            errors["base"] = "invalid_auth"
        except CannotConnect:
            errors["base"] = "cannot_connect"
        except HttpsRequired:
            errors["base"] = "https_required"
        except ApiError as err:
            if err.status == 404:
                # The camera answers but the REST API (web media manager) is off.
                _LOGGER.debug("Camera %s answered: %s", data.get(CONF_HOST), err)
                errors["base"] = "api_unavailable"
            else:
                # The form says "see the log", so say here what the camera did.
                _LOGGER.warning(
                    "Unexpected answer from the camera at %s: %s", data.get(CONF_HOST), err
                )
                errors["base"] = "unknown"
        except Exception:
            _LOGGER.exception("Unexpected error connecting to %s", data.get(CONF_HOST))
            errors["base"] = "unknown"
        return None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data = _clean_input(user_input)
            if data is None:
                errors[CONF_HOST] = "invalid_host"
            else:
                self._async_abort_entries_match({CONF_HOST: data[CONF_HOST]})
                product = await self._async_try_connect(data, errors)
                if product is not None:
                    title = (
                        product.get("deviceName") or product.get("productName") or data[CONF_HOST]
                    )
                    return self.async_create_entry(title=str(title), data=data)

        return self.async_show_form(
            step_id="user",
            data_schema=_connection_schema(user_input or {}),
            errors=errors,
        )

    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo) -> ConfigFlowResult:
        """Handle a camera found on the network.

        Home Assistant itself listens for Bonjour announcements; nothing is
        sent to the camera until the user confirms.
        """
        camera = parse_camera_txt(discovery_info.properties)
        address = _pick_address(discovery_info)
        host = None if address is None else normalize_host(str(address))
        if camera is None or host is None:
            return self.async_abort(reason="not_blackmagic_camera")

        await self.async_set_unique_id(camera["unique_id"])
        # A known camera that got a new address (DHCP) is followed.
        self._abort_if_unique_id_configured(updates={CONF_HOST: host})

        # Cameras added by hand before discovery existed have no unique ID
        # yet: recognise them by address or host name and give them one.
        hostname = discovery_info.hostname.rstrip(".").lower()
        for entry in self._async_current_entries(include_ignore=False):
            if entry.unique_id is not None:
                continue
            name, _port = split_host_port(str(entry.data.get(CONF_HOST, "")), 0)
            if name.strip("[]").lower() in {host.strip("[]").lower(), hostname}:
                self.hass.config_entries.async_update_entry(entry, unique_id=camera["unique_id"])
                return self.async_abort(reason="already_configured")

        self._discovered = {
            CONF_HOST: host,
            "name": camera["name"],
            "product": camera["product"],
            "firmware": camera["firmware"] or "-",
        }
        self.context["title_placeholders"] = {"name": camera["name"]}
        return await self.async_step_discovery_confirm()

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask before adding a discovered camera, then connect."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {
                CONF_HOST: self._discovered[CONF_HOST],
                CONF_USE_HTTPS: False,
                CONF_VERIFY_SSL: False,
            }
            product = await self._async_try_connect(data, errors)
            if product is None and errors.get("base") == "cannot_connect":
                # Plain HTTP may be closed (camera on "security only", or a
                # firewall that only lets HTTPS through): try HTTPS instead.
                data = {**data, CONF_USE_HTTPS: True}
                errors = {}
                product = await self._async_try_connect(data, errors)
            if product is not None:
                return self._async_create_discovered(data, product)
            if errors.get("base") in {"https_required", "invalid_auth"}:
                # Web media manager is "Enabled with security only".
                return await self.async_step_discovery_auth()

        return self.async_show_form(
            step_id="discovery_confirm",
            description_placeholders=self._discovered,
            errors=errors,
        )

    async def async_step_discovery_auth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Log in to a discovered camera that only accepts HTTPS."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {
                CONF_HOST: self._discovered[CONF_HOST],
                CONF_USE_HTTPS: True,
                CONF_VERIFY_SSL: False,
                CONF_USERNAME: str(user_input[CONF_USERNAME]).strip(),
                CONF_PASSWORD: str(user_input[CONF_PASSWORD]),
            }
            product = await self._async_try_connect(data, errors)
            if product is not None:
                return self._async_create_discovered(data, product)

        return self.async_show_form(
            step_id="discovery_auth",
            data_schema=_credentials_schema(),
            description_placeholders=self._discovered,
            errors=errors,
        )

    def _async_create_discovered(
        self, data: dict[str, Any], product: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Create the entry for a discovered camera."""
        title = product.get("deviceName") or self._discovered["name"]
        return self.async_create_entry(title=str(title), data=data)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the connection settings of an existing camera."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data = _clean_input(user_input)
            if data is None:
                errors[CONF_HOST] = "invalid_host"
            else:
                for other in self._async_current_entries(include_ignore=False):
                    if (
                        other.entry_id != entry.entry_id
                        and other.data.get(CONF_HOST) == data[CONF_HOST]
                    ):
                        return self.async_abort(reason="already_configured")
                # Same entry, same entities: a new certificate is pinned here too.
                if await self._async_try_connect(data, errors) is not None:
                    return self.async_update_reload_and_abort(entry, data=data)

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_connection_schema(user_input or entry.data),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> BlackmagicCameraOptionsFlow:
        """Return the options flow."""
        return BlackmagicCameraOptionsFlow()


class BlackmagicCameraOptionsFlow(OptionsFlow):
    """Polling and push options."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            return self.async_create_entry(
                data={
                    CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL]),
                    CONF_USE_WEBSOCKET: bool(user_input[CONF_USE_WEBSOCKET]),
                }
            )

        options = self.config_entry.options
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_SCAN_INTERVAL,
                    default=options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_SCAN_INTERVAL,
                        max=MAX_SCAN_INTERVAL,
                        step=1,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="s",
                    )
                ),
                vol.Required(
                    CONF_USE_WEBSOCKET,
                    default=options.get(CONF_USE_WEBSOCKET, DEFAULT_USE_WEBSOCKET),
                ): BooleanSelector(),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
