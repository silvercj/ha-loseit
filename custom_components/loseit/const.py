"""Constants for Lose It!."""

from __future__ import annotations

from datetime import date

DOMAIN = "loseit"

CONF_EMAIL = "email"
CONF_PASSWORD = "password"  # only used in the config flow, never stored
CONF_TOKENS = "tokens"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_HISTORY_DAYS = "history_days"

DEFAULT_SCAN_INTERVAL = 15  # minutes
MIN_SCAN_INTERVAL = 5
DEFAULT_HISTORY_DAYS = 14

# Lose It! counts days from this date (day 1 = 2001-01-01).
LOSEIT_EPOCH = date(2000, 12, 31)

MEALS = {0: "breakfast", 1: "lunch", 2: "dinner", 3: "snacks"}

# Our nutrient key -> candidate column names in FoodLogEntries (first match wins).
NUTRIENT_COLUMNS: dict[str, tuple[str, ...]] = {
    "calories": ("Calories",),
    "protein": ("Protein",),
    "carbohydrates": ("Carbohydrates", "Carbohydrate", "Carbs"),
    "fat": ("Fat", "TotalFat"),
    "saturated_fat": ("SaturatedFat",),
    "fiber": ("Fiber", "Fibre", "DietaryFiber"),
    "sugars": ("Sugars", "Sugar"),
    "sodium": ("Sodium",),
    "cholesterol": ("Cholesterol",),
}
