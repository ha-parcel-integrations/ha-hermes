"""The driver's position on the delivery day, shared by both sources.

Hermes keeps the live map out of the tracking response: that only says whether
the map is available, and the position comes from a second lookup that needs the
delivery postal code.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import timedelta
import hashlib
import logging
import math
from typing import Any

import aiohttp

from .const import (
    CONF_LIVE_TRACKING,
    CONF_POSTAL_CODE,
    DEFAULT_LIVE_TRACKING,
    LIVE_EXPECTED_INTERVAL_MINUTES,
    LIVE_INTERVAL_MINUTES,
    LIVE_RETRIES,
    LIVE_STAGGER_SECONDS,
    ParcelStatus,
)
from .tracking.api import HermesAddressRefusedError, HermesApiClient, HermesApiError

_LOGGER = logging.getLogger(__name__)

NO_DRIVER: dict[str, Any] = {
    "position": None,
    "stops_away": None,
    "stops_away_is_minimum": False,
}

_MAX_EXACT_STOPS = 30

_ISSUE_URL = "https://github.com/ha-parcel-integrations/ha-hermes/issues/29"

_position_shape_logged = False
_refused_logged: set[str] = set()


def live_postal_code(options: Mapping[str, Any]) -> str | None:
    """Return the postal code to look the driver up with, ``None`` when opted out."""
    if not options.get(CONF_LIVE_TRACKING, DEFAULT_LIVE_TRACKING):
        return None
    return options.get(CONF_POSTAL_CODE) or None


def live_map_available(raw: Mapping[str, Any]) -> bool:
    """Whether the tracking response says the live map can be opened now."""
    live = raw.get("livetrackingOptions")
    return isinstance(live, dict) and live.get("livetrackingAvailableNow") is True


def live_map_announced(raw: Mapping[str, Any]) -> bool:
    """Whether the tracking response says the live map opens later."""
    live = raw.get("livetrackingOptions")
    return isinstance(live, dict) and live.get("livetrackingAvailableLater") is True


def _coordinate(value: Any, limit: int) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and abs(number) <= limit else None


def _stops(value: Any) -> dict[str, Any]:
    """Return the stop count in the suite's terms, where 1 is the next stop.

    Hermes counts the stops in between, so its 0 is the next stop. Its 31 means
    "more than 30".
    """
    if isinstance(value, str) and value.isdecimal():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return {"stops_away": None, "stops_away_is_minimum": False}
    return {
        "stops_away": min(value, _MAX_EXACT_STOPS) + 1,
        "stops_away_is_minimum": value > _MAX_EXACT_STOPS,
    }


def _warn_position_shape(address: Any) -> None:
    global _position_shape_logged  # noqa: PLW0603 - one-shot flag, reset by the tests
    if _position_shape_logged:
        return
    _position_shape_logged = True

    def describe(value: Any) -> Any:
        return sorted(value) if isinstance(value, dict) else type(value).__name__

    live = address.get("livetracking") if isinstance(address, dict) else None
    location = live.get("currentLocation") if isinstance(live, dict) else None
    _LOGGER.warning(
        "Hermes has a live map open, but this integration cannot find the "
        "driver's position in the answer (answer: %s, livetracking: %s, "
        "currentLocation: %s); please report it at %s",
        describe(address),
        describe(live),
        describe(location),
        _ISSUE_URL,
    )


def read_driver(address: Any) -> dict[str, Any]:
    """Return the driver from the postal-code lookup's answer.

    No real answer with a position has been seen yet, so one without a readable
    position logs a single WARNING with key names, never values. Only an
    explicitly empty position, or 0,0, counts as "no position right now".
    """
    live = address.get("livetracking") if isinstance(address, dict) else None
    if not isinstance(live, dict):
        if not isinstance(address, dict) or live or "livetracking" not in address:
            _warn_position_shape(address)
        return dict(NO_DRIVER)
    driver = {"position": None, **_stops(live.get("stopsRemaining"))}
    location = live.get("currentLocation")
    if not location and "currentLocation" in live:
        return driver
    if isinstance(location, dict):
        latitude = _coordinate(location.get("lat"), 90)
        longitude = _coordinate(location.get("lng"), 180)
        if latitude is not None and longitude is not None:
            if (latitude, longitude) != (0, 0):
                driver["position"] = {"latitude": latitude, "longitude": longitude}
            return driver
    _warn_position_shape(address)
    return driver


async def _async_get_driver(
    client: HermesApiClient, code: str, postal_code: str
) -> dict[str, Any]:
    try:
        address = await client.async_get_address(code, postal_code)
    except HermesAddressRefusedError as err:
        if code not in _refused_logged:
            _refused_logged.add(code)
            _LOGGER.warning(
                "Hermes shows a live map for a parcel but refused to give the "
                "driver's position (%s). That is expected when the parcel goes to "
                "another postal code than the one in the integration's settings; "
                "otherwise please report it at %s",
                err.detail,
                _ISSUE_URL,
            )
        return dict(NO_DRIVER)
    except (HermesApiError, aiohttp.ClientError, TimeoutError) as err:
        _LOGGER.debug("Hermes live tracking lookup failed: %s", err)
        return dict(NO_DRIVER)
    return read_driver(address)


async def async_get_drivers(
    client: HermesApiClient,
    options: Mapping[str, Any],
    parcels: list[dict[str, Any]],
    answers: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Return barcode -> driver for each parcel out for delivery.

    ``answers`` holds this poll's tracking response per barcode. Empty when the
    user has not opted in; a failed lookup never fails the poll.
    """
    postal_code = live_postal_code(options)
    if postal_code is None:
        return {}
    drivers = {
        parcel["barcode"]: dict(NO_DRIVER)
        for parcel in parcels
        if parcel["barcode"] and parcel["status"] is ParcelStatus.OUT_FOR_DELIVERY
    }
    shown = [code for code in drivers if live_map_available(answers.get(code, {}))]
    found = await asyncio.gather(
        *(_async_get_driver(client, code, postal_code) for code in shown)
    )
    drivers.update(zip(shown, found, strict=True))
    return drivers


