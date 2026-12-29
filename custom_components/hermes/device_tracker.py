"""Device trackers for Hermes: where the driver bringing a parcel is.

One tracker per parcel out for delivery once Hermes has shown its driver on
the map (``coordinator.live``). Only with the opt-in live-tracking option on
does ``coordinator.live`` hold anything.
"""

from __future__ import annotations

from homeassistant.components.device_tracker import TrackerEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import HermesConfigEntry
from .account.coordinator import HermesAccountCoordinator
from .device import ATTRIBUTION, build_device_info
from .tracking.coordinator import HermesCoordinator

PARALLEL_UPDATES = 0


def driver_unique_id(entry_id: str, barcode: str) -> str:
    """Return the unique id of the tracker for the driver bringing a parcel."""
    return f"{entry_id}_driver_{barcode}"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HermesConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add a tracker per parcel whose driver Hermes shows, and keep the set in sync."""
    coordinator = entry.runtime_data.coordinator
    registry = er.async_get(hass)
    known: set[str] = set()

    @callback
    def _sync() -> None:
        # A parcel only gets a tracker once its driver has been on the map,
        # and keeps it while out for delivery, so a round lookup that comes
        # back empty for one poll does not remove and re-add the entity.
        shown = {
            barcode
            for barcode, driver in coordinator.live.items()
            if driver["position"]
        }
        if new := shown - known:
            known.update(new)
            async_add_entities(
                HermesDriver(coordinator, entry, barcode) for barcode in sorted(new)
            )
        keep = {driver_unique_id(entry.entry_id, code) for code in coordinator.live}
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
            if entity.domain == "device_tracker" and entity.unique_id not in keep:
                # Removed via the registry, not self-removal, to avoid ghost entities.
                registry.async_remove(entity.entity_id)
        known.intersection_update(coordinator.live)

    _sync()
    entry.async_on_unload(coordinator.async_add_listener(_sync))


class HermesDriver(
    CoordinatorEntity[HermesCoordinator | HermesAccountCoordinator], TrackerEntity
):
    """Where the Hermes driver bringing one parcel is."""

    _attr_has_entity_name = True
    _attr_translation_key = "driver"
    _attr_attribution = ATTRIBUTION

    def __init__(
        self,
        coordinator: HermesCoordinator | HermesAccountCoordinator,
        entry: HermesConfigEntry,
        barcode: str,
    ) -> None:
        """Initialise the tracker."""
        super().__init__(coordinator)
        self._barcode = barcode
        self._attr_unique_id = driver_unique_id(entry.entry_id, barcode)
        self._attr_translation_placeholders = {"barcode": barcode}
        self._attr_device_info = build_device_info(entry)  # type: ignore[assignment]  # TrackerEntity types it None, but a device is allowed
        self._read()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._read()
        super()._handle_coordinator_update()

    def _read(self) -> None:
        driver = self.coordinator.live.get(self._barcode) or {}
        position = driver.get("position")
        stops = driver.get("stops_away")
        self._attr_available = position is not None
        self._attr_latitude = position["latitude"] if position else None
        self._attr_longitude = position["longitude"] if position else None
        self._attr_location_accuracy = 0
        self._attr_extra_state_attributes = {
            "barcode": self._barcode,
            "stops_remaining": stops,
            "stops_remaining_is_minimum": bool(driver.get("stops_away_is_minimum")),
            "next_stop": stops == 1,
        }

    @property
    def available(self) -> bool:
        """Available while the poll works and Hermes shows the driver."""
        return super().available and self._attr_available
