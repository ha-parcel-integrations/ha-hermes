"""Tests for the driver lookup, end to end through both coordinators."""

from datetime import datetime, timedelta
import logging
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import aiohttp
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hermes.account.coordinator import HermesAccountCoordinator
from custom_components.hermes.const import (
    CONF_LIVE_TRACKING,
    CONF_PARCELS,
    CONF_POSTAL_CODE,
    CONF_TRACKING_CODE,
    DOMAIN,
    HOT_INTERVAL_MINUTES,
    LIVE_EXPECTED_INTERVAL_MINUTES,
    LIVE_INTERVAL_MINUTES,
    LIVE_RETRIES,
    MID_INTERVAL_MINUTES,
)
from custom_components.hermes.diagnostics import async_get_config_entry_diagnostics
from custom_components.hermes.live_delivery import LiveCadence, read_driver
from custom_components.hermes.tracking.api import (
    HermesAddressRefusedError,
    HermesApiError,
)
from custom_components.hermes.tracking.coordinator import HermesCoordinator

from .account.payloads import IN_FLIGHT_BARCODE, in_flight_shipment
from .tracking.payloads import ACTIVE_CODE, active_sample

LIVE_ON = {CONF_LIVE_TRACKING: True, CONF_POSTAL_CODE: "10115"}
WINDOW = ("2026-12-19T09:35:00Z", "2026-12-19T11:05:00Z")
NOON = datetime(2026, 12, 19, 12, tzinfo=ZoneInfo("Europe/Berlin"))
# Hermes' "4 stops away" is the fifth stop: the suite counts the next one as 1.
SHOWN = {
    "position": {"latitude": 52.51, "longitude": 13.39},
    "stops_away": 5,
    "stops_away_is_minimum": False,
}
HIDDEN = {"position": None, "stops_away": None, "stops_away_is_minimum": False}


def _between(coordinator, minutes: int) -> bool:
    """Whether the interval is ``minutes`` plus an offset under a minute."""
    low = timedelta(minutes=minutes)
    return low <= coordinator.update_interval < low + timedelta(minutes=1)


def _answer(code: str, *, available: bool = True, later: bool = False) -> dict:
    return {
        **active_sample(code),
        "forecast": {"deliveryTimeFromUTC": WINDOW[0], "deliveryTimeToUTC": WINDOW[1]},
        "livetrackingOptions": {
            "livetrackingAvailableNow": available,
            "livetrackingAvailableLater": later,
        },
    }


def _address() -> dict:
    return {
        "lastName": "Mustermann",
        "zipCode": "10115",
        "livetracking": {
            "currentLocation": {"lat": 52.51, "lng": 13.39},
            "destination": {"lat": 52.77, "lng": 13.88},
            "stopsRemaining": 4,
        },
    }


def _client(**kwargs) -> AsyncMock:
    client = AsyncMock()
    client.async_get_parcel.side_effect = lambda code: _answer(code, **kwargs)
    client.async_get_address.return_value = _address()
    return client


def _make(hass, source: str, client: AsyncMock, options: dict):
    """Return ``(coordinator, barcode)`` for one parcel out for delivery."""
    if source == "tracking":
        options = {CONF_PARCELS: [{CONF_TRACKING_CODE: ACTIVE_CODE}], **options}
    entry = MockConfigEntry(domain=DOMAIN, options=options)
    entry.add_to_hass(hass)
    if source == "tracking":
        return HermesCoordinator(hass, client, entry), ACTIVE_CODE
    inbox = AsyncMock()
    inbox.async_get_shipments.side_effect = lambda: [in_flight_shipment()]
    return HermesAccountCoordinator(hass, inbox, client, entry), IN_FLIGHT_BARCODE


async def _poll(coordinator, now: datetime = NOON) -> list[dict]:
    with patch("homeassistant.util.dt.now", return_value=now):
        coordinator.data = await coordinator._async_update_data()
    return coordinator.data


both = pytest.mark.parametrize("source", ["tracking", "account"])


