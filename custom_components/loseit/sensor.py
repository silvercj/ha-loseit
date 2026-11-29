"""Lose It! sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfMass
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import LoseItConfigEntry
from .api import DayTotals, LoseItData
from .const import DOMAIN

KCAL = "kcal"
MILLIGRAMS = "mg"


@dataclass(frozen=True, kw_only=True)
class LoseItSensorDescription(SensorEntityDescription):
    """Sensor description with value and attribute getters."""

    value_fn: Callable[[LoseItData], Any]
    attrs_fn: Callable[[LoseItData], dict[str, Any] | None] = lambda _: None
    nutrient: str | None = None  # hide if the database has no such column


def _r(value: float | None, digits: int = 0) -> float | int | None:
    if value is None:
        return None
    return round(value) if digits == 0 else round(value, digits)


def _day_summary(t: DayTotals) -> dict[str, Any]:
    out: dict[str, Any] = {"date": t.day.isoformat()}
    out.update({k: _r(v, 1) for k, v in t.nutrients.items()})
    out["entries"] = len(t.foods)
    if t.budget is not None:
        out["budget"] = _r(t.budget)
    if t.exercise:
        out["exercise_calories"] = _r(t.exercise)
    return out


def _today_attrs(d: LoseItData) -> dict[str, Any]:
    t = d.today
    return {
        "date": t.day.isoformat(),
        "entries": len(t.foods),
        "meals": {k: _r(v) for k, v in t.meals.items()},
        "foods": [f.as_dict() for f in t.foods],
        "app_banner_calories": _r(t.app_food_calories),
        "last_logged": t.last_logged.isoformat() if t.last_logged else None,
        "history": [_day_summary(h) for h in d.history[:-1]],
    }


def _nutrient(key: str, unit: str, *, enabled: bool = True, icon: str, digits: int = 0) -> list[LoseItSensorDescription]:
    return [
        LoseItSensorDescription(
            key=f"{key}_today",
            translation_key=f"{key}_today",
            icon=icon,
            native_unit_of_measurement=unit,
            state_class=SensorStateClass.MEASUREMENT,
            suggested_display_precision=digits,
            entity_registry_enabled_default=enabled,
            nutrient=key,
            value_fn=lambda d, k=key: _r(d.today.nutrients.get(k), 1),
            attrs_fn=lambda d: {"date": d.today.day.isoformat()},
        ),
    ]


SENSORS: tuple[LoseItSensorDescription, ...] = (
    LoseItSensorDescription(
        key="calories_today",
        translation_key="calories_today",
        icon="mdi:food-apple",
        native_unit_of_measurement=KCAL,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        nutrient="calories",
        value_fn=lambda d: _r(d.today.calories),
        attrs_fn=_today_attrs,
    ),
    *_nutrient("protein", UnitOfMass.GRAMS, icon="mdi:food-drumstick"),
    *_nutrient("carbohydrates", UnitOfMass.GRAMS, icon="mdi:bread-slice"),
    *_nutrient("fat", UnitOfMass.GRAMS, icon="mdi:water"),
    *_nutrient("fiber", UnitOfMass.GRAMS, icon="mdi:leaf"),
    *_nutrient("sugars", UnitOfMass.GRAMS, icon="mdi:candy", enabled=False),
    *_nutrient("saturated_fat", UnitOfMass.GRAMS, icon="mdi:water-alert", enabled=False),
    *_nutrient("sodium", MILLIGRAMS, icon="mdi:shaker", enabled=False),
    *_nutrient("cholesterol", MILLIGRAMS, icon="mdi:heart-pulse", enabled=False),
    LoseItSensorDescription(
        key="calorie_budget_today",
        translation_key="calorie_budget_today",
        icon="mdi:target",
        native_unit_of_measurement=KCAL,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda d: _r(d.today.budget),
    ),
    LoseItSensorDescription(
        key="calories_remaining_today",
        translation_key="calories_remaining_today",
        icon="mdi:scale-balance",
        native_unit_of_measurement=KCAL,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda d: _r(d.today.remaining),
        attrs_fn=lambda d: {"includes_exercise": True},
    ),
    LoseItSensorDescription(
        key="exercise_calories_today",
        translation_key="exercise_calories_today",
        icon="mdi:run",
        native_unit_of_measurement=KCAL,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda d: _r(d.today.exercise or 0.0),
    ),
    LoseItSensorDescription(
        key="calories_yesterday",
        translation_key="calories_yesterday",
        icon="mdi:food-apple-outline",
        native_unit_of_measurement=KCAL,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda d: _r(d.yesterday.calories),
        attrs_fn=lambda d: {
            **_day_summary(d.yesterday),
            "meals": {k: _r(v) for k, v in d.yesterday.meals.items()},
            "foods": [f.as_dict() for f in d.yesterday.foods],
        },
    ),
    LoseItSensorDescription(
        key="protein_yesterday",
        translation_key="protein_yesterday",
        icon="mdi:food-drumstick-outline",
        native_unit_of_measurement=UnitOfMass.GRAMS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        nutrient="protein",
        value_fn=lambda d: _r(d.yesterday.nutrients.get("protein"), 1),
        attrs_fn=lambda d: {"date": d.yesterday.day.isoformat()},
    ),
    LoseItSensorDescription(
        key="last_food_logged",
        translation_key="last_food_logged",
        icon="mdi:clock-check-outline",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda d: d.today.last_logged,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LoseItConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add sensors for the nutrients this account's database has."""
    coordinator = entry.runtime_data
    available = set(coordinator.data.nutrients_available)
    async_add_entities(
        LoseItSensor(coordinator, entry, desc)
        for desc in SENSORS
        if desc.nutrient is None or desc.nutrient in available
    )


class LoseItSensor(CoordinatorEntity, SensorEntity):
    """One Lose It! sensor."""

    _attr_has_entity_name = True
    # Keep the recorder small: the per-day history list changes every poll.
    _unrecorded_attributes = frozenset({"history"})
    entity_description: LoseItSensorDescription

    def __init__(self, coordinator, entry: LoseItConfigEntry, description: LoseItSensorDescription) -> None:
        """Set up the sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry.unique_id or entry.entry_id}_{description.key}"
        if description.key == "last_food_logged":
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Lose It",
            manufacturer="FitNow",
            model="Lose It! account (read-only)",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def native_value(self) -> Any:
        """State."""
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Attributes."""
        return self.entity_description.attrs_fn(self.coordinator.data)
