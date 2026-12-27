"""Odd or incomplete camera answers give empty values, never errors.

Firmware versions and camera models fill in their properties differently,
and a property can be half filled while a card is inserted or a lens is
attached. These tests feed the value helpers such answers directly.
"""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.blackmagic_camera import sensor
from custom_components.blackmagic_camera.const import P_MEDIA_ACTIVE, P_WORKINGSET
from custom_components.blackmagic_camera.values import (
    active_slot,
    audio_capabilities,
    fmt_number,
    normalized,
    normalized_key,
)


class _Entity:
    """Stand-in for an entity that reads camera properties."""

    def __init__(self, own: Any = None, **paths: Any) -> None:
        self._values = {None: own, **paths}

    def prop(self, path: str | None = None) -> Any:
        return self._values.get(path)

    def prop_field(self, field: str, path: str | None = None) -> Any:
        value = self.prop(path)
        return value.get(field) if isinstance(value, dict) else None


def _description(key: str) -> sensor.CameraSensorDescription:
    return next(d for d in sensor.SENSORS if d.key == key)


@pytest.mark.parametrize(
    ("key", "own"),
    [
        ("power_source", {"source": 5}),
        ("lens_autofocus_state", {"state": "SomethingNew"}),
        ("battery", {"batteries": "none"}),
        ("battery", {"batteries": ["not a battery"]}),
        ("recording_resolution", {"recordResolution": {"width": 6048}}),
        ("recording_resolution", "unexpected text"),
        ("frame_rate", "unexpected text"),
        ("stream_platform", ["unexpected", "list"]),
    ],
)
def test_odd_values_give_no_state(key: str, own: Any) -> None:
    """Values of the wrong type or unknown enum values give no state."""
    description = _description(key)
    assert description.value_fn(_Entity(own)) is None


@pytest.mark.parametrize(
    ("key", "own"),
    [
        ("battery", {"batteries": "none"}),
        ("frame_rate", "unexpected text"),
        ("recording_resolution", "unexpected text"),
        ("stream_platform", "unexpected text"),
    ],
)
def test_odd_values_give_no_attributes(key: str, own: Any) -> None:
    """Attributes are left out instead of guessed."""
    description = _description(key)
    assert description.attributes_fn is not None
    assert description.attributes_fn(_Entity(own)) is None


def test_battery_attributes_skip_odd_entries() -> None:
    """A battery without readable values does not hide the others."""
    batteries = {"batteries": ["?", {"milliVolt": None, "chargeRemainingPercent": 50}]}
    attributes = _description("battery").attributes_fn(_Entity(batteries))
    assert attributes == {
        "battery_count": 2,
        "battery_2_voltage": None,
        "battery_2_charge": 50,
        "battery_2_status": None,
    }


def test_stream_platform_attributes_leave_secrets_out() -> None:
    """Only the server and quality are shown, never the key or the URL."""
    platform = {"platform": "YouTube", "server": "Primary", "quality": "HD", "key": "secret"}
    description = _description("stream_platform")
    assert description.value_fn(_Entity(platform)) == "YouTube"
    assert description.attributes_fn(_Entity(platform)) == {"server": "Primary", "quality": "HD"}


def test_no_active_media() -> None:
    """Without media there is no remaining record time and no empty slot info."""
    entity = _Entity(**{P_WORKINGSET: {"workingset": "none"}, P_MEDIA_ACTIVE: {}})
    description = _description("remaining_record_time")
    assert description.value_fn(entity) is None
    assert description.attributes_fn(entity) is None

    slot = sensor._media_slot_description(0)
    empty = _Entity({"workingset": [None]})
    assert slot.value_fn(empty) is None
    assert slot.attributes_fn(empty) == {"inserted": False}


def test_active_slot_falls_back_to_active_disk() -> None:
    """Firmware without an active index: the slot marked as active disk is used."""
    workingset = {"workingset": [None, {"volume": "B"}, {"volume": "C", "activeDisk": True}]}
    assert active_slot(workingset, {}) == {"volume": "C", "activeDisk": True}
    assert active_slot({"workingset": [{"volume": "A"}]}, {"workingsetIndex": 5}) is None


def test_value_helpers() -> None:
    """Both spellings of normalized, both audio formats, compact numbers."""
    assert normalized({"normalised": 0.5}) == 0.5
    assert normalized(0.5) is None
    assert normalized_key({"normalised": 0.5}) == "normalised"
    assert normalized_key({"normalized": 0.5}) == "normalized"
    assert audio_capabilities({"capabilities": [{"phantom": True}, "x", {"pad": False}]}) == {
        "phantom": True,
        "pad": False,
    }
    assert audio_capabilities({"capabilities": {"lowCut": True}}) == {"lowCut": True}
    assert audio_capabilities({"capabilities": "x"}) == {}
    assert fmt_number(2.0) == "2"
    assert fmt_number(2.8) == "2.8"
