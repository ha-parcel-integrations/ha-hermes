"""Hermes parcel tracker custom component for Home Assistant."""

from __future__ import annotations

from dataclasses import dataclass
import logging

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .account.client import HermesAccountClient
from .account.coordinator import HermesAccountCoordinator
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_REFRESH_TOKEN,
    CONF_SOURCE,
    DOMAIN,
    PLATFORMS,
    SOURCE_ACCOUNT,
    SOURCE_TRACKING,
)
from .contents import ContentsStore
from .services import async_setup_services, async_unload_services
from .tracking.api import HermesApiClient
from .tracking.coordinator import HermesCoordinator

_LOGGER = logging.getLogger(__name__)


@dataclass
class HermesData:
    """Runtime data attached to the Hermes config entry."""

    client: HermesApiClient | HermesAccountClient
    coordinator: HermesCoordinator | HermesAccountCoordinator


type HermesConfigEntry = ConfigEntry[HermesData]
HermesAnyCoordinator = HermesCoordinator | HermesAccountCoordinator


async def async_setup_entry(hass: HomeAssistant, entry: HermesConfigEntry) -> bool:
    """Set up Hermes from a config entry."""
    client: HermesApiClient | HermesAccountClient
    coordinator: HermesCoordinator | HermesAccountCoordinator
    is_account = entry.data.get(CONF_SOURCE, SOURCE_TRACKING) == SOURCE_ACCOUNT
    if is_account:

        async def async_store_tokens(tokens: dict[str, str]) -> None:
            hass.config_entries.async_update_entry(
                entry,
                data={
                    **entry.data,
                    CONF_ACCESS_TOKEN: tokens[CONF_ACCESS_TOKEN],
                    CONF_REFRESH_TOKEN: tokens[CONF_REFRESH_TOKEN],
                },
            )

        client = HermesAccountClient(
            async_get_clientsession(hass),
            access_token=entry.data.get(CONF_ACCESS_TOKEN),
            refresh_token=entry.data.get(CONF_REFRESH_TOKEN),
            token_callback=async_store_tokens,
        )
        coordinator = HermesAccountCoordinator(
            hass, client, HermesApiClient(async_get_clientsession(hass)), entry
        )
    else:
        # No auth: Hermes tracking is public, so the HA-managed session is
        # fine. Entries created before the account source existed carry no
        # source key and land here.
        client = HermesApiClient(async_get_clientsession(hass))
        coordinator = HermesCoordinator(hass, client, entry)

    # Fetch initial data here, before forwarding to platforms. Raising
    # ConfigEntryNotReady from a forwarded platform is too late for HA to catch
    # cleanly (it logs a warning and half-sets-up the entry); doing the first
    # refresh here lets a transient failure fail the whole entry so HA retries
    # it with backoff.
    await coordinator.contents_store.async_load()
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = HermesData(client=client, coordinator=coordinator)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Apply option changes (added/removed parcels, history) live via a
    # coordinator refresh — no reload — so per-parcel sensors appear and
    # disappear immediately. The update listener does NOT reload, so it does
    # not trip the config-entry-listener deprecation. This is also the resume
    # path after polling fully suspended: adding a parcel back triggers this
    # refresh, which recomputes the tier and re-arms scheduling.
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    async_setup_services(hass, hub=not is_account)

    return True


async def _async_options_updated(hass: HomeAssistant, entry: HermesConfigEntry) -> None:
    """Apply changed options by refreshing the coordinator."""
    await entry.runtime_data.coordinator.async_request_refresh()


async def async_unload_entry(hass: HomeAssistant, entry: HermesConfigEntry) -> bool:
    """Unload the Hermes config entry."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    # Drop a service when the last entry that needs it goes, so unloading one
    # entry never breaks the others.
    others = [
        other
        for other in hass.config_entries.async_entries(DOMAIN)
        if other.entry_id != entry.entry_id and other.state is ConfigEntryState.LOADED
    ]
    hubs_left = any(
        other.data.get(CONF_SOURCE, SOURCE_TRACKING) == SOURCE_TRACKING
        for other in others
    )
    async_unload_services(hass, hubs_left=hubs_left, entries_left=bool(others))
    return True


async def async_remove_entry(hass: HomeAssistant, entry: HermesConfigEntry) -> None:
    """Delete the contents the user set for the removed entry."""
    await ContentsStore(hass, entry.entry_id).async_remove()
