"""Lose It!: read-only food log totals in Home Assistant."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_change

from .api import LoseItClient, Tokens
from .const import CONF_TOKENS
from .coordinator import LoseItCoordinator
from .services import async_setup_services

PLATFORMS = [Platform.SENSOR]

type LoseItConfigEntry = ConfigEntry[LoseItCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: LoseItConfigEntry) -> bool:
    """Set up Lose It! from a config entry."""
    client = LoseItClient(async_get_clientsession(hass), Tokens.from_dict(entry.data[CONF_TOKENS]))
    coordinator = LoseItCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    async_setup_services(hass)

    async def _new_day(_now) -> None:
        await coordinator.async_request_refresh()

    # Roll "today" over just after midnight instead of waiting for the next poll.
    entry.async_on_unload(async_track_time_change(hass, _new_day, hour=0, minute=0, second=30))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: LoseItConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
