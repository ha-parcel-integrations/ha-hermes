"""Coordinator for the Hermes parcel tracker integration.

Fetching and event firing only — the parcel mapping lives in :mod:`.parcels`.
That split is what lets the account-based variant swap this file out without
duplicating the mapping code.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import hashlib
import logging

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from ..const import (
    CONF_INCLUDE_HISTORY,
    CONF_PARCELS,
    CONF_TRACKING_CODE,
    DEFAULT_INCLUDE_HISTORY,
    DOMAIN,
    HOT_INTERVAL_MINUTES,
    HOT_LOOKAHEAD_HOURS,
    MID_INTERVAL_MINUTES,
    QUIET_WINDOW_END_HOUR,
    QUIET_WINDOW_START_HOUR,
    STAGGER_MINUTES,
    ParcelStatus,
)
from ..contents import ContentsStore, normalize_code
from ..events import (
    fire_incoming_change_events,
    snapshot_delivery_times,
    snapshot_states,
)
from ..live_delivery import LiveCadence, add_stops_away, async_get_drivers
from .api import HermesApiClient, HermesApiError
from .parcels import apply_delivered_filter, normalize_parcel, sort_parcels_by_ts

_LOGGER = logging.getLogger(__name__)


def _stagger_minutes(entry_id: str) -> int:
    """Deterministic per-install offset, stable across restarts."""
    digest = hashlib.sha256(entry_id.encode()).hexdigest()
    return int(digest, 16) % STAGGER_MINUTES


def _in_quiet_window(moment: datetime) -> bool:
    """Whether ``moment`` (local time) falls in the no-polling window."""
    return QUIET_WINDOW_START_HOUR <= moment.hour < QUIET_WINDOW_END_HOUR


def _next_anchor(now: datetime) -> datetime:
    """Return the next of the two daily anchors (00:00 / 06:00 local)."""
    six_today = now.replace(
        hour=QUIET_WINDOW_END_HOUR, minute=0, second=0, microsecond=0
    )
    if now < six_today:
        return six_today
    return (now + timedelta(days=1)).replace(
        hour=QUIET_WINDOW_START_HOUR, minute=0, second=0, microsecond=0
    )


def _hottest_tier_minutes(active_parcels: list[dict], now: datetime) -> int | None:
    """Tier for the barcode-based model (Section 2.1).

    ``None`` means "stop polling entirely" — nothing is tracked, or every
    tracked parcel is already delivered (already filtered out of
    ``active_parcels`` by the caller).
    """
    if not active_parcels:
        return None

    for parcel in active_parcels:
        if parcel["status"] != ParcelStatus.OUT_FOR_DELIVERY:
            continue
        planned_from = parcel.get("planned_from")
        if not planned_from:
            return HOT_INTERVAL_MINUTES
        planned_dt = dt_util.parse_datetime(planned_from)
        if planned_dt is None:
            return HOT_INTERVAL_MINUTES
        if dt_util.as_utc(now) >= dt_util.as_utc(planned_dt) - timedelta(
            hours=HOT_LOOKAHEAD_HOURS
        ):
            return HOT_INTERVAL_MINUTES

    return MID_INTERVAL_MINUTES


# Home Assistant floors the loop time when it schedules a refresh, so a poll
# aimed exactly at an anchor can fire up to a second early, land just outside
# the quiet window and reschedule itself for the same anchor in a tight loop.
_ANCHOR_SLACK = timedelta(seconds=2)


def _next_update_interval(
    now: datetime, tier_minutes: int | None, entry_id: str
) -> timedelta | None:
    """Turn a tier into the coordinator's next ``update_interval``.

    ``None`` fully suspends scheduling (``DataUpdateCoordinator`` honours
    this natively). Otherwise, clamp the naive next-due time forward to the
    next anchor whenever it would land inside the quiet window — including
    when ``now`` itself is already inside it (an anchor poll computing its
    own follow-up).
    """
    if tier_minutes is None:
        return None

    if _in_quiet_window(now):
        return _next_anchor(now) - now + _ANCHOR_SLACK

    stagger = timedelta(minutes=_stagger_minutes(entry_id))
    candidate = now + timedelta(minutes=tier_minutes) + stagger
    if _in_quiet_window(candidate):
        return _next_anchor(now) - now + _ANCHOR_SLACK
    return candidate - now


class HermesCoordinator(DataUpdateCoordinator[list[dict]]):
    """Polls each tracked parcel and publishes the canonical parcel lists.

    This carrier has no account or parcel feed, so the tracked parcels are the
    tracking codes the user entered (stored in the entry options). Each is
    fetched individually and merged into one list; ``coordinator.data`` is the
    active (not-yet-delivered) parcels, ``self.delivered`` the rest.
    """

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        client: HermesApiClient,
        entry: ConfigEntry,
    ) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            # Passing config_entry makes self.config_entry available on the
            # base class, which every helper below relies on.
            config_entry=entry,
            name=DOMAIN,
            # Recomputed at the end of every refresh — start with the hot
            # cadence so the very first poll, right after setup, happens
            # promptly regardless of what it finds.
            update_interval=timedelta(minutes=HOT_INTERVAL_MINUTES),
        )
        self._client = client
        self.contents_store = ContentsStore(hass, entry.entry_id)
        # Every code this entry lists, delivered ones past the retention filter
        # included: update_contents asks which entry a code belongs to.
        self.known_codes: frozenset[str] = frozenset()
        self.delivered: list[dict] = []
        # barcode -> the driver bringing it, for each parcel out for delivery,
        # only with the live-tracking option on. Kept out of ``raw``, events and
        # diagnostics: the position comes near the user's address.
        self.live: dict[str, dict] = {}
        self._cadence = LiveCadence(entry.entry_id)
        # id(published parcel) -> the code it was requested with: the contents
        # store is keyed on the latter, and a response may carry another number
        # or none at all.
        self._parcel_codes: dict[int, str] = {}
        # tracking_code -> last successful raw payload, so a transient fetch
        # failure or a not-found blip keeps the parcel visible instead of
        # dropping its sensor. Lives for the integration's lifetime (resets on
        # restart).
        self._raw_cache: dict[str, dict] = {}
        # Tracking codes confirmed delivered on a prior refresh — excluded
        # from the fetch this cycle since a delivered parcel's payload can
        # never change again. Keyed on the code the request was made with,
        # not the barcode (a never-scanned parcel has no barcode). Lives for
        # the integration's lifetime (resets on restart).
        self._delivered_codes: set[str] = set()
        # barcode -> last seen ParcelStatus / (planned_from, planned_to).
        # ``None`` on the first refresh so events are suppressed for parcels
        # that already existed when the integration started — otherwise every
        # restart would flood users with "registered" notifications.
        self._known_state: dict[str, ParcelStatus] | None = None
        self._known_delivery_times: dict[str, tuple[str | None, str | None]] | None = (
            None
        )
        # Cached device id, attached to every fired event so device-trigger
        # automations can filter to this device.
        self._cached_device_id: str | None = None
        # Timestamp of the last successful poll (diagnostic sensor).
        self.last_success_time: datetime | None = None
        # Last tier computed by _hottest_tier_minutes — surfaced in
        # diagnostics; ``None`` before the first refresh and whenever polling
        # is fully suspended (nothing tracked, or everything delivered).
        self._current_tier_minutes: int | None = None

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

        def reapplied(parcels: list[dict]) -> list[dict]:
            fresh = []
            for parcel in parcels:
                code = self._parcel_codes.get(id(parcel), parcel.get("barcode") or "")
                copy = self._apply_contents({**parcel, "contents": None}, code)
                codes[id(copy)] = code
                fresh.append(copy)
            return fresh

        self.data = reapplied(self.data or [])
        self.delivered = reapplied(self.delivered)
        self._parcel_codes = codes
        self.async_update_listeners()

    @property
    def current_tier_minutes(self) -> int | None:
        """Tier minutes computed on the last refresh (diagnostics only)."""
        return self._current_tier_minutes

    @property
    def delivered_codes(self) -> set[str]:
        """Tracking codes currently skipped from the fetch (diagnostics only)."""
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

    def _tracked(self) -> list[str]:
        """Return the configured tracking codes."""
        return [
            item[CONF_TRACKING_CODE]
            for item in self.config_entry.options.get(CONF_PARCELS, [])
            if item.get(CONF_TRACKING_CODE)
        ]

    @property
    def _include_history(self) -> bool:
        """Whether the opt-in per-parcel history option is enabled."""
        return bool(
            self.config_entry.options.get(CONF_INCLUDE_HISTORY, DEFAULT_INCLUDE_HISTORY)
        )

    async def _async_update_data(self) -> list[dict]:
        try:
            return await self._async_poll()
        except Exception:
            # The base class keeps the last interval after a failure, which
            # after an overnight poll is the whole quiet window.
            now = dt_util.now()
            tier = _hottest_tier_minutes(self.data or [], now)
            self.update_interval = _next_update_interval(
                now,
                tier if tier is not None else MID_INTERVAL_MINUTES,
                self.config_entry.entry_id,
            )
            following = self._cadence.after_failure()
            if following is not None and not _in_quiet_window(now):
                self.update_interval = following
            raise

    async def _async_poll(self) -> list[dict]:
        """Fetch every tracked parcel and split into active vs delivered."""
        codes = self._tracked()

        # Drop cache entries for parcels the user no longer follows, so the
        # cache stays bounded.
        tracked_codes = set(codes)
        self._raw_cache = {
            code: raw for code, raw in self._raw_cache.items() if code in tracked_codes
        }
        self._delivered_codes &= tracked_codes

        # A delivered parcel's payload can never change again, so it is
        # dropped from the fetch — not from ``codes``/the options list, which
        # stays untouched until the user removes it by hand.
        codes_to_fetch = [code for code in codes if code not in self._delivered_codes]

        results = await asyncio.gather(
            *(self._client.async_get_parcel(code) for code in codes_to_fetch),
            return_exceptions=True,
        )

        raws_by_code: dict[str, dict] = {}
        # Only answers from this poll: a cached one may offer a map that ended.
        fresh_answers: dict[str, dict] = {}
        errors = 0
        for code, result in zip(codes_to_fetch, results, strict=True):
            if isinstance(result, BaseException):
                if not isinstance(result, (HermesApiError, aiohttp.ClientError)):
                    raise result
                errors += 1
                _LOGGER.warning("Hermes fetch failed for %s: %s", code, result)
                cached = self._raw_cache.get(code)
                if cached is not None:
                    raws_by_code[code] = cached
                continue

            if result is None:
                # Unknown code, or not scanned yet. Keep prior data if we have
                # it, otherwise show a pending placeholder so the user still
                # sees the parcel they asked us to track.
                raws_by_code[code] = self._raw_cache.get(code) or {"barcode": code}
                continue

            # The response's own barcode can be missing on edge payloads; fall
            # back to the code we asked for so the sensor keeps its key.
            result.setdefault("barcode", code)
            self._raw_cache[code] = result
            raws_by_code[code] = result
            fresh_answers[result["barcode"]] = result

        # Codes skipped from the fetch above (already confirmed delivered) —
        # re-add their cached payload so the delivered sensor keeps its data
        # until the retention filter drops it.
        for code in self._delivered_codes:
            cached = self._raw_cache.get(code)
            if cached is not None:
                raws_by_code[code] = cached

        if codes_to_fetch and errors == len(codes_to_fetch) and not raws_by_code:
            raise UpdateFailed("Hermes unreachable for all tracked parcels")

        # A parcel that has never been fetched successfully still needs its
        # place in the data: without it the sensor is dropped from the registry
        # and polling can stop before the parcel is ever retried.
        never_fetched = {code for code in codes_to_fetch if code not in raws_by_code}
        for code in never_fetched:
            raws_by_code[code] = {"barcode": code}

        include_history = self._include_history
        entries = [
            (code, normalize_parcel(raw, include_history=include_history))
            for code, raw in raws_by_code.items()
        ]
        # Before any shared state changes: async_reapply_contents can run while
        # this waits, and must find the previous poll's state complete.
        self.live = await async_get_drivers(
            self._client,
            self.config_entry.options,
            [parcel for _, parcel in entries],
            fresh_answers,
        )
        add_stops_away([parcel for _, parcel in entries], self.live)
        for code, parcel in entries:
            self._apply_contents(parcel, code)
        self._parcel_codes = {id(parcel): code for code, parcel in entries}
        self.known_codes = frozenset(
            normalize_code(value)
            for code, parcel in entries
            for value in (code, parcel.get("barcode"))
            if value
        )
        active = [parcel for _, parcel in entries if not parcel["delivered"]]
        delivered = [parcel for _, parcel in entries if parcel["delivered"]]
        # Rebuilt fresh from this cycle's data — a code whose payload just
        # flipped to delivered is skipped starting next cycle; one that
        # somehow un-delivers (should not happen, but the fetch list must
        # never permanently drop a code) rejoins it automatically.
        self._delivered_codes = {
            code for code, parcel in entries if parcel["delivered"]
        }

        delivered_sorted = sort_parcels_by_ts(
            delivered, "delivered_at", descending=True
        )
        self.delivered = apply_delivered_filter(delivered_sorted, self.config_entry)
        normalized_active = sort_parcels_by_ts(active, "planned_from")

        # Events and remembered state cover every parcel; the retention option
        # only limits what the delivered sensor shows. A never-fetched parcel
        # stays out: its placeholder status is not the carrier's, and the first
        # real one would otherwise fire as a change or a delivery. One already
        # known keeps its remembered state.
        incoming = [
            parcel
            for parcel in normalized_active + delivered_sorted
            if self._parcel_codes[id(parcel)] not in never_fetched
            or parcel["barcode"] in (self._known_state or {})
        ]
        self._fire_change_events(incoming)
        self._known_state = snapshot_states(incoming)
        self._known_delivery_times = snapshot_delivery_times(incoming)

        # Only stamp the diagnostic timestamp when at least one fetch actually
        # succeeded (or nothing needed fetching) — a poll served entirely from
        # cache must not present itself as a successful update.
        if not codes_to_fetch or errors < len(codes_to_fetch):
            self.last_success_time = datetime.now(UTC)

        now = dt_util.now()
        self._current_tier_minutes = _hottest_tier_minutes(normalized_active, now)
        self.update_interval = _next_update_interval(
            now, self._current_tier_minutes, self.config_entry.entry_id
        )
        following = self._cadence.after_poll(self.live, fresh_answers)
        if following is not None and not _in_quiet_window(now):
            self.update_interval = following
        return normalized_active

    def _fire_change_events(self, parcels: list[dict]) -> None:
        """Fire the shared event set for this cycle's parcels."""
        fire_incoming_change_events(
            self.hass,
            parcels,
            self._known_state,
            self._known_delivery_times,
            self._device_id(),
        )