def add_stops_away(
    parcels: list[dict[str, Any]], drivers: Mapping[str, Mapping[str, Any]]
) -> None:
    """Publish the remaining stops, never the position, as ``raw.stops_away``."""
    for parcel in parcels:
        driver = drivers.get(parcel["barcode"], NO_DRIVER)
        parcel["raw"] = {
            **parcel["raw"],
            "stops_away": driver["stops_away"],
            "stops_away_is_minimum": driver["stops_away_is_minimum"],
        }


class LiveCadence:
    """The interval live tracking needs, remembered across failed requests."""

    def __init__(self, entry_id: str) -> None:
        """Start with no map announced."""
        digest = hashlib.sha256(entry_id.encode()).hexdigest()
        self._offset = timedelta(seconds=int(digest, 16) % LIVE_STAGGER_SECONDS)
        # barcode -> polls in a row without an answer, for each parcel whose
        # last answer had its map open or announced.
        self._misses: dict[str, int] = {}

    def after_poll(
        self,
        drivers: Mapping[str, Mapping[str, Any]],
        answers: Mapping[str, Mapping[str, Any]],
    ) -> timedelta | None:
        """Return the next interval, ``None`` for the ordinary cadence.

        Fastest while a driver is on the map; in between while Hermes announces
        the map, or has opened it without a position. ``drivers`` is empty when
        the user has not opted in.
        """
        misses: dict[str, int] = {}
        for code in drivers:
            raw = answers.get(code)
            if raw is not None:
                if live_map_available(raw) or live_map_announced(raw):
                    misses[code] = 0
            elif self._misses.get(code, LIVE_RETRIES) < LIVE_RETRIES:
                misses[code] = self._misses[code] + 1
        self._misses = misses
        if any(driver["position"] for driver in drivers.values()):
            return timedelta(minutes=LIVE_INTERVAL_MINUTES) + self._offset
        if misses:
            return timedelta(minutes=LIVE_EXPECTED_INTERVAL_MINUTES) + self._offset
        return None

    def after_failure(self) -> timedelta | None:
        """Return the interval after a poll that failed as a whole."""
        return self.after_poll(dict.fromkeys(self._misses, NO_DRIVER), {})