@both
async def test_driver_is_followed_without_leaking_the_position(hass, source, caplog):
    caplog.set_level(logging.DEBUG)
    client = _client()
    coordinator, code = _make(hass, source, client, LIVE_ON)

    (parcel,) = await _poll(coordinator)

    client.async_get_address.assert_awaited_once_with(code, "10115")
    assert coordinator.live == {code: SHOWN}
    assert parcel["raw"]["stops_away"] == 5
    assert parcel["raw"]["stops_away_is_minimum"] is False
    assert _between(coordinator, LIVE_INTERVAL_MINUTES)

    coordinator.config_entry.runtime_data = MagicMock(coordinator=coordinator)
    diagnostics = await async_get_config_entry_diagnostics(
        hass, coordinator.config_entry
    )
    assert diagnostics["drivers_on_map"] == 1
    for text in (str(parcel), str(diagnostics), caplog.text):
        for secret in ("52.51", "13.39", "52.77", "13.88", "Mustermann", "10115"):
            assert secret not in text


@both
@pytest.mark.parametrize(
    "options", [{}, {CONF_POSTAL_CODE: "10115"}, {CONF_LIVE_TRACKING: True}]
)
async def test_no_lookup_without_opting_in(hass, source, options):
    client = _client()
    coordinator, _ = _make(hass, source, client, options)
    (parcel,) = await _poll(coordinator)
    client.async_get_address.assert_not_called()
    assert coordinator.live == {}
    assert parcel["raw"]["stops_away"] is None


@both
async def test_no_lookup_while_the_map_is_not_available(hass, source):
    client = _client(available=False)
    coordinator, code = _make(hass, source, client, LIVE_ON)
    await _poll(coordinator)
    client.async_get_address.assert_not_called()
    assert coordinator.live == {code: HIDDEN}


@both
@pytest.mark.parametrize(
    "error", [HermesApiError("HTTP 500"), aiohttp.ClientError(), TimeoutError()]
)
async def test_a_failed_driver_lookup_does_not_fail_the_poll(hass, source, error):
    client = _client()
    client.async_get_address.side_effect = error
    coordinator, code = _make(hass, source, client, LIVE_ON)
    assert len(await _poll(coordinator)) == 1
    assert coordinator.live == {code: HIDDEN}
    # The map is open, so the next try must not wait for the hot tier.
    assert _between(coordinator, LIVE_EXPECTED_INTERVAL_MINUTES)


@both
async def test_a_refused_postal_code_warns_once_without_naming_it(hass, source, caplog):
    client = _client()
    client.async_get_address.side_effect = HermesAddressRefusedError("HTTP 404")
    coordinator, code = _make(hass, source, client, LIVE_ON)
    await _poll(coordinator)
    await _poll(coordinator)
    assert coordinator.live == {code: HIDDEN}
    assert caplog.text.count("refused to give the driver's position (HTTP 404)") == 1
    assert "10115" not in caplog.text


@both
async def test_no_live_cadence_at_night(hass, source):
    coordinator, _ = _make(hass, source, _client(), LIVE_ON)
    await _poll(coordinator, NOON.replace(hour=2))
    assert coordinator.update_interval > timedelta(minutes=HOT_INTERVAL_MINUTES)


@both
async def test_an_announced_map_polls_every_five_minutes(hass, source):
    client = _client(available=False, later=True)
    coordinator, _ = _make(hass, source, client, LIVE_ON)
    # Hours before the window, where the ordinary cadence is still slow.
    await _poll(coordinator, NOON.replace(hour=7))
    client.async_get_address.assert_not_called()
    assert _between(coordinator, LIVE_EXPECTED_INTERVAL_MINUTES)

    await _poll(coordinator, NOON.replace(hour=2))
    assert coordinator.update_interval > timedelta(minutes=HOT_INTERVAL_MINUTES)


@both
async def test_an_announced_map_changes_nothing_without_opting_in(hass, source):
    coordinator, _ = _make(hass, source, _client(available=False, later=True), {})
    await _poll(coordinator)
    assert coordinator.update_interval >= timedelta(minutes=HOT_INTERVAL_MINUTES)


