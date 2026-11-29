"""Tests with Lose It! mocked out."""

from __future__ import annotations

import base64
from datetime import date, datetime, timedelta
import gzip
import json
import sqlite3
import time

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.loseit.api import (
    DATABASE_URL,
    LOGIN_URL,
    LoseItDataError,
    day_number,
    parse_database,
    unwrap_database,
)
from custom_components.loseit.const import DOMAIN


def jwt(exp: float, user_id: int = 4242) -> str:
    def b64(d: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")

    return f"{b64({'alg': 'none'})}.{b64({'exp': int(exp), 'user_id': user_id})}.sig"


def make_db(today: date) -> bytes:
    con = sqlite3.connect(":memory:")
    con.executescript(
        """
        CREATE TABLE ActiveFoods (UniqueId BLOB, Name TEXT, ProductName TEXT);
        CREATE TABLE FoodLogEntries (
            UniqueId BLOB, FoodUniqueId BLOB, MealType INTEGER, Calories REAL, Fat REAL,
            Carbohydrates REAL, Protein REAL, Fiber REAL, MeasureId INTEGER, MeasureName TEXT,
            MeasureNamePlural TEXT, Quantity REAL, Date INTEGER, Deleted INTEGER,
            EntryOrder INTEGER, LastUpdated INTEGER, BaseUnits REAL, Created INTEGER,
            SaturatedFat REAL, Sugars REAL);
        CREATE TABLE DailyLogEntries (Date INTEGER, CurrentWeight REAL, BudgetCalories REAL,
            FoodCalories REAL, ExerciseCalories REAL, CurrentEER REAL, CurrentActivityLevel INTEGER);
        CREATE TABLE EntityValues (EntityId BLOB, EntityType INTEGER, Name TEXT, Value TEXT,
            Deleted INTEGER, LastUpdated INTEGER);
        """
    )
    con.executemany(
        "INSERT INTO ActiveFoods VALUES (?,?,?)",
        [(b"skyr", "Vanilla Skyr", "Arla"), (b"quorn", "Quorn Pieces", "Quorn"), (b"wrap", "Protein Wrap", None)],
    )
    t, y = day_number(today), day_number(today - timedelta(days=1))
    stamp = int(datetime(2026, 11, 29, 12, 30).timestamp() * 1000)
    con.executemany(
        "INSERT INTO FoodLogEntries (UniqueId, FoodUniqueId, MealType, Calories, Fat, Carbohydrates, Protein,"
        " Fiber, MeasureId, MeasureName, MeasureNamePlural, Quantity, Date, Deleted, EntryOrder, LastUpdated)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (b"e1", b"skyr", 0, 94, 0.3, 8, 16, 0, 8, "Gram", "Grams", 150, t, 0, 0, stamp),
            (b"e2", b"quorn", 2, 300, 6, 10, 40, 8, 5, "Each", "Each", 1, t, 0, 1, stamp - 1000),
            (b"e3", b"wrap", 2, 999, 9, 9, 9, 0, 5, "Each", "Each", 1, t, 1, 2, stamp),  # deleted
            (b"e4", b"wrap", 1, 506, 10, 50, 61, 5, 27, "Serving", "Servings", 2, y, 0, 0, stamp),
            (b"e5", b"skyr", 0, 50, 0, 5, 5, 0, 8, "Gram", "Grams", 1, t - 30, 0, 0, stamp),  # old
            (b"e6", b"wrap", 3, 50, -1, -1, -1, -1, 5, "Each", "Each", 1, t, 0, 3, stamp),  # vodka: macros unknown
        ],
    )
    con.executemany(
        "INSERT INTO DailyLogEntries (Date, CurrentWeight, BudgetCalories, FoodCalories, ExerciseCalories)"
        " VALUES (?,?,?,?,?)",
        [(t, 120.2, 1640, 394, 210), (y, 120.4, 1640, 506, 0)],
    )
    con.execute("UPDATE FoodLogEntries SET BaseUnits = Quantity, Created = LastUpdated")
    con.execute("UPDATE DailyLogEntries SET CurrentEER = 2900, CurrentActivityLevel = 2")
    con.execute(
        "INSERT INTO EntityValues VALUES (?,?,?,?,?,?)", (b"e6", 9, "FoodLogOverrideName", "Vodka 25ml", 0, 1)
    )
    con.commit()
    raw = con.serialize()
    con.close()
    return raw


def test_parse_totals():
    today = date(2026, 11, 29)
    data = parse_database(make_db(today), today, 14)
    assert data.today.calories == 444
    assert data.today.nutrients["protein"] == 56  # the -1 "unknown" is ignored
    assert data.today.meals == {"breakfast": 94, "dinner": 300, "snacks": 50}
    assert [f.name for f in data.today.foods] == ["Vanilla Skyr", "Quorn Pieces", "Vodka 25ml"]
    assert "protein" not in data.today.foods[2].as_dict()
    assert data.today.foods[0].unit == "Grams" and data.today.foods[0].brand == "Arla"
    assert data.today.budget == 1640 and data.today.exercise == 210
    assert data.today.remaining == 1640 + 210 - 444
    assert data.yesterday.calories == 506 and data.yesterday.nutrients["protein"] == 61
    assert len(data.history) == 14 and data.history[-1].day == today
    assert "fiber" in data.nutrients_available and "sodium" not in data.nutrients_available
    assert data.today.last_logged is not None


