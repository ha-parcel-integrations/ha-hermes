"""Tests for the pure parcel-mapping helpers.

These need no Home Assistant instance — the whole point of keeping
``parcels.py`` free of I/O is that the carrier-specific mapping (the part you
rewrite per carrier) can be tested as plain functions.
"""

from datetime import UTC, datetime, timedelta

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hermes.const import (
    CAPABILITIES,
    CAPABILITIES_BY_VARIANT,
    CONF_DELIVERED_FILTER_AMOUNT,
    CONF_DELIVERED_FILTER_TYPE,
    DOMAIN,
    KNOWN_CAPABILITIES,
    PENDING_CAPABILITIES_BY_VARIANT,
    ParcelStatus,
)
from custom_components.hermes.tracking import parcels as parcels_module
from custom_components.hermes.tracking.parcels import (
    apply_delivered_filter,
    build_history,
    format_dimensions,
    map_event_status,
    map_parcel_status,
    normalize_parcel,
    parse_iso,
    sort_parcels_by_ts,
    to_iso_timestamp,
)

from .payloads import (
    active_sample,
    delivered_sample,
    dropoff_delivered_sample,
    event,
    pickup_sample,
)

# ---------------------------------------------------------------------------
# map_parcel_status / map_event_status
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("ANNOUNCED", ParcelStatus.REGISTERED),
        ("ORDER_INFO_RECEIVED", ParcelStatus.REGISTERED),
        ("PREANNOUNCED", ParcelStatus.REGISTERED),
        ("SORTED", ParcelStatus.IN_TRANSIT),
        ("SHIPMENT_PICKED_UP", ParcelStatus.IN_TRANSIT),
        ("HANDED_OVER_TO_HERMES", ParcelStatus.IN_TRANSIT),
        ("IN_TRANSIT", ParcelStatus.IN_TRANSIT),
        ("ARRIVED_AT_DEPOT", ParcelStatus.IN_TRANSIT),
        ("ARRIVED_AT_DELIVERY_DEPOT", ParcelStatus.IN_TRANSIT),
        ("DELIVERY_TOUR_STARTED", ParcelStatus.OUT_FOR_DELIVERY),
        ("OUT_FOR_DELIVERY", ParcelStatus.OUT_FOR_DELIVERY),
        ("NEXT_STOP", ParcelStatus.OUT_FOR_DELIVERY),
        ("PARCELSHOP_ITEMS_FOR_COLLECTION", ParcelStatus.AT_PICKUP_POINT),
        ("DELIVERED_HOMEDELIVERY", ParcelStatus.DELIVERED),
        ("DELIVERED_NEIGHBOUR", ParcelStatus.DELIVERED),
        ("DELIVERED_PARCELBOX", ParcelStatus.DELIVERED),
        ("DELIVERED_DROPOFF", ParcelStatus.DELIVERED),
        ("DELIVERED", ParcelStatus.DELIVERED),
        ("DELIVERED_INHOUSE", ParcelStatus.DELIVERED),
        ("ATG_OUT_OF_WAREHOUSE", ParcelStatus.REGISTERED),
        ("HANDED_OVER", ParcelStatus.IN_TRANSIT),
        ("PICKED_UP", ParcelStatus.IN_TRANSIT),
        ("READY_FOR_PICKUP", ParcelStatus.AT_PICKUP_POINT),
        ("RETOURE_DELIVERED", ParcelStatus.RETURNING),
        ("DELIVERY_FAILED", ParcelStatus.PROBLEM),
        ("PICKED_UP_BY_RECIPIENT", ParcelStatus.DELIVERED),
        ("COLLECTED", ParcelStatus.DELIVERED),
        ("PARCELSHOP_DROP_OFF", ParcelStatus.REGISTERED),
        ("PARCELSHOP_COLLECTED_BY_DRIVER", ParcelStatus.IN_TRANSIT),
        ("RETURN_DELIVERED_TO_SENDER", ParcelStatus.RETURNING),
        ("RETURN_TO_SENDER", ParcelStatus.RETURNING),
        ("NOT_DELIVERABLE", ParcelStatus.PROBLEM),
    ],
)
def test_map_parcel_status_known(code, expected):
    assert map_parcel_status(code) == expected


def test_map_event_status_edl_booked_dropoff_stays_unmapped():
    """A deliberate non-mapping: a delivery-preference booking, not a location
    movement — see the comment above ``_STATUS_MAP`` in parcels.py."""
    assert map_event_status("EDL_BOOKED_DROPOFF") is None


