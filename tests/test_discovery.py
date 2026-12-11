"""Tests for finding cameras on the network (Bonjour / zeroconf)."""

from __future__ import annotations

from collections.abc import Callable
from ipaddress import ip_address
from typing import Any
from unittest.mock import ANY, AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.blackmagic_camera.api import ApiError, CannotConnect, InvalidAuth
from custom_components.blackmagic_camera.const import CONF_CERT_FINGERPRINT, CONF_USE_HTTPS, DOMAIN
from custom_components.blackmagic_camera.parsing import parse_camera_txt
from homeassistant.config_entries import SOURCE_IGNORE, SOURCE_ZEROCONF
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .conftest import BASE, ENTRY_DATA, FINGERPRINT, HOST

UNIQUE_ID = "00112233445566778899aabbccddeeff"
# What a camera announces (made-up names and IDs).
TXT: dict[str, Any] = {
    "txtvers": "1",
    "camera name": "A",
    "capabilities": "cameraControl",
    "connected device": None,
    "device name": "Studio Camera 1",
    "hw version": "0100",
    "name": "PYXIS 6K",
    "product id": "BEEC",
    "product name": "PYXIS 6K",
    "release version": "10.2",
    "sw version": "0000ABCD",
    "unique id": UNIQUE_ID.upper(),
}


def _info(
    properties: dict[str, Any] | None = None,
    address: str = HOST,
    hostname: str = "Studio-Camera-1",
    extra: tuple[str, ...] = (),
) -> ZeroconfServiceInfo:
    return ZeroconfServiceInfo(
        ip_address=ip_address(address),
        ip_addresses=[ip_address(a) for a in (address, *extra)],
        port=80,
        hostname=f"{hostname}.local.",
        type="_http._tcp.local.",
        name="Studio Camera 1._http._tcp.local.",
        properties=TXT if properties is None else properties,
    )


async def _discover(hass: HomeAssistant, info: ZeroconfServiceInfo) -> dict[str, Any]:
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=info
    )


def test_parse_camera_txt() -> None:
    """Only Blackmagic cameras with camera control and a unique ID are accepted."""
    assert parse_camera_txt(TXT) == {
        "unique_id": UNIQUE_ID,
        "name": "Studio Camera 1",
        "product": "PYXIS 6K",
        "firmware": "10.2",
    }
    assert parse_camera_txt({**TXT, "device name": None})["name"] == "PYXIS 6K"
    assert parse_camera_txt({**TXT, "capabilities": b"cameraControl,other"}) is not None
    assert parse_camera_txt({**TXT, "capabilities": "printer"}) is None
    assert parse_camera_txt({k: v for k, v in TXT.items() if k != "capabilities"}) is None
    assert parse_camera_txt({**TXT, "unique id": "../../x"}) is None
    assert parse_camera_txt({**TXT, "unique id": None}) is None
    assert parse_camera_txt({}) is None


HTTP_INPUT = {CONF_USE_HTTPS: False, CONF_VERIFY_SSL: False}
HTTPS_INPUT = {
    CONF_USE_HTTPS: True,
    CONF_VERIFY_SSL: False,
    CONF_USERNAME: " admin ",
    CONF_PASSWORD: "secret",
}


async def test_discovered_camera_is_added(
    hass: HomeAssistant, mock_camera: Callable[..., None], aioclient_mock: AiohttpClientMocker
) -> None:
    """The connection form appears with the address filled in; HTTPS is on by default."""
    mock_camera()
    result = await _discover(hass, _info())
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "discovery_confirm"
    assert result["description_placeholders"] == {
        CONF_HOST: HOST,
        "name": "Studio Camera 1",
        "product": "PYXIS 6K",
        "firmware": "10.2",
    }
    fields = {str(key): key for key in result["data_schema"].schema}
    assert set(fields) == {CONF_USE_HTTPS, CONF_VERIFY_SSL, CONF_USERNAME, CONF_PASSWORD}
    assert fields[CONF_USE_HTTPS].default() is True
    # Nothing was sent to the camera before the user confirmed.
    assert aioclient_mock.call_count == 0
    flows = hass.config_entries.flow.async_progress()
    assert flows[0]["context"]["title_placeholders"] == {"name": "Studio Camera 1"}

    with patch("custom_components.blackmagic_camera.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], HTTP_INPUT)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "PYXIS 6K"
    assert result["data"] == {CONF_HOST: HOST, CONF_USE_HTTPS: False, CONF_VERIFY_SSL: False}
    assert result["result"].unique_id == UNIQUE_ID


async def test_discovered_camera_with_https_login(
    hass: HomeAssistant, mock_camera: Callable[..., None]
) -> None:
    """A camera set to 'Enabled with security only' is added with HTTPS and its login."""
    mock_camera(scheme="https")
    result = await _discover(hass, _info())

    with patch(
        "custom_components.blackmagic_camera.config_flow._async_validate",
        side_effect=InvalidAuth("wrong"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**HTTPS_INPUT, CONF_PASSWORD: "wrong"}
        )
    assert result["step_id"] == "discovery_confirm"
    assert result["errors"] == {"base": "invalid_auth"}

    with patch("custom_components.blackmagic_camera.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], HTTPS_INPUT)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        CONF_HOST: HOST,
        CONF_USE_HTTPS: True,
        CONF_VERIFY_SSL: False,
        CONF_USERNAME: "admin",
        CONF_PASSWORD: "secret",
        CONF_CERT_FINGERPRINT: FINGERPRINT,
    }
    assert result["result"].unique_id == UNIQUE_ID


async def test_https_only_camera_tried_over_http(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_fingerprint: AsyncMock
) -> None:
    """HTTPS turned off for a 'security only' camera explains what to change.

    Newer firmware answers plain HTTP with 404 (after a trailing-slash
    redirect) instead of redirecting to HTTPS; HTTPS answering tells them apart.
    """
    aioclient_mock.get(
        f"{BASE}/system/product",
        status=307,
        headers={"Location": "/control/api/v1/system/product/"},
    )
    aioclient_mock.get(f"{BASE}/system/product/", status=404)
    result = await _discover(hass, _info())
    result = await hass.config_entries.flow.async_configure(result["flow_id"], HTTP_INPUT)
    assert result["errors"] == {"base": "https_required"}
    mock_fingerprint.assert_awaited_with(f"{HOST}:443", ANY)

    # No HTTPS either: the REST API is really off.
    mock_fingerprint.side_effect = CannotConnect("no https")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], HTTP_INPUT)
    assert result["errors"] == {"base": "api_unavailable"}


