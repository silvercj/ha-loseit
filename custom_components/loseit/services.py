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
    async_setup_write_services(hass)


# ------------------------------------------------------------ writes
# Every write returns a preview unless confirm is true. Nothing is sent
# to Lose It! without confirm.

NUTRIENT_KEYS = ("calories", "protein", "carbohydrates", "fat", "fiber", "sugars", "saturated_fat", "sodium", "cholesterol")
_NUM = vol.All(vol.Coerce(float), vol.Range(min=-1, max=20000))  # -1 = unknown (Lose It!'s blank)
MEAL_IDS = {"breakfast": 0, "lunch": 1, "dinner": 2, "snacks": 3, "snack": 3}

FIX_SCHEMA = vol.Schema(
    {vol.Required("entry_id"): cv.string, vol.Optional("confirm", default=False): cv.boolean,
     **{vol.Optional(k): _NUM for k in NUTRIENT_KEYS}}
)
FIX_FOOD_SCHEMA = vol.Schema(
    {
        vol.Required("name"): cv.string,
        vol.Optional("brand"): cv.string,
        vol.Optional("days", default=MAX_DAYS): vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_DAYS)),
        vol.Optional("confirm", default=False): cv.boolean,
        **{vol.Optional(k): _NUM for k in NUTRIENT_KEYS},
    }
)
DELETE_SCHEMA = vol.Schema({vol.Required("entry_id"): cv.string, vol.Optional("confirm", default=False): cv.boolean})
LOG_SCHEMA = vol.Schema(
    {
        vol.Required("name"): vol.All(cv.string, vol.Length(min=1, max=120)),
        vol.Required("calories"): _NUM,
        vol.Optional("meal", default="snacks"): vol.In(list(MEAL_IDS)),
        vol.Optional("date"): cv.date,
        vol.Optional("confirm", default=False): cv.boolean,
        **{vol.Optional(k): _NUM for k in NUTRIENT_KEYS if k != "calories"},
    }
)


def _coordinator(hass: HomeAssistant):
    entries = [e for e in hass.config_entries.async_entries(DOMAIN) if getattr(e, "runtime_data", None)]
    if not entries:
        raise ServiceValidationError("Lose It! is not set up")
    return entries[0].runtime_data


async def _run(call: ServiceCall, make_plan) -> ServiceResponse:
    from .api import LoseItDataError, LoseItError
    from .writer import bundle, find_entry, read_message

    coordinator = _coordinator(call.hass)
    await coordinator.async_refresh()  # always plan from a fresh copy
    if coordinator.raw is None:
        raise ServiceValidationError("No Lose It! data downloaded yet")
    try:
        plan = await call.hass.async_add_executor_job(make_plan, coordinator.raw)
    except LoseItDataError as err:
        raise ServiceValidationError(str(err)) from err
    out: dict[str, Any] = {"action": plan.action, **plan.preview}
    if not call.data.get("confirm"):
        out["sent"] = False
        out["note"] = "Preview only. Call again with confirm: true to write this to Lose It!."
        return out
    from . import writer

    user_id = coordinator.client.user_id()
    styles = [writer.BLANK_STYLE] + [s for s in (1, 2) if s != writer.BLANK_STYLE]
    for n, style in enumerate(styles):
        writer.BLANK_STYLE = style
        if n:  # rebuild with the other way of sending blanks
            plan = await call.hass.async_add_executor_job(make_plan, coordinator.raw)
        try:
            body = await coordinator.client.async_post_bundle(bundle(plan.transactions, user_id))
            break
        except LoseItError as err:
            if n == len(styles) - 1 or "HTTP 500" not in str(err):
                raise ServiceValidationError(f"Lose It! did not accept the change: {err}") from err
    try:
        acked = set(read_message(body).get(1, []))
    except (ValueError, IndexError):
        acked = set()
    out["sent"] = True
    out["blank_style"] = writer.BLANK_STYLE
    out["acknowledged"] = all(t in acked for t in plan.txn_ids)
    await coordinator.async_refresh()
    raw = coordinator.raw
    try:
        now = await call.hass.async_add_executor_job(find_entry, raw, plan.entry_id)
        out["now_in_lose_it"] = now.summary()
    except LoseItDataError as err:
        out["now_in_lose_it"] = str(err)
    return out


async def _fix_entry(call: ServiceCall) -> ServiceResponse:
    from .writer import plan_fix

    changes = {k: call.data[k] for k in NUTRIENT_KEYS if k in call.data}
    if not changes:
        raise ServiceValidationError("Give at least one nutrient to change")
    return await _run(call, lambda raw: plan_fix(raw, call.data["entry_id"], changes))


async def _fix_food(call: ServiceCall) -> ServiceResponse:
    from .writer import plan_fix_many

    changes = {k: call.data[k] for k in NUTRIENT_KEYS if k in call.data}
    if not changes:
        raise ServiceValidationError("Give at least one nutrient to change")
    name = call.data["name"].strip().lower()
    brand = (call.data.get("brand") or "").strip().lower()
    end = dt_util.now().date()
    start = end - timedelta(days=call.data["days"] - 1)

    def make(raw: bytes):
        data = parse_database(raw, end, call.data["days"])
        ids = [
            f.entry_id
            for d in data.history
            if d.day >= start
            for f in d.foods
            if f.entry_id and f.name.strip().lower() == name and (not brand or (f.brand or "").strip().lower() == brand)
        ]
        if len(ids) > 200:
            raise ServiceValidationError(f"{len(ids)} entries match; narrow it with days or brand (max 200)")
        return plan_fix_many(raw, ids, changes)

    return await _run(call, make)


async def _delete_entry(call: ServiceCall) -> ServiceResponse:
    from .writer import plan_delete

    return await _run(call, lambda raw: plan_delete(raw, call.data["entry_id"]))


async def _log_food(call: ServiceCall) -> ServiceResponse:
    from .writer import plan_add

    day = call.data.get("date") or dt_util.now().date()
    nutrients = {k: call.data[k] for k in NUTRIENT_KEYS if k in call.data}
    return await _run(
        call, lambda raw: plan_add(raw, day, MEAL_IDS[call.data["meal"]], call.data["name"], nutrients)
    )


def async_setup_write_services(hass: HomeAssistant) -> None:
    """Register the write services (preview unless confirm: true)."""
    if hass.services.has_service(DOMAIN, "fix_entry"):
        return
    for name, handler, schema in (
        ("fix_entry", _fix_entry, FIX_SCHEMA),
        ("delete_entry", _delete_entry, DELETE_SCHEMA),
        ("fix_food", _fix_food, FIX_FOOD_SCHEMA),
        ("log_food", _log_food, LOG_SCHEMA),
    ):
        hass.services.async_register(DOMAIN, name, handler, schema=schema, supports_response=SupportsResponse.ONLY)