def test_map_parcel_status_missing_is_unknown():
    assert map_parcel_status(None) == ParcelStatus.UNKNOWN
    assert map_parcel_status("") == ParcelStatus.UNKNOWN


def test_map_parcel_status_unmapped_is_unknown():
    assert map_parcel_status("TELEPORTED") == ParcelStatus.UNKNOWN


def test_map_event_status_missing_and_unmapped_are_none():
    """History keeps ``null`` rather than ``unknown`` so consumers can tell
    "no mapping" from "mapped to unknown"."""
    assert map_event_status(None) is None
    assert map_event_status("SOMETHING_NEW") is None
    assert map_event_status("DELIVERED_HOMEDELIVERY") == ParcelStatus.DELIVERED


def test_unmapped_status_warns_only_once(caplog):
    assert map_parcel_status("ABDUCTED") == ParcelStatus.UNKNOWN
    assert map_parcel_status("ABDUCTED") == ParcelStatus.UNKNOWN
    assert caplog.text.count("ABDUCTED") == 1
    assert "issues/new" in caplog.text


def test_payload_shape_warns_once_for_unconfirmed_fields(caplog):
    """A real payload with fields beyond the confirmed model logs them once,
    keys only, with an issue link — so a tester can map them."""
    parcels_module._payload_shape_logged = False
    raw = {
        "barcode": "1234567890123",
        "parcelProgress": [],
        "eta": "2026-07-30T10:00:00Z",
        "recipient": {"name": "should-not-be-logged"},
    }
    normalize_parcel(raw)
    normalize_parcel(raw)
    assert caplog.text.count("have not confirmed against a real") == 1
    assert "eta" in caplog.text and "recipient" in caplog.text
    assert "should-not-be-logged" not in caplog.text  # keys only, never values
    assert "issues/new" in caplog.text


def test_payload_shape_silent_for_known_fields(caplog):
    """The confirmed ``{barcode, parcelProgress}`` shape logs nothing."""
    parcels_module._payload_shape_logged = False
    normalize_parcel({"barcode": "1234567890123", "parcelProgress": []})
    assert "have not confirmed against a real" not in caplog.text


def test_payload_shape_silent_for_a_whole_real_payload(caplog):
    """Every top-level field a real 200 carries is accounted for, mapped or
    deliberately not — so a user with a normal parcel never sees this warning.
    """
    parcels_module._payload_shape_logged = False
    raw = dict.fromkeys(
        [
            "ablt",
            "address",
            "atg",
            "barcode",
            "bookedEdl",
            "forecast",
            "latestRelatedBarcode",
            "livetrackingOptions",
            "n1ParcelShopEligible",
            "n1RedirectedToParcelShop",
            "parcelAttributes",
            "parcelProgress",
            "viewParameters",
        ]
    )
    normalize_parcel(raw)
    assert "have not confirmed against a real" not in caplog.text


# ---------------------------------------------------------------------------
# timestamp helpers
# ---------------------------------------------------------------------------


def test_parse_iso_handles_z_naive_and_garbage():
    assert parse_iso("2026-04-29T13:12:42Z").tzinfo is not None
    # A naive value is assumed UTC so mixed lists still sort.
    assert parse_iso("2026-04-29T13:12:42").tzinfo == UTC
    assert parse_iso("not-a-date") is None
    assert parse_iso(None) is None


def test_to_iso_timestamp_converts_epoch_milliseconds():
    assert to_iso_timestamp(1784203767167) == "2026-07-16T12:09:27.167000+00:00"
    assert to_iso_timestamp("2026-04-29T13:12:42Z") == "2026-04-29T13:12:42Z"
    assert to_iso_timestamp(None) is None
    assert to_iso_timestamp(10**20) is None  # out of range -> None, never raises


def test_format_dimensions_needs_all_three_axes():
    assert format_dimensions(30, 20, 10) == {
        "length": 30,
        "width": 20,
        "height": 10,
        "text": "30 x 20 x 10 cm",
    }
    assert format_dimensions(30, None, 10) is None


# ---------------------------------------------------------------------------
# build_history
# ---------------------------------------------------------------------------


def test_build_history_orders_oldest_to_newest():
    history = build_history(delivered_sample()["parcelProgress"])
    assert len(history) == 4
    assert history[0]["raw_status"] == "Shipment announced"
    assert history[0]["status"] == ParcelStatus.REGISTERED
    assert history[-1]["status"] == ParcelStatus.DELIVERED


