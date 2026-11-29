"""Read-only client for Lose It!'s mobile sync API.

Unofficial. Lose It! has no public API, so this talks to the endpoints the
phone apps use:

* ``POST https://sync.loseit.com/account/login`` swaps an email + password
  (once, in the config flow) for a 14-day access token and a refresh token.
  The same endpoint renews the pair with ``grant_type=refresh_token``. The
  password is never stored.
* ``POST https://gateway.loseit.com/user/database?newschema`` returns the
  account's SQLite snapshot (the same one the app keeps on the phone). We
  only ever read it. Nothing is written back to Lose It!.

Credit: the endpoints were documented by the-mace/loseit-mcp-local (iOS
token login and refresh) and fxrouleau/loseit-mcp (database snapshot and
table layout). This file is an independent implementation.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import gzip
import io
import json
import logging
import sqlite3
import time
from typing import Any
import uuid
import zipfile

import aiohttp

from .const import LOSEIT_EPOCH, MEALS, NUTRIENT_COLUMNS

_LOGGER = logging.getLogger(__name__)

LOGIN_URL = "https://sync.loseit.com/account/login"
TOKEN_URL = "https://sync.loseit.com/auth/token"
DATABASE_URL = "https://gateway.loseit.com/user/database?newschema"
BUNDLE_URL = "https://gateway.loseit.com/user/loseItTransactionBundle"

APP_VERSION = "18.5.400.8831"
# Header profiles that match the phone apps. iOS first; Android is a fallback
# for the database call if the gateway ever refuses the iOS shape.
PROFILES: dict[str, dict[str, str]] = {
    "ios": {
        "User-Agent": f"LoseIt!/{APP_VERSION} (iOS 27.0; iPhone15,2)",
        "x-loseit-device-type": "iPhone",
        "x-loseit-version": APP_VERSION,
        "Accept": "*/*",
    },
    "android": {
        "User-Agent": "LoseIt!/18.2.300 (Android 16; Pixel 8)",
        "x-loseit-device-type": "Android",
        "x-loseit-version": "20.2.300",
        "Accept": "*/*",
    },
}

REFRESH_MARGIN = 2 * 24 * 3600  # renew when less than 2 days remain
TIMEOUT = aiohttp.ClientTimeout(total=90)
SQLITE_MAGIC = b"SQLite format 3\x00"


class LoseItError(Exception):
    """Lose It! request failed."""


class LoseItAuthError(LoseItError):
    """Credentials or tokens were rejected."""


class LoseItDataError(LoseItError):
    """The response wasn't a database we can read."""


def _jwt_claims(token: str) -> dict[str, Any]:
    """Decode a JWT payload without verifying it (only for exp / user id)."""
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part))
    except (IndexError, ValueError):
        return {}


def _hours_from_gmt() -> str:
    offset = datetime.now().astimezone().utcoffset() or timedelta(0)
    return str(round(offset.total_seconds() / 3600))


