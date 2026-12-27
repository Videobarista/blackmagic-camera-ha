"""Tests for signing in again when the camera rejects the stored login."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.blackmagic_camera.const import (
    CONF_CERT_FINGERPRINT,
    CONF_USE_HTTPS,
    CONF_USE_WEBSOCKET,
    DOMAIN,
)
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from .conftest import FINGERPRINT, HOST, NEW_FINGERPRINT

HTTPS_BASE = f"https://{HOST}/control/api/v1"
LOGIN_DATA = {
    CONF_HOST: HOST,
    CONF_USE_HTTPS: True,
    CONF_VERIFY_SSL: False,
    CONF_USERNAME: "admin",
    CONF_PASSWORD: "old-password",
    CONF_CERT_FINGERPRINT: FINGERPRINT,
}


@pytest.fixture
def login_entry(hass: HomeAssistant) -> MockConfigEntry:
    """Return a camera entry with Secure login and a pinned certificate."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="PYXIS 6K",
        data=dict(LOGIN_DATA),
        options={CONF_USE_WEBSOCKET: False},
        minor_version=2,
    )
    entry.add_to_hass(hass)
    return entry


def _reauth_flows(hass: HomeAssistant) -> list[dict[str, Any]]:
    return [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"]["source"] == SOURCE_REAUTH
    ]


async def test_rejected_login_at_startup_asks_to_sign_in(
    hass: HomeAssistant,
    login_entry: MockConfigEntry,
    mock_camera: Callable[..., None],
    aioclient_mock: AiohttpClientMocker,
    mock_fingerprint: AsyncMock,
) -> None:
    """A changed password stops the setup and offers a sign in, which fixes it."""
    aioclient_mock.get(f"{HTTPS_BASE}/system/product", status=401)
    assert not await hass.config_entries.async_setup(login_entry.entry_id)
    await hass.async_block_till_done()
    assert login_entry.state is ConfigEntryState.SETUP_ERROR

    flows = _reauth_flows(hass)
    assert len(flows) == 1
    result = await hass.config_entries.flow.async_configure(flows[0]["flow_id"])
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["description_placeholders"] == {"name": "PYXIS 6K", "host": HOST}
    # The username is filled in, the rejected password is not.
    fields = {str(key): key for key in result["data_schema"].schema}
    assert fields[CONF_USERNAME].description == {"suggested_value": "admin"}
    assert fields[CONF_PASSWORD].description is None

    # Still wrong: the form says so and nothing is stored.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: "admin", CONF_PASSWORD: "typo"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    assert login_entry.data[CONF_PASSWORD] == "old-password"

    # The right password: stored, the entry reloads and the camera works.
    aioclient_mock.clear_requests()
    mock_camera(scheme="https")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: " admin ", CONF_PASSWORD: "new-password"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert login_entry.data == {**LOGIN_DATA, CONF_PASSWORD: "new-password"}
    assert login_entry.state is ConfigEntryState.LOADED
    # The trusted certificate was kept, not looked up again.
    mock_fingerprint.assert_not_awaited()


async def test_rejected_login_while_running_asks_to_sign_in(
    hass: HomeAssistant,
    login_entry: MockConfigEntry,
    mock_camera: Callable[..., None],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A password changed on the camera later on also leads to a sign in."""
    mock_camera(scheme="https")
    assert await hass.config_entries.async_setup(login_entry.entry_id)
    await hass.async_block_till_done()
    assert not _reauth_flows(hass)

    aioclient_mock.clear_requests()
    mock_camera(
        {path: {"status": 401} for path in login_entry.runtime_data.capabilities.supported},
        scheme="https",
    )
    freezer.tick(timedelta(seconds=11))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert len(_reauth_flows(hass)) == 1
    assert not login_entry.runtime_data.last_update_success


async def test_reauth_keeps_pinned_certificate(
    hass: HomeAssistant, login_entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    """A camera with another certificate never receives the new login."""
    mismatch = aiohttp.ServerFingerprintMismatch(
        bytes.fromhex(FINGERPRINT), bytes.fromhex(NEW_FINGERPRINT), HOST, 443
    )
    aioclient_mock.get(f"{HTTPS_BASE}/system/product", exc=mismatch)
    result = await login_entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: "admin", CONF_PASSWORD: "new-password"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "certificate_changed"}
    assert login_entry.data == LOGIN_DATA


async def test_reauth_without_login(hass: HomeAssistant, mock_camera: Callable[..., None]) -> None:
    """Secure login switched off on the camera: an empty form removes the login."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="PYXIS 6K",
        data={**LOGIN_DATA, CONF_CERT_FINGERPRINT: None},
        options={CONF_USE_WEBSOCKET: False},
        minor_version=2,
    )
    entry.add_to_hass(hass)
    mock_camera(scheme="https")
    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert CONF_USERNAME not in entry.data
    assert CONF_PASSWORD not in entry.data
    # Not pinned yet: trusted on this first contact, as when adding a camera.
    assert entry.data[CONF_CERT_FINGERPRINT] == FINGERPRINT


async def test_rejected_login_when_camera_returns(
    hass: HomeAssistant,
    login_entry: MockConfigEntry,
    mock_camera: Callable[..., None],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A camera that comes back with another password asks for the login.

    Both when it was offline during the start of Home Assistant (features not
    checked yet) and when it went offline later on.
    """
    aioclient_mock.get(f"{HTTPS_BASE}/system/product", exc=aiohttp.ClientConnectionError())
    assert await hass.config_entries.async_setup(login_entry.entry_id)
    await hass.async_block_till_done()
    assert login_entry.state is ConfigEntryState.LOADED

    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{HTTPS_BASE}/system/product", status=401)
    freezer.tick(timedelta(seconds=11))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(_reauth_flows(hass)) == 1

    # Signed in again; later the camera is switched off and on with yet
    # another password.
    for flow in _reauth_flows(hass):
        hass.config_entries.flow.async_abort(flow["flow_id"])
    aioclient_mock.clear_requests()
    mock_camera(scheme="https")
    await hass.config_entries.async_reload(login_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = login_entry.runtime_data
    assert coordinator.online

    aioclient_mock.clear_requests()
    offline = {"status": 0, "exc": aiohttp.ClientConnectionError()}
    mock_camera(
        {path: offline for path in [*coordinator.capabilities.supported, "/system/product"]},
        scheme="https",
    )
    freezer.tick(timedelta(seconds=11))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not coordinator.online

    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{HTTPS_BASE}/system/product", status=401)
    freezer.tick(timedelta(seconds=11))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(_reauth_flows(hass)) == 1