def test_build_history_caps_to_max_events():
    events = [
        event("IN_TRANSIT", f"2026-04-{day:02d}T10:00:00Z", "moved")
        for day in range(1, 26)
    ]
    assert len(build_history(events, max_events=20)) == 20


def test_build_history_handles_missing_and_malformed():
    assert build_history(None) == []
    assert build_history([{"parcelStatus": "SORTED"}]) == []  # no timestamp
    assert build_history(["not-a-dict"]) == []


def test_build_history_keeps_unparseable_timestamp_last():
    history = build_history(
        [
            event("REGISTERED", "2026-04-24T10:00:00Z", "fine"),
            event("IN_TRANSIT", "not-a-date", "odd"),
        ]
    )
    assert [entry["raw_status"] for entry in history] == ["fine", "odd"]


def test_build_history_falls_back_to_status_code_without_text():
    history = build_history([event("IN_TRANSIT", "2026-04-24T10:00:00Z", "")])
    assert history[0]["raw_status"] == "IN_TRANSIT"


# ---------------------------------------------------------------------------
# normalize_parcel — the canonical contract
# ---------------------------------------------------------------------------

CANONICAL_KEYS = [
    "carrier",
    "barcode",
    "sender",
    "receiver",
    "contents",
    "status",
    "raw_status",
    "delivered",
    "delivered_at",
    "planned_from",
    "planned_to",
    "pickup",
    "pickup_point",
    "url",
    "weight",
    "dimensions",
    "history",
    "raw",
]


def test_normalize_publishes_exactly_the_canonical_keys():
    """The aggregator and cross-carrier dashboards depend on this key set."""
    assert list(normalize_parcel(delivered_sample())) == CANONICAL_KEYS


def test_normalize_delivered_parcel():
    parcel = normalize_parcel(delivered_sample())
    assert parcel["carrier"] == "Hermes"
    assert parcel["barcode"] == "12345678901234"
    # Sender/receiver/ETA/weight are not in the confirmed T&T model — None.
    assert parcel["sender"] is None
    assert parcel["receiver"] is None
    assert parcel["status"] == ParcelStatus.DELIVERED
    assert parcel["raw_status"] == "Delivered to the recipient"
    assert parcel["delivered"] is True
    assert parcel["delivered_at"] == "2026-04-29T13:12:42Z"
    assert parcel["planned_from"] is None
    assert parcel["planned_to"] is None
    assert parcel["url"] == (
        "https://www.myhermes.de/empfangen/sendungsverfolgung/sendungsinformation#12345678901234"
    )
    assert parcel["weight"] is None
    assert parcel["dimensions"] is None
    assert parcel["history"] is None  # opt-in, default off


def test_normalize_history_is_opt_in():
    parcel = normalize_parcel(delivered_sample(), include_history=True)
    assert len(parcel["history"]) == 4
    assert parcel["history"][0]["status"] == ParcelStatus.REGISTERED


def test_capabilities_are_known_values():
    """A typo here would silently misreport this carrier on the docs site."""
    assert CAPABILITIES <= KNOWN_CAPABILITIES
    for variant, pending in PENDING_CAPABILITIES_BY_VARIANT.items():
        assert pending <= KNOWN_CAPABILITIES
        # A field cannot be both claimed and awaiting data.
        assert not (pending & CAPABILITIES_BY_VARIANT[variant])


def test_delivery_window_is_confirmed_on_tracking_only():
    """A real parcel returned the forecast window on the keyless route (#29);
    the account route has never returned one."""
    assert "delivery_window" in CAPABILITIES_BY_VARIANT["Tracking"]
    assert "delivery_window" not in PENDING_CAPABILITIES_BY_VARIANT["Tracking"]
    assert "delivery_window" not in CAPABILITIES_BY_VARIANT["Account"]
    assert "delivery_window" in PENDING_CAPABILITIES_BY_VARIANT["Account"]


def test_normalize_active_parcel():
    parcel = normalize_parcel(active_sample())
    assert parcel["status"] == ParcelStatus.OUT_FOR_DELIVERY
    assert parcel["delivered"] is False
    assert parcel["delivered_at"] is None
    # The sample carries no forecast block, so there is no window to publish.
    assert parcel["planned_from"] is None
    assert parcel["planned_to"] is None


def test_normalize_reads_the_forecast_window():
    raw = active_sample()
    raw["forecast"] = {
        "deliveryTimeFromUTC": "2026-07-30T10:00:00Z",
        "deliveryTimeToUTC": "2026-07-30T12:00:00Z",
    }
    parcel = normalize_parcel(raw)

    assert parcel["planned_from"] == "2026-07-30T10:00:00Z"
    assert parcel["planned_to"] == "2026-07-30T12:00:00Z"


