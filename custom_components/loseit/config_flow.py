"""Config flow for Lose It!."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import LoseItAuthError, LoseItClient, LoseItError, Tokens
from .const import (
    CONF_EMAIL,
    CONF_HISTORY_DAYS,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    CONF_TOKENS,
    DEFAULT_HISTORY_DAYS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MIN_SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

_EMAIL = TextSelector(TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="username"))
_PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password"))


class LoseItConfigFlow(ConfigFlow, domain=DOMAIN):
    """Sign in once; only the resulting tokens are stored."""

    VERSION = 1

    async def _login(
        self, email: str, password: str, old: Tokens | None = None
    ) -> tuple[Tokens | None, dict[str, str]]:
        client = LoseItClient(async_get_clientsession(self.hass), old)
        try:
            tokens = await client.async_login(email.strip(), password)
            # Prove the data call works before saving anything.
            await client.async_get_database()
            return client.tokens or tokens, {}
        except LoseItAuthError:
            return None, {"base": "invalid_auth"}
        except LoseItError as err:
            _LOGGER.warning("Lose It! setup failed: %s", err)
            return None, {"base": "cannot_connect"}
        except Exception:
            _LOGGER.exception("Unexpected error signing in to Lose It!")
            return None, {"base": "unknown"}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for email and password."""
        errors: dict[str, str] = {}
        if user_input is not None:
            email = user_input[CONF_EMAIL].strip()
            tokens, errors = await self._login(email, user_input[CONF_PASSWORD])
            if tokens:
                await self.async_set_unique_id(tokens.user_id or email.lower())
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"Lose It ({email})",
                    data={CONF_EMAIL: email, CONF_TOKENS: tokens.as_dict()},
                )
        schema = vol.Schema({vol.Required(CONF_EMAIL): _EMAIL, vol.Required(CONF_PASSWORD): _PASSWORD})
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """The saved sign-in stopped working."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the password again."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            old = Tokens.from_dict(entry.data[CONF_TOKENS]) if entry.data.get(CONF_TOKENS) else None
            tokens, errors = await self._login(entry.data[CONF_EMAIL], user_input[CONF_PASSWORD], old)
            if tokens:
                return self.async_update_reload_and_abort(
                    entry, data={**entry.data, CONF_TOKENS: tokens.as_dict()}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): _PASSWORD}),
            description_placeholders={"email": entry.data.get(CONF_EMAIL, "")},
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> LoseItOptionsFlow:
        """Options."""
        return LoseItOptionsFlow()


class LoseItOptionsFlow(OptionsFlowWithReload):
    """Polling settings."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show options."""
        if user_input is not None:
            return self.async_create_entry(data={k: int(v) for k, v in user_input.items()})
        opts = self.config_entry.options

        def num(minimum: int, maximum: int, unit: str) -> NumberSelector:
            return NumberSelector(
                NumberSelectorConfig(min=minimum, max=maximum, step=1, mode=NumberSelectorMode.BOX, unit_of_measurement=unit)
            )

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_SCAN_INTERVAL, default=opts.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
                ): num(MIN_SCAN_INTERVAL, 240, "min"),
                vol.Required(
                    CONF_HISTORY_DAYS, default=opts.get(CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS)
                ): num(2, 60, "days"),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
