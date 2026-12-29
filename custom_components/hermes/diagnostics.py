"""Diagnostics support for the Hermes parcel tracker integration."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import HermesConfigEntry

# Diagnostics are pasted into public issues, so redact anything that identifies
# a person, address or specific parcel. The confirmed Paket payload is mostly
# non-PII (`barcode`, `parcelProgress` events), but a real 200 may carry
# sender / recipient / address / zip fields the widget reads — those are
# redacted defensively (over-redacting is harmless). Walk one real response and
# check every leaf when available; nested address blocks are the usual miss.
TO_REDACT = {
    # canonical fields we publish ourselves
    "tracking_code",
    "barcode",
    "sender",
    "receiver",
    "contents",
    "url",
    # carrier payload fields (confirmed + defensively-added)
    "recipient",
    "recipientAddress",
    "RecipientZipCode",
    "PickupZipCode",
    "deliveryAddress",
    "pickupAddress",
    "address",
    "postalCode",
    "postal_code",
    "zipCode",
    "city",
    "street",
    "email",
    "name",
    "signature",
    # account source: credentials, and the receiver / place fields of
    # GET /shipments (``address`` above already covers the receiver block)
    "username",
    "password",
    "access_token",
    "refresh_token",
    "firstName",
    "companyName",
    "destination",
    "externalId",
    "raw_status",
    "longText",
    "shortText",
    "statusHistoryText",
    "statusHistoryShortText",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: HermesConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for the Hermes config entry."""
    coordinator = entry.runtime_data.coordinator

    return {
        "entry_data": async_redact_data(dict(entry.data), TO_REDACT),
        "entry_options": async_redact_data(dict(entry.options), TO_REDACT),
        "polling": {
            "current_tier_minutes": coordinator.current_tier_minutes,
            "update_interval_seconds": (
                coordinator.update_interval.total_seconds()
                if coordinator.update_interval
                else None
            ),
        },
        "counts": {
            "incoming_active": len(coordinator.data or []),
            "delivered": len(coordinator.delivered or []),
            "skipped_from_fetch": len(coordinator.delivered_codes),
        },
        # How many, never where: a position comes near the user's address.
        "drivers_on_map": sum(
            1 for driver in coordinator.live.values() if driver["position"]
        ),
        "incoming": async_redact_data(coordinator.data or [], TO_REDACT),
        "delivered": async_redact_data(coordinator.delivered or [], TO_REDACT),
    }