def test_normalize_reads_a_real_out_for_delivery_forecast():
    raw = active_sample()
    raw["forecast"] = {
        "deliveryTimeFromUTC": "2026-12-19T09:35:00Z",
        "deliveryTimeToUTC": "2026-12-19T11:05:00Z",
        "forecastEnum": "ZFB_61_90",
    }
    raw["livetrackingOptions"] = {
        "livetrackingAvailableLater": True,
        "livetrackingAvailableNow": False,
        "livetrackingCurrentlyUnavailable": False,
        "livetrackingLaterDate": None,
    }
    parcel = normalize_parcel(raw)

    assert parcel["status"] == ParcelStatus.OUT_FOR_DELIVERY
    assert parcel["planned_from"] == "2026-12-19T09:35:00Z"
    assert parcel["planned_to"] == "2026-12-19T11:05:00Z"


def test_normalize_pickup_ready_is_a_point_estimate():
    """A parcel waiting in a shop gets a ready-from moment, not a window."""
    raw = active_sample()
    raw["forecast"] = {"pickupReadyFromUTC": "2026-07-30T09:00:00Z"}
    parcel = normalize_parcel(raw)

    assert parcel["planned_from"] == "2026-07-30T09:00:00Z"
    assert parcel["planned_to"] == "2026-07-30T23:59:59+02:00"


def test_a_parcel_waiting_in_the_shop_has_no_estimate_left():
    raw = pickup_sample()
    raw["forecast"] = {"pickupReadyFromUTC": "2026-07-30T09:00:00Z"}
    parcel = normalize_parcel(raw)

    assert parcel["status"] == ParcelStatus.AT_PICKUP_POINT
    assert parcel["planned_from"] is None
    assert parcel["planned_to"] is None


def test_normalize_ignores_a_static_forecast_bucket():
    """``staticForecast`` is a vague bucket, not a timestamp."""
    raw = active_sample()
    raw["forecast"] = {"staticForecast": "PARCELSHOP_1_2_DAYS"}
    parcel = normalize_parcel(raw)

    assert parcel["planned_from"] is None
    assert parcel["planned_to"] is None


def test_normalize_clears_the_window_once_delivered():
    raw = delivered_sample()
    raw["forecast"] = {
        "deliveryTimeFromUTC": "2026-07-30T10:00:00Z",
        "deliveryTimeToUTC": "2026-07-30T12:00:00Z",
    }
    parcel = normalize_parcel(raw)

    assert parcel["planned_from"] is None
    assert parcel["planned_to"] is None


def test_normalize_uses_sender_company_name_when_present():
    raw = active_sample()
    raw["atg"] = {"companyName": "Example Merchant"}

    assert normalize_parcel(raw)["sender"] == "Example Merchant"


def test_the_delivered_flag_outranks_a_shop_status():
    raw = pickup_sample()
    raw["parcelAttributes"] = {"delivered": True}
    parcel = normalize_parcel(raw)
    assert parcel["status"] == ParcelStatus.DELIVERED
    assert parcel["pickup"] is True


def test_normalize_pickup_parcel():
    parcel = normalize_parcel(pickup_sample())
    assert parcel["status"] == ParcelStatus.AT_PICKUP_POINT
    assert parcel["pickup"] is True
    # ParcelShop name is not in the confirmed model yet — None for now.
    assert parcel["pickup_point"] is None


def test_normalize_pending_placeholder():
    """A tracked-but-not-yet-scanned code (no events) still yields a full dict."""
    parcel = normalize_parcel({"barcode": "12345678900001"})
    assert parcel["status"] == ParcelStatus.UNKNOWN
    assert parcel["delivered"] is False
    assert parcel["raw_status"] is None
    assert parcel["weight"] is None
    assert parcel["dimensions"] is None
    assert parcel["history"] is None


def test_normalize_keeps_raw_payload():
    raw = active_sample()
    assert normalize_parcel(raw)["raw"] is raw


def test_normalize_raw_status_falls_back_to_parcel_status_without_text():
    raw = {
        "barcode": "12345678900002",
        "parcelProgress": [
            {
                "timestamp": "2026-04-24T10:00:00Z",
                "status": "",
                "parcelStatus": "SORTED",
            }
        ],
    }
    assert normalize_parcel(raw)["raw_status"] == "SORTED"


