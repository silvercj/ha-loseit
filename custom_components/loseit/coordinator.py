"""Polling coordinator for Lose It!."""

from __future__ import annotations

from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import LoseItAuthError, LoseItClient, LoseItData, LoseItError, parse_database
from .const import (
    CONF_HISTORY_DAYS,
    CONF_SCAN_INTERVAL,
    CONF_TOKENS,
    DEFAULT_HISTORY_DAYS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


class LoseItCoordinator(DataUpdateCoordinator[LoseItData]):
    """Downloads the snapshot and works out today's totals."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: LoseItClient) -> None:
        minutes = int(entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(minutes=minutes),
        )
        self.client = client
        self.raw: bytes | None = None  # last snapshot, for the services

    def _save_tokens(self) -> None:
        if self.client.tokens_changed and self.client.tokens:
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data={**self.config_entry.data, CONF_TOKENS: self.client.tokens.as_dict()},
            )
            self.client.tokens_changed = False

    async def _async_update_data(self) -> LoseItData:
        try:
            raw = await self.client.async_get_database()
        except LoseItAuthError as err:
            self._save_tokens()
            raise ConfigEntryAuthFailed(str(err)) from err
        except LoseItError as err:
            self._save_tokens()
            raise UpdateFailed(str(err)) from err
        self._save_tokens()
        self.raw = raw
        days = int(self.config_entry.options.get(CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS))
        today = dt_util.now().date()
        try:
            return await self.hass.async_add_executor_job(parse_database, raw, today, days)
        except LoseItError as err:
            raise UpdateFailed(str(err)) from err