async def test_discovery_prefers_ipv4(hass: HomeAssistant) -> None:
    """A camera announced with IPv6 and IPv4 addresses is reached over IPv4."""
    result = await _discover(hass, _info(address="fd00:10:10:1::42", extra=("fe80::1", HOST)))
    assert result["step_id"] == "discovery_confirm"
    assert result["description_placeholders"][CONF_HOST] == HOST

    # Only IPv6 (not link-local): that address is used, in URL form.
    hass.config_entries.flow.async_abort(result["flow_id"])
    result = await _discover(hass, _info(address="fd00:10:10:1::42"))
    assert result["description_placeholders"][CONF_HOST] == "[fd00:10:10:1::42]"


async def test_unexpected_answer_is_logged(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """'See the log' has something to show: the camera's answer is logged."""
    result = await _discover(hass, _info())
    with patch(
        "custom_components.blackmagic_camera.config_flow._async_validate",
        side_effect=ApiError(400, "GET", "/system/product", "bad request"),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], HTTP_INPUT)
    assert result["errors"] == {"base": "unknown"}
    assert any(
        record.levelname == "WARNING"
        and "Unexpected answer from the camera at 192.0.2.10" in record.getMessage()
        and "HTTP 400" in record.getMessage()
        for record in caplog.records
    )


async def test_discovered_camera_unreachable(hass: HomeAssistant) -> None:
    """A camera that cannot be reached when confirming shows an error."""
    result = await _discover(hass, _info())
    with patch(
        "custom_components.blackmagic_camera.config_flow._async_validate",
        side_effect=CannotConnect("off"),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], HTTPS_INPUT)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "discovery_confirm"
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.parametrize(
    ("properties", "address"),
    [
        ({"capabilities": "printer", "unique id": UNIQUE_ID}, HOST),
        ({**TXT, "unique id": ""}, HOST),
        (TXT, "fe80::1"),
    ],
)
async def test_other_devices_are_ignored(
    hass: HomeAssistant, properties: dict[str, Any], address: str
) -> None:
    """Other web servers, cameras without an ID and link-local addresses are ignored."""
    # Home Assistant itself skips link-local addresses; the flow does too.
    result = await _discover(hass, _info(properties, address))
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_blackmagic_camera"


async def test_known_camera_follows_new_address(hass: HomeAssistant) -> None:
    """A known camera that got a new IP address (DHCP) is updated, not added again."""
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=UNIQUE_ID, data={**ENTRY_DATA, CONF_HOST: "192.0.2.99"}
    )
    entry.add_to_hass(hass)
    result = await _discover(hass, _info())
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == HOST


async def test_ignored_camera_stays_ignored(hass: HomeAssistant) -> None:
    """A camera the user chose to ignore is not offered again."""
    MockConfigEntry(domain=DOMAIN, unique_id=UNIQUE_ID, source=SOURCE_IGNORE).add_to_hass(hass)
    result = await _discover(hass, _info())
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


@pytest.mark.parametrize("host", [HOST, f"{HOST}:80", "studio-camera-1.local"])
async def test_manually_added_camera_gets_unique_id(hass: HomeAssistant, host: str) -> None:
    """A camera added by hand is recognised by address or host name and not offered again."""
    other = MockConfigEntry(domain=DOMAIN, data={**ENTRY_DATA, CONF_HOST: "192.0.2.50"})
    other.add_to_hass(hass)
    entry = MockConfigEntry(domain=DOMAIN, data={**ENTRY_DATA, CONF_HOST: host})
    entry.add_to_hass(hass)
    result = await _discover(hass, _info())
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.unique_id == UNIQUE_ID
    assert other.unique_id is None


async def test_second_announcement_while_open(hass: HomeAssistant) -> None:
    """The same camera announced twice gives one discovery, not two."""
    await _discover(hass, _info())
    result = await _discover(hass, _info())
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_in_progress"
    assert len(hass.config_entries.flow.async_progress()) == 1