def test_normalize_raw_status_prefers_history_text_over_outcome_bucket():
    """ha-hermes#1: the latest event's ``status`` field is a generic outcome
    bucket (``FINISHED``), not display text — ``historyText`` is."""
    parcel = normalize_parcel(dropoff_delivered_sample())
    assert parcel["raw_status"] == "Die Sendung wurde an einem Ablageort hinterlegt."
    assert parcel["raw_status"] != "FINISHED"


def test_normalize_dropoff_delivery_maps_to_delivered():
    """The real ha-hermes#1 payload: DELIVERED_DROPOFF is mapped, and the
    pre-collection legs (PARCELSHOP_DROP_OFF, EDL_BOOKED_DROPOFF,
    PARCELSHOP_COLLECTED_BY_DRIVER) don't crash the mapping."""
    parcel = normalize_parcel(dropoff_delivered_sample())
    assert parcel["status"] == ParcelStatus.DELIVERED
    assert parcel["delivered"] is True
    assert parcel["delivered_at"] == "2026-08-10T08:16:21.025Z"


def test_normalize_parcel_attributes_rescue_delivered_for_an_unmapped_status():
    """Even if a future terminal ``parcelStatus`` isn't mapped yet, ``delivered``
    stays correct via ``parcelAttributes`` — the fix for ha-hermes#1, where
    ``delivered`` stayed ``False`` for a release because only the parcelStatus
    mapping was consulted."""
    raw = {
        "barcode": "12345678900003",
        "parcelAttributes": {
            "delivered": True,
            "deliveredTimestamp": "2026-08-10T08:16:21.025Z",
        },
        "parcelProgress": [
            {
                "timestamp": "2026-08-10T08:16:21.025Z",
                "status": "FINISHED",
                "parcelStatus": "SOME_NEW_TERMINAL_STATUS",
                "historyText": "Some new terminal event.",
            }
        ],
    }
    parcel = normalize_parcel(raw)
    assert parcel["status"] == ParcelStatus.DELIVERED
    assert parcel["delivered"] is True
    assert parcel["delivered_at"] == "2026-08-10T08:16:21.025Z"


# ---------------------------------------------------------------------------
# sort_parcels_by_ts
# ---------------------------------------------------------------------------


def test_sort_parcels_ascending_puts_unparseable_last():
    parcels = [
        {"barcode": "a", "planned_from": "2026-05-02T10:00:00Z"},
        {"barcode": "b", "planned_from": None},
        {"barcode": "c", "planned_from": "2026-05-01T10:00:00Z"},
    ]
    ordered = [p["barcode"] for p in sort_parcels_by_ts(parcels, "planned_from")]
    assert ordered == ["c", "a", "b"]


def test_sort_parcels_descending_still_puts_unparseable_last():
    parcels = [
        {"barcode": "a", "delivered_at": "2026-05-02T10:00:00Z"},
        {"barcode": "b", "delivered_at": "nonsense"},
        {"barcode": "c", "delivered_at": "2026-05-01T10:00:00Z"},
    ]
    ordered = [
        p["barcode"]
        for p in sort_parcels_by_ts(parcels, "delivered_at", descending=True)
    ]
    assert ordered == ["a", "c", "b"]


# ---------------------------------------------------------------------------
# apply_delivered_filter
# ---------------------------------------------------------------------------


def _entry(filter_type: str, amount: int) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        options={
            CONF_DELIVERED_FILTER_TYPE: filter_type,
            CONF_DELIVERED_FILTER_AMOUNT: amount,
        },
        unique_id=DOMAIN,
    )


def _delivered_pair() -> list[dict]:
    now = datetime.now(UTC)
    return [
        {"barcode": "RECENT", "delivered_at": (now - timedelta(days=1)).isoformat()},
        {"barcode": "OLD", "delivered_at": (now - timedelta(days=30)).isoformat()},
    ]


def test_delivered_filter_by_days():
    kept = apply_delivered_filter(_delivered_pair(), _entry("days", 7))
    assert [p["barcode"] for p in kept] == ["RECENT"]


def test_delivered_filter_by_count():
    parcels = _delivered_pair()
    assert apply_delivered_filter(parcels, _entry("parcels", 1)) == parcels[:1]


def test_delivered_filter_keeps_unparseable_timestamp():
    """Better to show a parcel with a broken date than to silently drop it."""
    parcels = [{"barcode": "WEIRD", "delivered_at": "nonsense"}]
    assert apply_delivered_filter(parcels, _entry("days", 7)) == parcels
