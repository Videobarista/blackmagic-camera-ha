"""Redirects from the camera: followed within its own API, never elsewhere.

Some firmware redirects every property to the same path with a trailing
slash (``/system/product`` → ``/system/product/``).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.blackmagic_camera.api import ApiError, BlackmagicCameraApi
from custom_components.blackmagic_camera.const import CONF_USE_WEBSOCKET, DOMAIN
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from .conftest import BASE, ENTRY_DATA, HOST

PRODUCT = {"productName": "PYXIS 6K", "deviceName": "PYXIS 6K"}


def _api(aioclient_mock: AiohttpClientMocker, **kwargs: Any) -> BlackmagicCameraApi:
    session = aiohttp.ClientSession()
    object.__setattr__(session, "_request", aioclient_mock.match_request)
    return BlackmagicCameraApi(session, HOST, **kwargs)


def _urls(aioclient_mock: AiohttpClientMocker) -> list[str]:
    return [str(call[1]) for call in aioclient_mock.mock_calls]


def _redirect(location: str) -> dict[str, Any]:
    return {"status": 307, "headers": {"Location": location}}


async def test_trailing_slash_is_followed_and_remembered(
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """The redirect is followed once; later requests use the slash directly."""
    aioclient_mock.get(f"{BASE}/system/product", **_redirect("/control/api/v1/system/product/"))
    aioclient_mock.get(f"{BASE}/system/product/", json=PRODUCT)
    aioclient_mock.get(f"{BASE}/video/iso/", json={"iso": 800})
    api = _api(aioclient_mock)
    assert await api.get_product() == PRODUCT
    assert await api.get("/video/iso") == {"iso": 800}
    assert _urls(aioclient_mock) == [
        f"{BASE}/system/product",
        f"{BASE}/system/product/",
        f"{BASE}/video/iso/",
    ]
    await api._session.close()


async def test_absolute_redirect_on_same_camera(aioclient_mock: AiohttpClientMocker) -> None:
    """An absolute Location pointing at the same camera is fine too."""
    aioclient_mock.get(f"{BASE}/system/product", **_redirect(f"{BASE}/system/product/"))
    aioclient_mock.get(f"{BASE}/system/product/", json=PRODUCT)
    api = _api(aioclient_mock)
    assert await api.get_product() == PRODUCT
    await api._session.close()


@pytest.mark.parametrize(
    "location",
    [
        "http://198.51.100.7/control/api/v1/system/product/",
        f"http://{HOST}:8080/control/api/v1/system/product/",
        "/login",
        "//198.51.100.7/control/api/v1/system/product/",
        "",
    ],
)
async def test_redirect_elsewhere_is_refused(
    aioclient_mock: AiohttpClientMocker, location: str
) -> None:
    """Redirects to another host, port or outside the API are not followed."""
    aioclient_mock.get(f"{BASE}/system/product", **_redirect(location))
    api = _api(aioclient_mock)
    with pytest.raises(ApiError, match="redirected"):
        await api.get_product()
    assert len(aioclient_mock.mock_calls) == 1
    await api._session.close()


async def test_no_downgrade_from_https(aioclient_mock: AiohttpClientMocker) -> None:
    """Over HTTPS, a redirect to plain HTTP is refused."""
    https_base = f"https://{HOST}/control/api/v1"
    aioclient_mock.get(f"{https_base}/system/product", **_redirect(f"{BASE}/system/product/"))
    api = _api(aioclient_mock, use_https=True)
    with pytest.raises(ApiError, match="redirected"):
        await api.get_product()
    assert len(aioclient_mock.mock_calls) == 1
    await api._session.close()


async def test_redirect_loop_stops(aioclient_mock: AiohttpClientMocker) -> None:
    """A camera that keeps redirecting is given up on after two hops."""
    aioclient_mock.get(f"{BASE}/system/product", **_redirect("/control/api/v1/system/product/"))
    aioclient_mock.get(f"{BASE}/system/product/", **_redirect("/control/api/v1/system/product"))
    api = _api(aioclient_mock)
    with pytest.raises(ApiError, match="redirected"):
        await api.get_product()
    assert len(aioclient_mock.mock_calls) == 3
    await api._session.close()


async def test_writes_follow_only_method_keeping_redirects(
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """A PUT follows 307/308 with its body; a 302 would turn it into a GET."""
    aioclient_mock.put(f"{BASE}/video/iso", **_redirect("/control/api/v1/video/iso/"))
    aioclient_mock.put(f"{BASE}/video/iso/", status=204)
    aioclient_mock.put(
        f"{BASE}/video/gain", status=302, headers={"Location": "/control/api/v1/video/gain/"}
    )
    api = _api(aioclient_mock)
    await api.put("/video/iso", {"iso": 800})
    assert aioclient_mock.mock_calls[-1][2] == {"iso": 800}
    await api._session.close()

    fresh = _api(aioclient_mock)
    with pytest.raises(ApiError, match="302"):
        await fresh.put("/video/gain", {"gain": 6})
    await fresh._session.close()


async def test_websocket_path_with_trailing_slash() -> None:
    """A websocket path that redirects is tried again with a trailing slash."""
    redirect = aiohttp.WSServerHandshakeError(MagicMock(), (), status=307, message="moved")
    websocket = MagicMock()
    session = MagicMock()
    session.ws_connect = AsyncMock(side_effect=[redirect, websocket])
    api = BlackmagicCameraApi(session, HOST)
    assert await api.ws_connect() is websocket
    urls = [call.args[0] for call in session.ws_connect.await_args_list]
    assert urls == [
        f"ws://{HOST}/control/api/v1/event/websocket",
        f"ws://{HOST}/control/api/v1/event/websocket/",
    ]
    assert api._ws_path == "/control/api/v1/event/websocket/"


async def test_camera_with_trailing_slashes_works(
    hass: HomeAssistant, mock_camera: Callable[..., None], aioclient_mock: AiohttpClientMocker
) -> None:
    """Setup, polling and commands work on firmware that wants trailing slashes."""
    mock_camera(trailing_slash=True)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="PYXIS 6K",
        data=dict(ENTRY_DATA),
        options={CONF_USE_WEBSOCKET: False},
        minor_version=2,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.online
    assert hass.states.get("select.pyxis_6k_iso").state == "400"

    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.pyxis_6k_color_bars"}, blocking=True
    )
    assert f"{BASE}/camera/colorBars/" in _urls(aioclient_mock)
    # After the first redirect, nothing is requested without the slash anymore.
    redirected = [u for u in _urls(aioclient_mock) if not u.endswith("/")]
    assert len(redirected) == 1


async def test_add_camera_with_trailing_slashes(
    hass: HomeAssistant, mock_camera: Callable[..., None]
) -> None:
    """Adding by hand works on such firmware too."""
    mock_camera(trailing_slash=True)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    with patch("custom_components.blackmagic_camera.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: HOST}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
