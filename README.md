# Lose It! for Home Assistant

Unofficial custom integration that brings your [Lose It!](https://www.loseit.com/) food log into Home Assistant: calories, protein, carbs, fat and fibre for today and yesterday, your calorie budget, what's left, and the foods you logged by meal.

> Lose It! has no public API. This uses the same private endpoints as the Lose It! phone app, so a Lose It! update can break it until it's fixed here. Use at your own risk.

## What it does

- Signs in once with your Lose It! email and password **in Home Assistant's setup dialog**. They are swapped for a sign-in token straight away; **the password is never stored**. The token renews itself (about every 12 days).
- Every 15 minutes (configurable) it downloads your account's data snapshot from Lose It! (the SQLite copy the app keeps on your phone) and reads the totals from it. Reading never changes anything. Writing only happens through the write services below, and only when you pass `confirm: true`.
- Data only goes between Home Assistant and Lose It!'s own servers (`sync.loseit.com`, `gateway.loseit.com`).

## Sensors

| Sensor | Notes |
| --- | --- |
| `sensor.lose_it_calories_today` | Attributes: `meals` (kcal per meal), `foods` (name, brand, amount, kcal and macros per entry), `history` (daily totals for the last 14 days), `last_logged` |
| `sensor.lose_it_protein_today`, `_carbs_today`, `_fat_today`, `_fibre_today` | grams |
| `sensor.lose_it_calorie_budget_today` | your Lose It! daily budget |
| `sensor.lose_it_calories_remaining_today` | budget + exercise − eaten |
| `sensor.lose_it_exercise_calories_today` | exercise calories Lose It! added |
| `sensor.lose_it_calories_yesterday`, `_protein_yesterday` | final totals for yesterday (foods in attributes) |
| `sensor.lose_it_last_food_logged` | when the last food was logged today (diagnostic) |
| sugars, saturated fat, sodium, cholesterol | created but disabled by default |

The day rolls over just after midnight in Home Assistant's time zone.

## Services (read-only)

- `loseit.get_food_log` (`start_date`, `end_date`, `include_foods`, `refresh`): returns every food logged on those days (up to 400), with day totals, meals, budget and exercise entries.
- `loseit.check_foods` (`days`, `refresh`): lists logged foods whose nutrition numbers look wrong, such as fibre over 40 g, sugars above carbs, sodium over 5 g in one entry, or macros that don't add up to the calories.

Both return data only (call them with *response* enabled, e.g. from Developer tools → Actions).

## Services (write, preview first)

Each one returns a **preview** of exactly what would change. Nothing is sent to Lose It! unless you call it again with `confirm: true`. Writes use the same sync format as the phone app, so the change shows up in the app after it syncs.

- `loseit.fix_entry` (`entry_id`, any of (−1 = blank/unknown) `calories`, `protein`, `carbohydrates`, `fat`, `fiber`, `sugars`, `saturated_fat`, `sodium`, `cholesterol`): corrects one logged food. `entry_id` comes from `get_food_log`.
- `loseit.fix_food` (`name`, optional `brand` and `days`, then the same nutrient fields): corrects every logged entry of one food in one go (up to 200). Values are for the most common portion; entries logged at other portions are scaled by their calories. `check_foods` lists the foods and their `entry_ids`.
- `loseit.delete_entry` (`entry_id`): removes one logged food.
- `loseit.log_food` (`name`, `calories`, optional macros, `meal`, `date`): adds a named quick-calories entry.

Writing is reverse-engineered and unofficial: check the result in the app.

## Install (HACS / Marketplace)

1. HACS → ⋮ → Custom repositories → add `https://github.com/silvercj/ha-loseit` as an *Integration*.
2. Download **Lose It!**, then restart Home Assistant.
3. Settings → Devices & services → Add integration → **Lose It!** → enter your Lose It! email and password.

If Lose It! ever signs the connection out, Home Assistant shows a *Reconnect* card asking for the password again.

## Credits

Endpoint details were worked out by [the-mace/loseit-mcp-local](https://github.com/the-mace/loseit-mcp-local) (iOS token sign-in and refresh) and [fxrouleau/loseit-mcp](https://github.com/fxrouleau/loseit-mcp) (account database snapshot). This is an independent implementation. Not affiliated with FitNow or Lose It!.