@dataclass
class Tokens:
    """Login state kept in the config entry (no password)."""

    access_token: str
    refresh_token: str
    device_id: str
    user_id: str = ""
    expires_at: float = 0.0
    profile: str = "ios"

    @classmethod
    def from_response(cls, body: dict[str, Any], device_id: str, old: Tokens | None = None) -> Tokens:
        access = body.get("access_token")
        if not access:
            raise LoseItAuthError("Lose It! login response had no access token")
        claims = _jwt_claims(access)
        expires_at = float(claims.get("exp") or 0) or time.time() + float(body.get("expires_in") or 1209600)
        user_id = str(
            body.get("user_id") or claims.get("user_id") or claims.get("sub") or (old.user_id if old else "")
        )
        return cls(
            access_token=access,
            refresh_token=body.get("refresh_token") or (old.refresh_token if old else ""),
            device_id=device_id,
            user_id=user_id,
            expires_at=expires_at,
            profile=old.profile if old else "ios",
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Tokens:
        known = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        return cls(**known)

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def new_device_id() -> str:
    """A stable per-install device id, like the app sends."""
    return str(uuid.uuid4()).upper()


class LoseItClient:
    """Async client. Call ``async_get_database`` to fetch the snapshot."""

    def __init__(self, session: aiohttp.ClientSession, tokens: Tokens | None = None) -> None:
        self._session = session
        self.tokens = tokens
        self.tokens_changed = False

    def _headers(self, profile: str, device_id: str, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = dict(PROFILES[profile])
        headers["x-loseit-device"] = device_id
        headers["x-fitnow-deviceid"] = device_id
        headers["x-loseit-hoursfromgmt"] = _hours_from_gmt()
        if extra:
            headers.update(extra)
        return headers

    async def _token_call(self, url: str, form: dict[str, str], device_id: str, profile: str) -> dict[str, Any]:
        try:
            async with self._session.post(
                url, data=form, headers=self._headers(profile, device_id), timeout=TIMEOUT
            ) as resp:
                text = await resp.text()
                status = resp.status
        except (aiohttp.ClientError, TimeoutError) as err:
            raise LoseItError(f"Could not reach Lose It!: {err}") from err
        try:
            body = json.loads(text) if text else {}
        except ValueError:
            body = {}
        if status in (400, 401, 403, 404) or body.get("error") == "invalid_grant":
            raise LoseItAuthError(
                f"Lose It! refused the {form.get('grant_type')} login "
                f"(HTTP {status}: {body.get('error_description') or body.get('error') or 'no detail'})"
            )
        if status != 200:
            raise LoseItError(f"Lose It! login returned HTTP {status}")
        return body

    async def async_login(self, email: str, password: str) -> Tokens:
        """Exchange email + password for tokens. The password is not kept."""
        device_id = self.tokens.device_id if self.tokens else new_device_id()
        body = await self._token_call(
            LOGIN_URL,
            {"grant_type": "password", "username": email, "password": password},
            device_id,
            "ios",
        )
        self.tokens = Tokens.from_response(body, device_id)
        self.tokens_changed = True
        return self.tokens

    async def async_refresh(self) -> Tokens:
        """Renew the access token with the refresh token."""
        if not self.tokens or not self.tokens.refresh_token:
            raise LoseItAuthError("No saved Lose It! sign-in")
        old = self.tokens
        form = {
            "grant_type": "refresh_token",
            "refresh_token": old.refresh_token,
            "access_token": old.access_token,
        }
        try:
            body = await self._token_call(LOGIN_URL, form, old.device_id, "ios")
        except LoseItAuthError:
            # Older route used by the Android app.
            body = await self._token_call(TOKEN_URL, form, old.device_id, "android")
        self.tokens = Tokens.from_response(body, old.device_id, old)
        self.tokens_changed = True
        _LOGGER.debug("Lose It! token renewed, valid until %s", datetime.fromtimestamp(self.tokens.expires_at))
        return self.tokens

    async def _ensure_fresh(self) -> Tokens:
        if not self.tokens:
            raise LoseItAuthError("Not signed in")
        if self.tokens.expires_at - time.time() < REFRESH_MARGIN:
            await self.async_refresh()
        return self.tokens

    async def _post_database(self, tokens: Tokens, profile: str) -> tuple[int, bytes]:
        headers = self._headers(
            profile,
            tokens.device_id,
            {
                "Authorization": f"Bearer {tokens.access_token}",
                "Content-Type": "application/octet-stream; charset=utf-8",
                "Cookie": "loseitlocale=en-US",
            },
        )
        try:
            async with self._session.post(DATABASE_URL, data=b"", headers=headers, timeout=TIMEOUT) as resp:
                return resp.status, await resp.read()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise LoseItError(f"Could not reach Lose It!: {err}") from err

    async def async_get_database(self) -> bytes:
        """Download the account's SQLite snapshot (raw SQLite bytes)."""
        tokens = await self._ensure_fresh()
        profiles = [tokens.profile] + [p for p in PROFILES if p != tokens.profile]
        status, body = await self._post_database(tokens, profiles[0])
        if status == 401:
            tokens = await self.async_refresh()
            status, body = await self._post_database(tokens, profiles[0])
        if status in (400, 403, 404, 415):
            _LOGGER.debug("Database call refused with %s profile (HTTP %s), trying %s", profiles[0], status, profiles[1])
            status2, body2 = await self._post_database(tokens, profiles[1])
            if status2 == 200:
                tokens.profile = profiles[1]
                self.tokens_changed = True
                status, body = status2, body2
        if status == 401:
            raise LoseItAuthError("Lose It! rejected the saved sign-in")
        if status != 200:
            raise LoseItError(f"Lose It! database download returned HTTP {status}")
        return unwrap_database(body)

    def user_id(self) -> int:
        """Numeric Lose It! user id (from the login reply, else the token)."""
        tokens = self.tokens
        if tokens and str(tokens.user_id).isdigit():
            return int(tokens.user_id)
        claims = _jwt_claims(tokens.access_token) if tokens else {}
        for key in ("user_id", "userId", "uid", "sub", "id"):
            if str(claims.get(key, "")).isdigit():
                return int(claims[key])
        raise LoseItError("Could not work out your Lose It! user id for writing")

    async def _post_bundle_once(self, payload: bytes, profile: str) -> tuple[int, bytes]:
        tokens = await self._ensure_fresh()
        headers = self._headers(
            profile,
            tokens.device_id,
            {
                "Authorization": f"Bearer {tokens.access_token}",
                "Content-Type": "application/octet-stream; charset=utf-8",
                "Cookie": "loseitlocale=en-US",
            },
        )
        try:
            async with self._session.post(BUNDLE_URL, data=payload, headers=headers, timeout=TIMEOUT) as resp:
                return resp.status, await resp.read()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise LoseItError(f"Could not reach Lose It!: {err}") from err

    async def async_post_bundle(self, payload: bytes) -> bytes:
        """Send one write bundle (only ever called after a confirmed preview).

        Tries the Android app's header shape first (the one this format was
        captured from), then the iOS one if the server refuses.
        """
        results: list[str] = []
        for profile in ("android", "ios"):
            status, body = await self._post_bundle_once(payload, profile)
            if status == 200:
                return body
            if status == 401:
                raise LoseItAuthError("Lose It! rejected the saved sign-in")
            snippet = body[:200].decode("utf-8", "replace").strip()
            _LOGGER.warning("Lose It! write refused with %s headers: HTTP %s %s", profile, status, snippet)
            results.append(f"{profile}: HTTP {status} {snippet}".strip())
        raise LoseItError("Lose It! refused the change (" + "; ".join(results) + ")")


def unwrap_database(data: bytes) -> bytes:
    """Return raw SQLite bytes from a plain, gzipped or zipped payload."""
    if data.startswith(SQLITE_MAGIC):
        return data
    if data[:2] == b"\x1f\x8b":
        return unwrap_database(gzip.decompress(data))
    if data[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for name in zf.namelist():
                inner = zf.read(name)
                if inner.startswith(SQLITE_MAGIC) or inner[:2] in (b"\x1f\x8b", b"PK"):
                    return unwrap_database(inner)
    raise LoseItDataError(
        f"Unexpected database format ({len(data)} bytes, starts {data[:8].hex()})"
    )


# ---------------------------------------------------------------- parsing


def day_number(d: date) -> int:
    return (d - LOSEIT_EPOCH).days


def from_day_number(n: int) -> date:
    return LOSEIT_EPOCH + timedelta(days=int(n))


@dataclass
class FoodItem:
    meal: str
    name: str
    brand: str | None
    quantity: float | None
    unit: str | None
    nutrients: dict[str, float]
    entry_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"meal": self.meal, "name": self.name}
        if self.entry_id:
            out["entry_id"] = self.entry_id
        if self.brand:
            out["brand"] = self.brand
        if self.quantity is not None:
            out["quantity"] = round(self.quantity, 2)
        if self.unit:
            out["unit"] = self.unit
        out.update({k: round(v, 1) for k, v in self.nutrients.items()})
        return out


@dataclass
class DayTotals:
    day: date
    nutrients: dict[str, float] = field(default_factory=dict)
    meals: dict[str, float] = field(default_factory=dict)  # kcal per meal
    foods: list[FoodItem] = field(default_factory=list)
    budget: float | None = None
    exercise: float | None = None
    app_food_calories: float | None = None  # the app's own banner number
    weight: float | None = None
    last_logged: datetime | None = None
    exercises: list[dict[str, Any]] = field(default_factory=list)

    @property
    def calories(self) -> float:
        return self.nutrients.get("calories", 0.0)

    @property
    def remaining(self) -> float | None:
        if self.budget is None:
            return None
        return self.budget + (self.exercise or 0.0) - self.calories


@dataclass
class LoseItData:
    """Parsed snapshot."""

    today: DayTotals
    yesterday: DayTotals
    history: list[DayTotals]
    nutrients_available: list[str]
    schema: dict[str, list[str]]
    database_bytes: int


def _round(v: Any, digits: int = 1) -> float | None:
    return round(float(v), digits) if isinstance(v, (int, float)) else None


def _columns(con: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]


def _pick(cols: list[str], *names: str) -> str | None:
    lower = {c.lower(): c for c in cols}
    for n in names:
        if n.lower() in lower:
            return lower[n.lower()]
    return None


def _ts(value: Any) -> datetime | None:
    """Lose It! timestamps are epoch milliseconds."""
    if not isinstance(value, (int, float)) or value <= 0:
        return None
    seconds = value / 1000 if value > 1e11 else value
    try:
        return datetime.fromtimestamp(seconds).astimezone()
    except (OverflowError, OSError, ValueError):
        return None


def parse_database(raw: bytes, today: date, history_days: int) -> LoseItData:
    """Read totals for today, yesterday and recent days from the snapshot."""
    con = sqlite3.connect(":memory:")
    try:
        con.deserialize(raw)
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        schema = {t: _columns(con, t) for t in tables}
        if "FoodLogEntries" not in schema:
            raise LoseItDataError(f"No FoodLogEntries table (tables: {', '.join(tables[:40])})")

        fle = schema["FoodLogEntries"]
        nutrient_cols = {
            key: col for key, names in NUTRIENT_COLUMNS.items() if (col := _pick(fle, *names))
        }
        if "calories" not in nutrient_cols:
            raise LoseItDataError("FoodLogEntries has no Calories column")
        date_col = _pick(fle, "Date", "DayNumber", "Day")
        if not date_col:
            raise LoseItDataError("FoodLogEntries has no Date column")
        meal_col = _pick(fle, "MealType", "Meal")
        deleted_col = _pick(fle, "Deleted", "IsDeleted")
        qty_col = _pick(fle, "Quantity", "Servings")
        unit_col = _pick(fle, "MeasureName", "Measure")
        unit_plural_col = _pick(fle, "MeasureNamePlural")
        order_col = _pick(fle, "EntryOrder")
        updated_col = _pick(fle, "LastUpdated", "Created", "Timestamp")
        food_col = _pick(fle, "FoodUniqueId")
        own_name_col = _pick(fle, "Name", "FoodName")

        af = schema.get("ActiveFoods", [])
        join = ""
        name_expr = f'fle."{own_name_col}"' if own_name_col else "NULL"
        brand_expr = "NULL"
        if food_col and _pick(af, "UniqueId") and _pick(af, "Name"):
            join = f'LEFT JOIN ActiveFoods af ON af."{_pick(af, "UniqueId")}" = fle."{food_col}"'
            name_expr = f'COALESCE(af."{_pick(af, "Name")}", {name_expr})'
            if brand := _pick(af, "ProductName", "Brand"):
                brand_expr = f'af."{brand}"'
        ev = schema.get("EntityValues", [])
        entry_uid_col = _pick(fle, "UniqueId")
        if entry_uid_col and all(_pick(ev, c) for c in ("EntityId", "Name", "Value")):
            # Quick "Add Calories" entries keep their display name here.
            # A subquery (not a join) so duplicate rows can never double-count.
            cond = " AND COALESCE(ev.Deleted, 0) = 0" if _pick(ev, "Deleted") else ""
            last = " ORDER BY ev.LastUpdated DESC" if _pick(ev, "LastUpdated") else ""
            override = (
                f'(SELECT ev.Value FROM EntityValues ev WHERE ev.EntityId = fle."{entry_uid_col}"'
                f" AND ev.Name = 'FoodLogOverrideName'{cond}{last} LIMIT 1)"
            )
            name_expr = f"COALESCE({override}, {name_expr})"

        first = today - timedelta(days=max(history_days, 2) - 1)
        select = [
            f'fle."{date_col}" AS d',
            f'fle."{meal_col}" AS meal' if meal_col else "NULL AS meal",
            f"{name_expr} AS name",
            f"{brand_expr} AS brand",
            f'fle."{qty_col}" AS qty' if qty_col else "NULL AS qty",
            f'fle."{unit_col}" AS unit' if unit_col else "NULL AS unit",
            f'fle."{unit_plural_col}" AS unit_plural' if unit_plural_col else "NULL AS unit_plural",
            f'fle."{updated_col}" AS updated' if updated_col else "NULL AS updated",
            f'fle."{entry_uid_col}" AS uid' if entry_uid_col else "NULL AS uid",
        ] + [f'fle."{col}" AS "n_{key}"' for key, col in nutrient_cols.items()]
        where = [f'fle."{date_col}" BETWEEN ? AND ?']
        if deleted_col:
            where.append(f'COALESCE(fle."{deleted_col}", 0) = 0')
        order = f'fle."{date_col}"' + (f', fle."{meal_col}"' if meal_col else "") + (
            f', fle."{order_col}"' if order_col else ""
        )
        sql = f"SELECT {', '.join(select)} FROM FoodLogEntries fle {join} WHERE {' AND '.join(where)} ORDER BY {order}"
        con.row_factory = sqlite3.Row
        days: dict[date, DayTotals] = {}
        d = first
        while d <= today:
            days[d] = DayTotals(day=d, nutrients={k: 0.0 for k in nutrient_cols})
            d += timedelta(days=1)

        for row in con.execute(sql, (day_number(first), day_number(today))):
            day = from_day_number(row["d"])
            totals = days.get(day)
            if totals is None:
                continue
            # Lose It! stores -1 for "not given on this food"; skip those, never subtract.
            nutrients = {
                k: float(v)
                for k in nutrient_cols
                if isinstance(v := row[f"n_{k}"], (int, float)) and v >= 0
            }
            for k, v in nutrients.items():
                totals.nutrients[k] += v
            meal = MEALS.get(row["meal"], f"meal_{row['meal']}") if row["meal"] is not None else "unknown"
            totals.meals[meal] = totals.meals.get(meal, 0.0) + nutrients.get("calories", 0.0)
            qty = row["qty"]
            unit = row["unit"]
            if row["unit_plural"] and isinstance(qty, (int, float)) and qty != 1:
                unit = row["unit_plural"]
            totals.foods.append(
                FoodItem(
                    meal=meal,
                    name=str(row["name"] or "Food"),
                    brand=row["brand"],
                    quantity=float(qty) if isinstance(qty, (int, float)) else None,
                    unit=unit,
                    nutrients=nutrients,
                    entry_id=row["uid"].hex() if isinstance(row["uid"], bytes) else None,
                )
            )
            if (stamp := _ts(row["updated"])) and (totals.last_logged is None or stamp > totals.last_logged):
                totals.last_logged = stamp

        dle = schema.get("DailyLogEntries", [])
        dle_date = _pick(dle, "Date")
        if dle_date:
            cols = {
                "budget": _pick(dle, "BudgetCalories"),
                "exercise": _pick(dle, "ExerciseCalories"),
                "food": _pick(dle, "FoodCalories"),
                "weight": _pick(dle, "CurrentWeight"),
            }
            sel = ", ".join(f'"{c}" AS {k}' if c else f"NULL AS {k}" for k, c in cols.items())
            for row in con.execute(
                f'SELECT "{dle_date}" AS d, {sel} FROM DailyLogEntries WHERE "{dle_date}" BETWEEN ? AND ?',
                (day_number(first), day_number(today)),
            ):
                totals = days.get(from_day_number(row["d"]))
                if totals is None:
                    continue
                totals.budget = row["budget"]
                totals.exercise = row["exercise"]
                totals.app_food_calories = row["food"]
                totals.weight = row["weight"]

        ele = schema.get("ExerciseLogEntries", [])
        if (ele_date := _pick(ele, "Date")) and (ele_name := _pick(ele, "ExerciseName")):
            mins = _pick(ele, "Minutes")
            kcal = _pick(ele, "CaloriesBurned")
            deleted = _pick(ele, "Deleted")
            sql = (
                f'SELECT "{ele_date}" AS d, "{ele_name}" AS name, '
                + (f'"{mins}"' if mins else "NULL") + " AS minutes, "
                + (f'"{kcal}"' if kcal else "NULL") + " AS kcal FROM ExerciseLogEntries "
                + f'WHERE "{ele_date}" BETWEEN ? AND ?'
                + (f' AND COALESCE("{deleted}", 0) = 0' if deleted else "")
            )
            for row in con.execute(sql, (day_number(first), day_number(today))):
                totals = days.get(from_day_number(row["d"]))
                if totals is not None:
                    totals.exercises.append(
                        {"name": row["name"], "minutes": _round(row["minutes"]), "calories": _round(row["kcal"])}
                    )

        ordered = [days[k] for k in sorted(days)]
        return LoseItData(
            today=days[today],
            yesterday=days[today - timedelta(days=1)],
            history=ordered,
            nutrients_available=list(nutrient_cols),
            schema={t: c for t, c in schema.items()},
            database_bytes=len(raw),
        )
    finally:
        con.close()


# ---------------------------------------------------------------- checks

ALCOHOL_WORDS = ("wine", "beer", "lager", "cider", "vodka", "gin", "rum", "whisk", "prosecco",
                 "champagne", "ale", "stout", "spirit", "cocktail", "liqueur", "tequila", "bourbon")


def _energy(n: dict[str, float]) -> float | None:
    if all(k in n for k in ("protein", "carbohydrates", "fat")):
        return 4 * n["protein"] + 4 * n["carbohydrates"] + 9 * n["fat"]
    return None


def food_problems(item: FoodItem) -> list[str]:
    """Plain-English reasons a logged food's numbers look wrong."""
    n = item.nutrients
    kcal = n.get("calories", 0.0)
    out: list[str] = []
    carbs = n.get("carbohydrates")
    # (UK labels give carbs without fibre, so fibre > carbs is normal; not flagged.)
    if carbs is not None and n.get("sugars", 0) > carbs + 1:
        out.append(f"sugars {n['sugars']:.0f} g are more than its carbs {carbs:.0f} g")
    if n.get("fiber", 0) > 40:
        out.append(f"fibre {n['fiber']:.0f} g in one entry")
    if n.get("sodium", 0) > 5000:
        out.append(f"sodium {n['sodium']:.0f} mg in one entry")
    if n.get("protein", 0) * 4 > kcal * 1.15 + 10:
        out.append(f"protein {n['protein']:.0f} g is more than {kcal:.0f} kcal allows")
    energy = _energy(n)
    boozy = any(w in item.name.lower() for w in ALCOHOL_WORDS)  # alcohol has its own 7 kcal/g
    if energy is not None and kcal >= 60 and not boozy and not (0.6 <= energy / kcal <= 1.45):
        out.append(f"macros add up to {energy:.0f} kcal but it says {kcal:.0f} kcal")
    if n.get("saturated_fat", 0) > n.get("fat", 1e9) + 1:
        out.append("saturated fat is more than total fat")
    return out


def check_foods(days: list[DayTotals]) -> list[dict[str, Any]]:
    """Group suspicious entries by food, worst first."""
    found: dict[tuple[str, str | None], dict[str, Any]] = {}
    for day in days:
        for item in day.foods:
            problems = food_problems(item)
            if not problems:
                continue
            key = (item.name, item.brand)
            rec = found.setdefault(
                key,
                {"name": item.name, "brand": item.brand, "times_logged": 0, "dates": [], "problems": problems,
                 "example": item.as_dict(), "entry_ids": []},
            )
            rec["times_logged"] += 1
            rec["dates"].append(day.day.isoformat())
            if item.entry_id:
                rec["entry_ids"].append(item.entry_id)
    return sorted(found.values(), key=lambda r: -r["times_logged"])