async def test_a_cached_tracking_answer_does_not_open_the_map(hass):
    client = _client()
    coordinator, code = _make(hass, "tracking", client, LIVE_ON)
    await _poll(coordinator)
    client.async_get_parcel.side_effect = HermesApiError("HTTP 500")
    client.async_get_address.reset_mock()
    await _poll(coordinator)
    client.async_get_address.assert_not_called()
    assert coordinator.live == {code: HIDDEN}


@both
@pytest.mark.parametrize("failure", [HermesApiError("HTTP 500"), lambda code: None])
async def test_failed_lookups_keep_the_cadence_for_a_few_polls(hass, source, failure):
    """The map is open for minutes: one failed request must not skip it."""
    client = _client()
    coordinator, _ = _make(hass, source, client, LIVE_ON)
    await _poll(coordinator)
    client.async_get_parcel.side_effect = failure
    for _ in range(LIVE_RETRIES):
        await _poll(coordinator)
        assert _between(coordinator, LIVE_EXPECTED_INTERVAL_MINUTES)
    await _poll(coordinator)
    assert coordinator.update_interval >= timedelta(minutes=HOT_INTERVAL_MINUTES)


@both
async def test_a_failed_poll_keeps_the_cadence_for_a_few_polls(hass, source):
    client = _client()
    coordinator, _ = _make(hass, source, client, LIVE_ON)
    await _poll(coordinator)
    if source == "account":
        coordinator._client.async_get_shipments.side_effect = TimeoutError
    else:
        client.async_get_parcel.side_effect = TimeoutError
    for _ in range(LIVE_RETRIES):
        with pytest.raises(TimeoutError):
            await _poll(coordinator)
        assert _between(coordinator, LIVE_EXPECTED_INTERVAL_MINUTES)
    with pytest.raises(TimeoutError):
        await _poll(coordinator)
    assert coordinator.update_interval >= timedelta(minutes=HOT_INTERVAL_MINUTES)


@both
async def test_a_failed_poll_at_night_is_not_retried_fast(hass, source):
    client = _client()
    coordinator, _ = _make(hass, source, client, LIVE_ON)
    await _poll(coordinator)
    coordinator._client.async_get_shipments.side_effect = TimeoutError
    client.async_get_parcel.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await _poll(coordinator, NOON.replace(hour=2))
    assert coordinator.update_interval >= timedelta(minutes=HOT_INTERVAL_MINUTES)


@both
async def test_contents_set_during_the_driver_lookup_are_kept(hass, source):
    client = _client()
    coordinator, code = _make(hass, source, client, LIVE_ON)
    await _poll(coordinator)

    async def set_contents(*_):
        coordinator.contents_store.async_set(code, "Running shoes")
        coordinator.async_reapply_contents()
        return _address()

    client.async_get_address.side_effect = set_contents
    (parcel,) = await _poll(coordinator)
    assert parcel["contents"] == "Running shoes"
    # The next change must still find the parcel it belongs to.
    coordinator.async_reapply_contents()
    assert coordinator.data[0]["contents"] == "Running shoes"


async def test_tracker_appears_and_goes_with_the_option(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={CONF_PARCELS: [{CONF_TRACKING_CODE: ACTIVE_CODE}], **LIVE_ON},
    )
    entry.add_to_hass(hass)
    client = _client()
    api = "custom_components.hermes.tracking.api.HermesApiClient."
    with (
        patch(api + "async_get_parcel", client.async_get_parcel),
        patch(api + "async_get_address", client.async_get_address),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        (state,) = hass.states.async_all("device_tracker")
        assert state.attributes["latitude"] == 52.51
        assert state.attributes["stops_remaining"] == 5

        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_LIVE_TRACKING: False}
        )
        await hass.async_block_till_done()
        await entry.runtime_data.coordinator.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.async_all("device_tracker") == []


async def test_account_parcel_gets_the_public_window_and_keeps_it(hass):
    """The inbox has no window; a failed lookup must not empty it either."""
    client = _client()
    coordinator, _ = _make(hass, "account", client, {})
    changed = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_delivery_time_changed", changed.append)

    (parcel,) = await _poll(coordinator)
    assert (parcel["planned_from"], parcel["planned_to"]) == WINDOW
    # Without live tracking the inbox keeps its own cadence.
    assert coordinator.update_interval == timedelta(minutes=MID_INTERVAL_MINUTES)

    for failure in (HermesApiError("HTTP 500"), TimeoutError(), lambda code: None):
        client.async_get_parcel.side_effect = failure
        (parcel,) = await _poll(coordinator)
        assert (parcel["planned_from"], parcel["planned_to"]) == WINDOW
    await hass.async_block_till_done()
    assert changed == []


