"""Diagnostics for Lose It! (no tokens, no food names)."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from . import LoseItConfigEntry
from .api import _jwt_claims


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: LoseItConfigEntry) -> dict[str, Any]:
    """Return the database layout and today's numbers, without secrets."""
    data = entry.runtime_data.data
    tokens = entry.data.get("tokens", {})
    return {
        "options": dict(entry.options),
        "token_expires_at": tokens.get("expires_at"),
        "header_profile": tokens.get("profile"),
        "has_numeric_user_id": str(tokens.get("user_id", "")).isdigit(),
        "token_claim_names": sorted(_jwt_claims(tokens.get("access_token", ""))),
        "database_bytes": data.database_bytes if data else None,
        "nutrients_available": data.nutrients_available if data else None,
        "today": {
            "entries": len(data.today.foods),
            "nutrients": data.today.nutrients,
            "budget": data.today.budget,
            "exercise": data.today.exercise,
            "app_banner_calories": data.today.app_food_calories,
        }
        if data
        else None,
        # Table and column names only, to adapt the parser if Lose It! changes.
        "schema": data.schema if data else None,
    }
