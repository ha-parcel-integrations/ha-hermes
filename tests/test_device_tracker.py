"""Tests for the Hermes driver trackers (live-tracking option)."""

from unittest.mock import MagicMock

from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hermes.const import DOMAIN
from custom_components.hermes.device_tracker import (
    HermesDriver,
    async_setup_entry,
    driver_unique_id,
)

_ON_MAP = {"position": {"latitude": 50.8, "longitude": 4.3}, "stops_away": 3}
_OFF_MAP = {"position": None, "stops_away": None}


def _coordinator(live) -> MagicMock:
    coordinator = MagicMock()
    coordinator.live = live
    coordinator.last_update_success = True
    listeners = []
    coordinator.async_add_listener.side_effect = lambda listener, *_: (
        listeners.append(listener) or (lambda: None)
    )
    coordinator.listeners = listeners
    return coordinator


def _entry(hass, coordinator) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, title="Hermes (1000)", data={})
    entry.add_to_hass(hass)
    entry.runtime_data = MagicMock(coordinator=coordinator)
    return entry


def test_tracker_reads_the_driver():
    tracker = HermesDriver(
        _coordinator({"P1": _ON_MAP}), MagicMock(entry_id="e1"), "P1"
    )
    assert (tracker.latitude, tracker.longitude) == (50.8, 4.3)
    assert tracker.available
    assert tracker.unique_id == "e1_driver_P1"
    assert tracker.extra_state_attributes == {
        "barcode": "P1",
        "stops_remaining": 3,
        "stops_remaining_is_minimum": False,
        "next_stop": False,
    }


def test_tracker_flags_the_next_stop():
    coordinator = _coordinator({"P1": {**_ON_MAP, "stops_away": 1}})
    tracker = HermesDriver(coordinator, MagicMock(entry_id="e1"), "P1")
    assert tracker.extra_state_attributes["next_stop"] is True


def test_tracker_without_a_position_is_unavailable():
    for live in ({}, {"P1": _OFF_MAP}):
        tracker = HermesDriver(_coordinator(live), MagicMock(entry_id="e1"), "P1")
        assert not tracker.available
        assert tracker.latitude is None
        assert tracker.extra_state_attributes["stops_remaining"] is None


def test_tracker_follows_coordinator_updates():
    coordinator = _coordinator({})
    tracker = HermesDriver(coordinator, MagicMock(entry_id="e1"), "P1")
    tracker.async_write_ha_state = MagicMock()
    coordinator.live = {"P1": _ON_MAP}
    tracker._handle_coordinator_update()
    assert tracker.latitude == 50.8
    tracker.async_write_ha_state.assert_called_once()


async def test_setup_adds_once_on_the_map_and_removes_after_the_round(hass):
    coordinator = _coordinator({"P1": _ON_MAP, "P2": _OFF_MAP})
    entry = _entry(hass, coordinator)
    added: list[HermesDriver] = []

    await async_setup_entry(hass, entry, lambda entities: added.extend(entities))

    # P2 is out for delivery, but Hermes has not shown its driver yet.
    assert [tracker._barcode for tracker in added] == ["P1"]

    registry = er.async_get(hass)
    for code in ("P1", "OLD"):
        registry.async_get_or_create(
            "device_tracker",
            DOMAIN,
            driver_unique_id(entry.entry_id, code),
            config_entry=entry,
        )

    # P1's round lookup comes back empty for one poll: it keeps its tracker.
    coordinator.live = {"P1": _OFF_MAP, "P2": _ON_MAP}
    coordinator.listeners[0]()

    assert [tracker._barcode for tracker in added] == ["P1", "P2"]
    assert registry.async_get_entity_id(
        "device_tracker", DOMAIN, driver_unique_id(entry.entry_id, "P1")
    )
    assert not registry.async_get_entity_id(
        "device_tracker", DOMAIN, driver_unique_id(entry.entry_id, "OLD")
    )

    # Delivered, or the option switched off: nothing left on the map.
    coordinator.live = {}
    coordinator.listeners[0]()
    assert not registry.async_get_entity_id(
        "device_tracker", DOMAIN, driver_unique_id(entry.entry_id, "P1")
    )