async def test_account_only_looks_up_parcels_out_for_delivery(hass):
    client = _client()
    coordinator, _ = _make(hass, "account", client, LIVE_ON)
    coordinator._client.async_get_shipments.side_effect = lambda: [
        in_flight_shipment("UNTERWEGS")
    ]
    await _poll(coordinator)
    client.async_get_parcel.assert_not_called()


async def test_account_does_not_hide_a_bug_in_the_lookup(hass):
    client = _client()
    client.async_get_parcel.side_effect = KeyError("bug")
    coordinator, _ = _make(hass, "account", client, {})
    with pytest.raises(KeyError):
        await _poll(coordinator)


async def test_account_polls_hot_near_the_window_when_following(hass):
    """At 45 minutes the map, minutes long, would mostly be missed."""
    coordinator, _ = _make(hass, "account", _client(available=False), LIVE_ON)
    await _poll(coordinator)
    assert coordinator.current_tier_minutes == HOT_INTERVAL_MINUTES
    assert coordinator.update_interval < timedelta(minutes=MID_INTERVAL_MINUTES)

    await _poll(coordinator, NOON.replace(hour=8))
    assert coordinator.update_interval == timedelta(minutes=MID_INTERVAL_MINUTES)


@pytest.mark.parametrize("options", [None, [], {}])
def test_no_live_interval_without_a_live_flag(options):
    answers = {"P1": {"livetrackingOptions": options}}
    assert LiveCadence("e1").after_poll({"P1": HIDDEN}, answers) is None


@pytest.mark.parametrize(
    ("live", "expected"),
    [
        (None, HIDDEN),
        ({"currentLocation": None, "stopsRemaining": 4}, {**HIDDEN, "stops_away": 5}),
        ({"currentLocation": {"lat": 0, "lng": 0}}, HIDDEN),
        (
            {
                "currentLocation": {"lat": "52.51", "lng": "13.39"},
                "stopsRemaining": "4",
            },
            SHOWN,
        ),
        (
            {"currentLocation": {"lat": 52.51, "lng": 13.39}, "stopsRemaining": True},
            {**SHOWN, "stops_away": None},
        ),
    ],
)
def test_read_driver(live, expected, caplog):
    assert read_driver({"livetracking": live}) == expected
    assert not caplog.records


@pytest.mark.parametrize(
    ("hermes", "stops", "minimum"),
    [(0, 1, False), (1, 2, False), (30, 31, False), (31, 31, True), (-1, None, False)],
)
def test_stops_count_the_next_stop_as_one(hermes, stops, minimum):
    """Hermes: 0 is "you are the next stop", 31 is "more than 30 stops away"."""
    driver = read_driver(
        {"livetracking": {"currentLocation": None, "stopsRemaining": hermes}}
    )
    assert driver["stops_away"] == stops
    assert driver["stops_away_is_minimum"] is minimum


@pytest.mark.parametrize(
    "address",
    [
        None,
        [{"livetracking": {"currentLocation": {"lat": 52.51, "lng": 13.39}}}],
        {"zipCode": "10115"},
        {"livetracking": ["x"]},
        {"livetracking": {"location": {"lat": 52.51, "lng": 13.39}}},
        {"livetracking": {"currentLocation": ["x"]}},
        {"livetracking": {"currentLocation": {"latitude": 52.51, "longitude": 13.39}}},
        {"livetracking": {"currentLocation": {"lat": 152.51, "lng": 13.39}}},
        {"livetracking": {"currentLocation": {"lat": True, "lng": 13.39}}},
    ],
)
def test_an_unreadable_position_warns_once_with_keys_only(address, caplog):
    for _ in range(2):
        assert read_driver(address)["position"] is None
    assert len(caplog.records) == 1
    for secret in ("2.51", "13.39", "10115"):
        assert secret not in caplog.text