def test_unwrap_and_bad_data():
    raw = make_db(date(2026, 11, 29))
    assert unwrap_database(gzip.compress(raw)) == raw
    with pytest.raises(LoseItDataError):
        unwrap_database(b"<html>nope</html>")


def login_body(exp_in: float = 14 * 86400) -> dict:
    return {
        "access_token": jwt(time.time() + exp_in),
        "refresh_token": "refresh-1",
        "expires_in": 1209600,
        "user_id": 4242,
    }


async def test_config_flow_stores_no_password(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.post(LOGIN_URL, json=login_body())
    aioclient_mock.post(DATABASE_URL, content=make_db(dt_util.now().date()))
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": "me@example.com", "password": "hunter2"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert "password" not in data and "hunter2" not in json.dumps(data)
    assert data["tokens"]["refresh_token"] == "refresh-1"
    assert result["result"].unique_id == "4242"
    login_form = aioclient_mock.mock_calls[0][2]
    assert login_form["grant_type"] == "password"
    await hass.async_block_till_done()
    assert hass.states.get("sensor.lose_it_calories_today") is not None


async def test_bad_password(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.post(LOGIN_URL, status=404, json={"error": "invalid_grant", "error_description": "NOT_FOUND"})
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": "me@example.com", "password": "wrong"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


def entry_with(tokens: dict) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN, unique_id="4242", data={"email": "me@example.com", "tokens": tokens}
    )


async def test_sensors(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.post(DATABASE_URL, content=gzip.compress(make_db(dt_util.now().date())))
    entry = entry_with(
        {"access_token": jwt(time.time() + 10 * 86400), "refresh_token": "r", "device_id": "D", "user_id": "4242",
         "expires_at": time.time() + 10 * 86400}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.lose_it_calories_today").state == "444"
    assert hass.states.get("sensor.lose_it_protein_today").state == "56.0"
    assert hass.states.get("sensor.lose_it_calories_remaining_today").state == str(1640 + 210 - 444)
    assert hass.states.get("sensor.lose_it_calories_yesterday").state == "506"
    assert hass.states.get("sensor.lose_it_protein_yesterday").state == "61.0"
    attrs = hass.states.get("sensor.lose_it_calories_today").attributes
    assert attrs["foods"][0]["name"] == "Vanilla Skyr" and attrs["meals"]["dinner"] == 300
    assert hass.states.get("sensor.lose_it_sodium_today") is None  # column absent
    headers = aioclient_mock.mock_calls[0][3]
    assert headers["Authorization"].startswith("Bearer ")


async def test_expiring_token_is_refreshed(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.post(LOGIN_URL, json={**login_body(), "refresh_token": "refresh-2"})
    aioclient_mock.post(DATABASE_URL, content=make_db(dt_util.now().date()))
    entry = entry_with(
        {"access_token": jwt(time.time() + 3600), "refresh_token": "r", "device_id": "D", "user_id": "4242",
         "expires_at": time.time() + 3600}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert aioclient_mock.mock_calls[0][2]["grant_type"] == "refresh_token"
    assert entry.data["tokens"]["refresh_token"] == "refresh-2"


async def test_rejected_token_starts_reauth(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.post(LOGIN_URL, status=400, json={"error": "invalid_grant"})
    aioclient_mock.post("https://sync.loseit.com/auth/token", status=400, json={"error": "invalid_grant"})
    aioclient_mock.post(DATABASE_URL, status=401)
    entry = entry_with(
        {"access_token": jwt(time.time() + 10 * 86400), "refresh_token": "r", "device_id": "D", "user_id": "4242",
         "expires_at": time.time() + 10 * 86400}
    )
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == "reauth" for f in flows)


def test_food_problems():
    from custom_components.loseit.api import FoodItem, food_problems

    bites = FoodItem("lunch", "Roasted Protein Bites", "Quorn", 1, "Serving",
                     {"calories": 163, "protein": 16, "carbohydrates": 4.9, "fat": 8.2, "fiber": 276})
    assert any("fibre" in p for p in food_problems(bites))
    skyr = FoodItem("breakfast", "Skyr", "Isey", 170, "Grams",
                    {"calories": 93.5, "protein": 16.5, "carbohydrates": 6, "fat": 0.3, "fiber": 0.7, "sodium": 0.2})
    assert food_problems(skyr) == []


async def test_services(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.post(DATABASE_URL, content=make_db(dt_util.now().date()))
    entry = entry_with(
        {"access_token": jwt(time.time() + 10 * 86400), "refresh_token": "r", "device_id": "D", "user_id": "4242",
         "expires_at": time.time() + 10 * 86400}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    today = dt_util.now().date()
    resp = await hass.services.async_call(
        DOMAIN, "get_food_log",
        {"start_date": (today - timedelta(days=1)).isoformat(), "end_date": today.isoformat()},
        blocking=True, return_response=True,
    )
    assert [d["date"] for d in resp["days"]] == [(today - timedelta(days=1)).isoformat(), today.isoformat()]
    assert resp["days"][1]["totals"]["calories"] == 444
    assert resp["days"][0]["foods"][0]["name"] == "Protein Wrap"
    resp = await hass.services.async_call(DOMAIN, "check_foods", {"days": 30}, blocking=True, return_response=True)
    assert "foods" in resp


async def _setup(hass, aioclient_mock):
    aioclient_mock.post(DATABASE_URL, content=make_db(dt_util.now().date()))
    entry = entry_with(
        {"access_token": jwt(time.time() + 10 * 86400), "refresh_token": "r", "device_id": "D", "user_id": "4242",
         "expires_at": time.time() + 10 * 86400}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_fix_preview_sends_nothing(hass: HomeAssistant, aioclient_mock) -> None:
    from custom_components.loseit.api import BUNDLE_URL

    await _setup(hass, aioclient_mock)
    resp = await hass.services.async_call(
        DOMAIN, "fix_entry", {"entry_id": b"e2".hex(), "fiber": 3.5}, blocking=True, return_response=True
    )
    assert resp["sent"] is False
    assert resp["before"]["nutrients"]["fiber"] == 8 and resp["after"]["nutrients"]["fiber"] == 3.5
    assert resp["after"]["nutrients"]["calories"] == 300
    assert not any(c[1].human_repr() == BUNDLE_URL for c in aioclient_mock.mock_calls)


async def test_fix_confirm_posts_bundle(hass: HomeAssistant, aioclient_mock) -> None:
    from custom_components.loseit.api import BUNDLE_URL
    from custom_components.loseit.writer import Msg, read_message

    aioclient_mock.post(BUNDLE_URL, content=Msg().int(4, 1).bytes())
    await _setup(hass, aioclient_mock)
    resp = await hass.services.async_call(
        DOMAIN, "fix_entry", {"entry_id": b"e2".hex(), "fiber": 3.5, "confirm": True},
        blocking=True, return_response=True,
    )
    assert resp["sent"] is True
    posts = [c for c in aioclient_mock.mock_calls if str(c[1]) == BUNDLE_URL]
    assert len(posts) == 1
    top = read_message(posts[0][2])
    assert top[4] == [4242] and len(top[1]) == 1  # one txn, no calorie change -> no banner update
    txn = read_message(top[1][0])
    entry = read_message(txn[7][0])
    context = read_message(entry[2][0])
    assert context[5] == [b"e2"] and context[6] == [0]
    nutrients = read_message(read_message(entry[4][0])[2][0])
    import struct
    fibre = struct.unpack("<d", struct.pack("<Q", nutrients[8][0]))[0]
    assert fibre == 3.5


async def test_log_and_delete_preview(hass: HomeAssistant, aioclient_mock) -> None:
    await _setup(hass, aioclient_mock)
    resp = await hass.services.async_call(
        DOMAIN, "log_food", {"name": "Test snack", "calories": 120, "protein": 10, "meal": "snacks"},
        blocking=True, return_response=True,
    )
    assert resp["sent"] is False and resp["add"]["name"] == "Test snack"
    resp = await hass.services.async_call(
        DOMAIN, "delete_entry", {"entry_id": b"e1".hex()}, blocking=True, return_response=True
    )
    assert resp["delete"]["name"] == "Vanilla Skyr"


async def test_fix_food_bulk(hass: HomeAssistant, aioclient_mock) -> None:
    from custom_components.loseit.api import BUNDLE_URL
    from custom_components.loseit.writer import Msg, read_message

    aioclient_mock.post(BUNDLE_URL, content=Msg().int(4, 1).bytes())
    await _setup(hass, aioclient_mock)
    resp = await hass.services.async_call(
        DOMAIN, "fix_food", {"name": "vanilla skyr", "fiber": 0.5}, blocking=True, return_response=True
    )
    assert resp["sent"] is False and resp["entries"] == 2  # today + 30 days ago
    assert resp["scaled_example"] is not None  # 94 vs 50 kcal portions get scaled
    resp = await hass.services.async_call(
        DOMAIN, "fix_food", {"name": "Vanilla Skyr", "calories": 100, "confirm": True}, blocking=True, return_response=True
    )
    posts = [c for c in aioclient_mock.mock_calls if str(c[1]) == BUNDLE_URL]
    top = read_message(posts[0][2])
    assert len(top[1]) == 4  # 2 entries + 2 day banner updates (calories changed)
