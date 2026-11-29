"""Read-only services: any day's food log, and a check for bad food data."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .api import DayTotals, check_foods, parse_database
from .const import DOMAIN

MAX_DAYS = 400

GET_LOG_SCHEMA = vol.Schema(
    {
        vol.Optional("start_date"): cv.date,
        vol.Optional("end_date"): cv.date,
        vol.Optional("include_foods", default=True): cv.boolean,
        vol.Optional("refresh", default=False): cv.boolean,
    }
)
CHECK_SCHEMA = vol.Schema(
    {
        vol.Optional("days", default=90): vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_DAYS)),
        vol.Optional("refresh", default=False): cv.boolean,
    }
)


def _r(v: float | None) -> float | None:
    return None if v is None else round(v, 1)


def day_dict(t: DayTotals, include_foods: bool) -> dict[str, Any]:
    out: dict[str, Any] = {
        "date": t.day.isoformat(),
        "totals": {k: _r(v) for k, v in t.nutrients.items()},
        "meals": {k: round(v) for k, v in t.meals.items()},
        "entries": len(t.foods),
        "budget": _r(t.budget),
        "exercise_calories": _r(t.exercise),
        "app_banner_calories": _r(t.app_food_calories),
    }
    if t.exercises:
        out["exercises"] = t.exercises
    if include_foods:
        out["foods"] = [f.as_dict() for f in t.foods]
    return out


async def _days(hass: HomeAssistant, start: date, end: date, refresh: bool) -> list[DayTotals]:
    entries = [e for e in hass.config_entries.async_entries(DOMAIN) if getattr(e, "runtime_data", None)]
    if not entries:
        raise ServiceValidationError("Lose It! is not set up")
    coordinator = entries[0].runtime_data
    if refresh or coordinator.raw is None:
        await coordinator.async_refresh()
    if coordinator.raw is None:
        raise ServiceValidationError("No Lose It! data downloaded yet")
    span = (end - start).days + 1
    if span < 1 or span > MAX_DAYS:
        raise ServiceValidationError(f"Pick between 1 and {MAX_DAYS} days")
    data = await hass.async_add_executor_job(parse_database, coordinator.raw, end, max(span, 2))
    return [d for d in data.history if d.day >= start]


async def _get_food_log(call: ServiceCall) -> ServiceResponse:
    today = dt_util.now().date()
    end = call.data.get("end_date") or today
    start = call.data.get("start_date") or end
    days = await _days(call.hass, start, end, call.data["refresh"])
    return {"days": [day_dict(d, call.data["include_foods"]) for d in days]}


async def _check_foods(call: ServiceCall) -> ServiceResponse:
    end = dt_util.now().date()
    start = end - timedelta(days=call.data["days"] - 1)
    days = await _days(call.hass, start, end, call.data["refresh"])
    return {"from": start.isoformat(), "to": end.isoformat(), "foods": check_foods(days)}


def async_setup_services(hass: HomeAssistant) -> None:
    """Register the services once."""
    if hass.services.has_service(DOMAIN, "get_food_log"):
        return
    hass.services.async_register(
        DOMAIN, "get_food_log", _get_food_log, schema=GET_LOG_SCHEMA, supports_response=SupportsResponse.ONLY
    )
    hass.services.async_register(
        DOMAIN, "check_foods", _check_foods, schema=CHECK_SCHEMA, supports_response=SupportsResponse.ONLY
    )
