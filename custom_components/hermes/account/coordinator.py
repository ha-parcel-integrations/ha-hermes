"""Coordinator for the account inbox source."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import logging

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from ..const import (
    CONF_INCLUDE_HISTORY,
    DEFAULT_INCLUDE_HISTORY,
    DOMAIN,
    MID_INTERVAL_MINUTES,
    ParcelStatus,
)
from ..contents import ContentsStore, normalize_code
from ..events import (
    fire_incoming_change_events,
    snapshot_delivery_times,
    snapshot_states,
)
from ..live_delivery import (
    LiveCadence,
    add_stops_away,
    async_get_drivers,
    live_postal_code,
)
from ..tracking.api import HermesApiClient, HermesApiError
from ..tracking.coordinator import (
    _hottest_tier_minutes,
    _in_quiet_window,
    _stagger_minutes,
)
from ..tracking.parcels import (
    apply_delivered_filter,
    forecast_window,
    planned_for_status,
    sort_parcels_by_ts,
)
from .client import (
    HermesAccountApiError,
    HermesAccountClient,
    HermesAccountCompatibilityError,
    HermesAccountReauthRequired,
)
from .parcels import normalize_account_parcel

_LOGGER = logging.getLogger(__name__)


class HermesAccountCoordinator(DataUpdateCoordinator[list[dict]]):
    """Refresh the whole account inbox in one request.

    A parcel out for delivery gets one more, to the public tracking lookup: the
    inbox carries neither the delivery window nor the live-map flag.

    Publishes the same shape as the tracking coordinator — ``data`` is the
    active parcels, ``delivered`` the retained delivered ones — so every
    platform reads either source unchanged. The inbox is one request, so there
    is nothing to skip and polling never suspends.
    """

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        client: HermesAccountClient,
        tracking_client: HermesApiClient,
        entry: ConfigEntry,
    ) -> None:
        """Initialise a continuously-polled account inbox coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} account",
            update_interval=timedelta(minutes=MID_INTERVAL_MINUTES),
        )
        self._client = client
        self._tracking_client = tracking_client
        self.contents_store = ContentsStore(hass, entry.entry_id)
        # Every barcode the inbox lists, delivered ones past the retention
        # filter included: update_contents asks which entry a code belongs to.
        self.known_codes: frozenset[str] = frozenset()
        self.delivered: list[dict] = []
        # barcode -> the driver bringing it, for each parcel out for delivery,
        # only with the live-tracking option on. Kept out of ``raw``, events and
        # diagnostics: the position comes near the user's address.
        self.live: dict[str, dict] = {}
        self._cadence = LiveCadence(entry.entry_id)
        # barcode -> last delivery window, for parcels out for delivery, so a
        # failed lookup does not empty the window and fire an event.
        self._windows: dict[str, tuple[str | None, str | None]] = {}
        # id(published parcel) -> the barcode its contents are stored under.
        self._parcel_codes: dict[int, str] = {}
        # id(published parcel) -> the text the carrier sent, which a cleared
        # user value falls back to.
        self._carrier_contents: dict[int, str | None] = {}
        # None on the first update deliberately suppresses historical events.
        self._known_state: dict[str, ParcelStatus] | None = None
        self._known_delivery_times: dict[str, tuple[str | None, str | None]] | None = (
            None
        )
        self._cached_device_id: str | None = None
        self._delivered_codes: set[str] = set()
        self.last_success_time: datetime | None = None
        self.current_tier_minutes: int | None = MID_INTERVAL_MINUTES

    @property
    def delivered_codes(self) -> set[str]:
        """Always empty: the inbox is fetched in one request, nothing is skipped."""
        return self._delivered_codes

    def _device_id(self) -> str | None:
        """Resolve (and cache) this entry's device id for event payloads."""
        if self._cached_device_id is not None:
            return self._cached_device_id
        registry = dr.async_get(self.hass)
        device = next(
            iter(
                dr.async_entries_for_config_entry(registry, self.config_entry.entry_id)
            ),
            None,
        )
        if device is not None:
            self._cached_device_id = device.id
        return self._cached_device_id

    def _apply_contents(self, parcel: dict, code: object) -> dict:
        """Put the user's own contents text over the carrier's, when there is one."""
        user_value = self.contents_store.get(code)
        if user_value is not None:
            parcel["contents"] = user_value
        return parcel

    @callback
    def async_reapply_contents(self) -> None:
        """Re-read the contents store into the published parcels, without a poll.

        Publishes new dicts: Home Assistant's current states hold the old ones,
        so changing those in place would look like no change at all.
        """
        codes: dict[int, str] = {}
        carrier_contents: dict[int, str | None] = {}

        def reapplied(parcels: list[dict]) -> list[dict]:
            fresh = []
            for parcel in parcels:
                code = self._parcel_codes.get(id(parcel), parcel.get("barcode") or "")
                carrier_value = self._carrier_contents.get(id(parcel))
                copy = self._apply_contents({**parcel, "contents": carrier_value}, code)
                codes[id(copy)] = code
                carrier_contents[id(copy)] = carrier_value
                fresh.append(copy)
            return fresh

        self.data = reapplied(self.data or [])
        self.delivered = reapplied(self.delivered)
        self._parcel_codes = codes
        self._carrier_contents = carrier_contents
        self.async_update_listeners()

    async def _async_add_windows(self, parcels: list[dict]) -> dict[str, dict]:
        """Fill the window of each parcel out for delivery; return the answers."""
        by_code = {
            parcel["barcode"]: parcel
            for parcel in parcels
            if parcel["barcode"] and parcel["status"] is ParcelStatus.OUT_FOR_DELIVERY
        }
        results = await asyncio.gather(
            *(self._tracking_client.async_get_parcel(code) for code in by_code),
            return_exceptions=True,
        )
        answers: dict[str, dict] = {}
        windows: dict[str, tuple[str | None, str | None]] = {}
        for (code, parcel), result in zip(by_code.items(), results, strict=True):
            if isinstance(result, dict):
                answers[code] = result
                windows[code] = forecast_window(result)
            else:
                if isinstance(result, BaseException):
                    if not isinstance(
                        result, (HermesApiError, aiohttp.ClientError, TimeoutError)
                    ):
                        raise result
                    _LOGGER.debug("Hermes tracking lookup failed: %s", result)
                windows[code] = self._windows.get(code, (None, None))
            parcel["planned_from"], parcel["planned_to"] = planned_for_status(
                parcel["status"], *windows[code]
            )
        self._windows = windows
        return answers

    def _next_interval(self, active: list[dict], answers: dict[str, dict]) -> timedelta:
        """Set the tier; faster than normal only while following a driver."""
        now = dt_util.now()
        self.current_tier_minutes = MID_INTERVAL_MINUTES
        following = self._cadence.after_poll(self.live, answers)
        if live_postal_code(self.config_entry.options) and not _in_quiet_window(now):
            entry_id = self.config_entry.entry_id
            if following is not None:
                return following
            tier = _hottest_tier_minutes(active, now)
            if tier is not None and tier < MID_INTERVAL_MINUTES:
                self.current_tier_minutes = tier
                return timedelta(minutes=tier + _stagger_minutes(entry_id))
        return timedelta(minutes=MID_INTERVAL_MINUTES)

    async def _async_update_data(self) -> list[dict]:
        try:
            return await self._async_poll()
        except Exception:
            # The base class keeps the last interval after a failure, which
            # must not stay the live one.
            following = self._cadence.after_failure()
            if following is None or _in_quiet_window(dt_util.now()):
                following = timedelta(minutes=MID_INTERVAL_MINUTES)
            self.update_interval = following
            raise

    async def _async_poll(self) -> list[dict]:
        """Fetch the inbox, complete it from the public lookup and publish it."""
        try:
            shipments = await self._client.async_get_shipments()
        except HermesAccountReauthRequired as err:
            raise ConfigEntryAuthFailed(
                "Hermes account needs reauthentication"
            ) from err
        except HermesAccountCompatibilityError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="request_refused"
            ) from err
        except HermesAccountApiError as err:
            raise UpdateFailed("Unable to update Hermes account inbox") from err

        include_history = bool(
            self.config_entry.options.get(CONF_INCLUDE_HISTORY, DEFAULT_INCLUDE_HISTORY)
        )
        parcels = [
            normalize_account_parcel(raw, include_history=include_history)
            for raw in shipments
        ]
        # Before any shared state changes: async_reapply_contents can run while
        # this waits, and must find the previous poll's state complete.
        answers = await self._async_add_windows(parcels)
        self.live = await async_get_drivers(
            self._tracking_client, self.config_entry.options, parcels, answers
        )
        add_stops_away(parcels, self.live)
        self._carrier_contents = {id(p): p.get("contents") for p in parcels}
        for parcel in parcels:
            self._apply_contents(parcel, parcel["barcode"] or "")
        self._parcel_codes = {id(p): p["barcode"] or "" for p in parcels}
        self.known_codes = frozenset(
            normalize_code(parcel["barcode"]) for parcel in parcels if parcel["barcode"]
        )
        active = sort_parcels_by_ts(
            [parcel for parcel in parcels if not parcel["delivered"]], "planned_from"
        )
        delivered_sorted = sort_parcels_by_ts(
            [parcel for parcel in parcels if parcel["delivered"]],
            "delivered_at",
            descending=True,
        )
        self.delivered = apply_delivered_filter(delivered_sorted, self.config_entry)

        # Active + delivered, combined so the transition to delivered is
        # visible in one set — same shape the tracking coordinator diffs.
        # Events and remembered state cover every parcel; the retention option
        # only limits what the delivered sensor shows.
        seen = active + delivered_sorted
        fire_incoming_change_events(
            self.hass,
            seen,
            self._known_state,
            self._known_delivery_times,
            self._device_id(),
        )
        self._known_state = snapshot_states(seen)
        self._known_delivery_times = snapshot_delivery_times(seen)

        self.last_success_time = datetime.now(UTC)
        self.update_interval = self._next_interval(active, answers)
        return active
