"""Building write transactions for Lose It!'s sync gateway.

Lose It!'s phone apps sync by posting protobuf "transaction bundles" to
``https://gateway.loseit.com/user/loseItTransactionBundle``. A change to a
diary entry is the whole entry re-sent under the same unique id (deletes set
a ``deleted`` flag). Field numbers follow the layout documented by
fxrouleau/loseit-mcp (``client/docs/wire-format.md``); this is an independent
implementation.

Every write in this integration is previewed first and only sent when the
caller passes ``confirm: true``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import os
import sqlite3
import struct
import time
from typing import Any
import uuid

from .api import LOSEIT_EPOCH, MEALS, LoseItDataError, from_day_number

UNSET = -1
# The app's built-in "Calories" food, used for quick "Add Calories" entries.
CALORIES_FOOD_UUID = uuid.UUID("E7EAD450-DB47-40A3-9BEE-6027B96EF723").bytes
MEASURE_EACH = 5

# Our nutrient key -> (FoodNutrients field number, map key, DB column)
NUTRIENT_FIELDS: dict[str, tuple[int, str, str]] = {
    "calories": (2, "energy", "Calories"),
    "fat": (3, "fat", "Fat"),
    "saturated_fat": (4, "saturated_fat", "SaturatedFat"),
    "cholesterol": (5, "cholesterol", "Cholesterol"),
    "sodium": (6, "sodium", "Sodium"),
    "carbohydrates": (7, "carbohydrate", "Carbohydrates"),
    "fiber": (8, "fiber", "Fiber"),
    "sugars": (9, "sugar", "Sugars"),
    "protein": (10, "protein", "Protein"),
}


# ------------------------------------------------------------ protobuf


def _varint(n: int) -> bytes:
    if n < 0:
        n &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


class Msg:
    """Tiny protobuf message writer."""

    def __init__(self) -> None:
        self.buf = bytearray()

    def int(self, field_no: int, value: int) -> Msg:
        self.buf += _varint(field_no << 3) + _varint(int(value))
        return self

    def dbl(self, field_no: int, value: float) -> Msg:
        self.buf += _varint((field_no << 3) | 1) + struct.pack("<d", float(value))
        return self

    def raw(self, field_no: int, value: bytes) -> Msg:
        self.buf += _varint((field_no << 3) | 2) + _varint(len(value)) + value
        return self

    def str(self, field_no: int, value: str) -> Msg:
        return self.raw(field_no, (value or "").encode())

    def msg(self, field_no: int, value: Msg) -> Msg:
        return self.raw(field_no, bytes(value.buf))

    def bytes(self) -> bytes:
        return bytes(self.buf)


def read_message(b: bytes) -> dict[int, list[Any]]:
    """Schemaless decode, enough to read the bundle acknowledgement."""
    out: dict[int, list[Any]] = {}
    i = 0
    while i < len(b):
        tag = 0
        shift = 0
        while True:
            byte = b[i]
            i += 1
            tag |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                break
        field_no, wt = tag >> 3, tag & 7
        if wt == 0:
            v = 0
            shift = 0
            while True:
                byte = b[i]
                i += 1
                v |= (byte & 0x7F) << shift
                shift += 7
                if not byte & 0x80:
                    break
        elif wt == 1:
            v = struct.unpack_from("<Q", b, i)[0]
            i += 8
        elif wt == 2:
            ln = 0
            shift = 0
            while True:
                byte = b[i]
                i += 1
                ln |= (byte & 0x7F) << shift
                shift += 7
                if not byte & 0x80:
                    break
            v = b[i : i + ln]
            i += ln
        elif wt == 5:
            v = struct.unpack_from("<I", b, i)[0]
            i += 4
        else:
            raise ValueError(f"wire type {wt}")
        out.setdefault(field_no, []).append(v)
    return out


def now_ms() -> int:
    return int(time.time() * 1000)


BLANK_STYLE = 1  # 0: send -1 everywhere, 1: omit from map, 2: omit everywhere


def txn_id() -> int:
    return int.from_bytes(os.urandom(4), "big") & 0x7FFFFFFF


# ------------------------------------------------------------ snapshot reads


@dataclass
class Entry:
    """Everything needed to re-send one diary entry."""

    uid: bytes
    food_uid: bytes
    day: date
    meal: int
    order: int
    quantity: float
    base_units: float
    measure_id: int
    measure_name: str
    measure_plural: str
    created: int | None
    name: str
    product_name: str
    display_name: str
    nutrients: dict[str, float] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        return {
            "entry_id": self.uid.hex(),
            "date": self.day.isoformat(),
            "meal": MEALS.get(self.meal, str(self.meal)),
            "name": self.display_name,
            "brand": self.product_name or None,
            "amount": f"{self.quantity:g} {self.measure_plural if self.quantity != 1 else self.measure_name}",
            "nutrients": {k: (None if v < 0 else round(v, 1)) for k, v in self.nutrients.items()},
        }


@dataclass
class DayState:
    """The day's DailyLogEntries row (drives the app's calorie banner)."""

    day_num: int
    weight: float
    eer: float
    activity: int
    budget: float
    food: float
    exercise: float


def _con(raw: bytes) -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.deserialize(raw)
    con.row_factory = sqlite3.Row
    return con


def find_entry(raw: bytes, entry_id: str) -> Entry:
    """Read one diary entry (by its hex id) from the snapshot."""
    try:
        uid = bytes.fromhex(entry_id.strip())
    except ValueError as err:
        raise LoseItDataError("entry_id must be the hex id from get_food_log") from err
    con = _con(raw)
    try:
        have = {r[1] for r in con.execute('PRAGMA table_info("FoodLogEntries")')}
        cols = ", ".join(
            (f'fle."{c}"' if c in have else "NULL") + f' AS "{k}"' for k, (_, _, c) in NUTRIENT_FIELDS.items()
        )
        row = con.execute(
            f"""SELECT fle.UniqueId, fle.FoodUniqueId, fle.Date, fle.MealType, fle.EntryOrder,
                       fle.Quantity, fle.BaseUnits, fle.MeasureId, fle.MeasureName, fle.MeasureNamePlural,
                       fle.Created, fle.Deleted, af.Name AS af_name, af.ProductName AS af_product,
                       (SELECT Value FROM EntityValues ev WHERE ev.EntityId = fle.UniqueId
                          AND ev.Name = 'FoodLogOverrideName' AND COALESCE(ev.Deleted, 0) = 0
                          ORDER BY ev.LastUpdated DESC LIMIT 1) AS override, {cols}
                FROM FoodLogEntries fle LEFT JOIN ActiveFoods af ON af.UniqueId = fle.FoodUniqueId
                WHERE fle.UniqueId = ?""",
            (uid,),
        ).fetchone()
    finally:
        con.close()
    if row is None:
        raise LoseItDataError(f"No diary entry {entry_id}")
    if row["Deleted"]:
        raise LoseItDataError("That entry is already deleted")
    name = row["af_name"] or "Food"
    return Entry(
        uid=row["UniqueId"],
        food_uid=row["FoodUniqueId"],
        day=from_day_number(row["Date"]),
        meal=int(row["MealType"] or 0),
        order=int(row["EntryOrder"] or 0),
        quantity=float(row["Quantity"] or 1),
        base_units=float(row["BaseUnits"] or row["Quantity"] or 1),
        measure_id=int(row["MeasureId"] or MEASURE_EACH),
        measure_name=row["MeasureName"] or "Each",
        measure_plural=row["MeasureNamePlural"] or row["MeasureName"] or "Each",
        created=row["Created"],
        name=name,
        product_name=row["af_product"] or "",
        display_name=row["override"] or name,
        nutrients={k: float(row[k]) if row[k] is not None else UNSET for k in NUTRIENT_FIELDS},
    )


def day_state(raw: bytes, day: date) -> DayState | None:
    """The DailyLogEntries row for a day (or a template from the latest row)."""
    n = (day - LOSEIT_EPOCH).days
    con = _con(raw)
    try:
        row = con.execute("SELECT * FROM DailyLogEntries WHERE Date = ?", (n,)).fetchone()
        template = row or con.execute("SELECT * FROM DailyLogEntries ORDER BY Date DESC LIMIT 1").fetchone()
    finally:
        con.close()
    if template is None:
        return None
    return DayState(
        day_num=n,
        weight=float(template["CurrentWeight"] or 0),
        eer=float(template["CurrentEER"] or 0),
        activity=int(template["CurrentActivityLevel"] or 1),
        budget=float(template["BudgetCalories"] or 0),
        food=float(row["FoodCalories"] or 0) if row else 0.0,
        exercise=float(row["ExerciseCalories"] or 0) if row else 0.0,
    )


# ------------------------------------------------------------ builders


def _identifier(name: str, product: str, food_uid: bytes) -> Msg:
    return (
        Msg().int(1, UNSET).str(2, name).int(3, UNSET).int(4, 0).str(5, "")
        .str(6, product or name).str(7, product).raw(8, food_uid)
    )


def _serving(e: Entry, nutrients: dict[str, float]) -> Msg:
    measure = Msg().int(1, e.measure_id).str(2, e.measure_name).str(3, e.measure_plural)
    unit = e.measure_name if e.quantity == 1 else e.measure_plural
    size = (
        Msg().str(1, f"{e.quantity:g} {unit}").dbl(2, e.quantity).dbl(3, e.quantity)
        .msg(4, measure).int(5, 1)
    )
    nut = Msg().dbl(1, e.base_units)
    # Lose It!'s server refuses -1 ("unknown") in the nutrient map, so unknown
    # nutrients are left out of it; BLANK_STYLE 2 also leaves them out of the
    # fixed fields. services._run picks the style the server accepts.
    for key, (fno, _, _) in NUTRIENT_FIELDS.items():
        v = nutrients.get(key, UNSET)
        if v >= 0 or BLANK_STYLE < 2:
            nut.dbl(fno, v)
    for key, (_, map_key, _) in NUTRIENT_FIELDS.items():
        v = nutrients.get(key, UNSET)
        if v >= 0 or BLANK_STYLE < 1:
            nut.msg(13, Msg().str(1, map_key).dbl(2, v))
    return Msg().msg(1, size).msg(2, nut)


def _entry(e: Entry, nutrients: dict[str, float], deleted: bool = False) -> Msg:
    now = now_ms()
    context = (
        Msg().int(1, UNSET).int(2, (e.day - LOSEIT_EPOCH).days).int(3, e.meal).int(4, e.order)
        .raw(5, e.uid).int(6, 1 if deleted else 0).int(7, 0).int(8, now).int(9, 0)
        .int(12, e.created or now)
    )
    return Msg().msg(2, context).msg(3, _identifier(e.name, e.product_name, e.food_uid)).msg(4, _serving(e, nutrients))


def _active_food(e: Entry, nutrients: dict[str, float]) -> Msg:
    return (
        Msg().int(1, UNSET).msg(2, _identifier(e.name, e.product_name, e.food_uid))
        .msg(3, _serving(e, nutrients)).int(4, 1).int(5, 221568).int(6, 3).int(7, 1).int(8, 0)
        .int(9, now_ms())
    )


def _daily(state: DayState, food_calories: float) -> Msg:
    activity = Msg().dbl(1, state.weight).dbl(2, state.eer).int(3, state.activity)
    profile = Msg().dbl(1, state.budget).msg(2, activity)
    return (
        Msg().int(1, state.day_num).msg(2, profile).dbl(3, max(0.0, food_calories))
        .dbl(4, state.exercise).int(5, now_ms())
    )


def bundle(transactions: list[Msg], user_id: int) -> bytes:
    req = Msg()
    for t in transactions:
        req.msg(1, t)
    req.int(2, now_ms() - 1000).int(4, user_id)
    return req.bytes()


def _txn(*, foods: list[Msg] = (), entries: list[Msg] = (), daily: Msg | None = None,
         values: list[Msg] = ()) -> tuple[int, Msg]:
    tid = txn_id()
    t = Msg().int(1, tid)
    for f in foods:
        t.msg(2, f)
    for e in entries:
        t.msg(7, e)
    if daily is not None:
        t.msg(12, daily)
    t.int(16, 2)
    for v in values:
        t.msg(23, v)
    return tid, t


@dataclass
class Plan:
    """A write, ready to preview or send."""

    action: str
    preview: dict[str, Any]
    transactions: list[Msg]
    txn_ids: list[int]
    entry_id: str


def plan_fix(raw: bytes, entry_id: str, changes: dict[str, float]) -> Plan:
    e = find_entry(raw, entry_id)
    new = dict(e.nutrients)
    new.update({k: float(v) for k, v in changes.items()})
    txns: list[tuple[int, Msg]] = [_txn(entries=[_entry(e, new)])]
    delta = new["calories"] - max(e.nutrients["calories"], 0)
    state = day_state(raw, e.day)
    if delta and state:
        txns.append(_txn(daily=_daily(state, state.food + delta)))
    after = Entry(**{**e.__dict__, "nutrients": new})
    return Plan(
        "fix_entry",
        {"before": e.summary(), "after": after.summary()},
        [t for _, t in txns],
        [i for i, _ in txns],
        e.uid.hex(),
    )


def plan_fix_many(raw: bytes, entry_ids: list[str], changes: dict[str, float]) -> Plan:
    """Apply nutrient changes to several entries of one food in one bundle.

    The values are for the most common portion; entries logged at another
    portion are scaled by their calories (2 servings get double). -1 (blank)
    is never scaled.
    """
    if not entry_ids:
        raise LoseItDataError("No matching diary entries")
    entries = [find_entry(raw, i) for i in entry_ids]
    kcals = [round(e.nutrients.get("calories", -1), 1) for e in entries]
    usable = [k for k in kcals if k > 0]
    ref = max(set(usable), key=usable.count) if usable else None
    txns: list[tuple[int, Msg]] = []
    day_delta: dict[date, float] = {}
    portions: dict[str, int] = {}
    skipped: list[str] = []
    first_before = first_after = None
    scaled_example = None
    for e, k in zip(entries, kcals):
        if ref is not None and k <= 0:
            skipped.append(e.uid.hex())  # can't tell its portion size
            continue
        scale = k / ref if ref else 1.0
        amount = e.summary()["amount"]
        portions[amount] = portions.get(amount, 0) + 1
        new = dict(e.nutrients)
        new.update({n: (float(v) if v < 0 else round(float(v) * scale, 2)) for n, v in changes.items()})
        txns.append(_txn(entries=[_entry(e, new)]))
        delta = new["calories"] - max(e.nutrients["calories"], 0)
        if delta:
            day_delta[e.day] = day_delta.get(e.day, 0.0) + delta
        after = Entry(**{**e.__dict__, "nutrients": new}).summary()
        if first_before is None and abs(scale - 1) < 1e-6:
            first_before, first_after = e.summary(), after
        elif scaled_example is None and abs(scale - 1) >= 1e-6:
            scaled_example = {"before": e.summary(), "after": after}
    if not txns:
        raise LoseItDataError("No entries could be changed")
    for day, delta in day_delta.items():
        if state := day_state(raw, day):
            txns.append(_txn(daily=_daily(state, state.food + delta)))
    return Plan(
        "fix_food",
        {
            "entries": len(entries) - len(skipped),
            "portions_logged": portions,
            "values_are_for": f"{ref:g} kcal portion" if ref else None,
            "example_before": first_before,
            "example_after": first_after,
            "scaled_example": scaled_example,
            "skipped_no_calories": skipped,
            "calorie_change_total": round(sum(day_delta.values()), 1),
        },
        [t for _, t in txns],
        [i for i, _ in txns],
        entry_ids[0],
    )


def plan_delete(raw: bytes, entry_id: str) -> Plan:
    e = find_entry(raw, entry_id)
    txns = [_txn(entries=[_entry(e, e.nutrients, deleted=True)])]
    state = day_state(raw, e.day)
    if state and e.nutrients["calories"] > 0:
        txns.append(_txn(daily=_daily(state, state.food - e.nutrients["calories"])))
    return Plan("delete_entry", {"delete": e.summary()}, [t for _, t in txns], [i for i, _ in txns], e.uid.hex())


def plan_add(raw: bytes, day: date, meal: int, name: str, nutrients: dict[str, float]) -> Plan:
    """A quick "Add Calories" entry with a name and macros."""
    kcal = float(nutrients["calories"])
    e = Entry(
        uid=uuid.uuid4().bytes, food_uid=CALORIES_FOOD_UUID, day=day, meal=meal, order=0,
        quantity=kcal, base_units=kcal, measure_id=MEASURE_EACH, measure_name="Each",
        measure_plural="Each", created=None, name="Calories", product_name="Calories", display_name=name,
        nutrients={k: float(nutrients.get(k, 0.0)) for k in NUTRIENT_FIELDS},
    )
    now = now_ms()
    override = Msg().raw(1, e.uid).int(2, 9).str(3, "FoodLogOverrideName").str(4, name).int(5, 0).int(6, now)
    txns = [_txn(foods=[_active_food(e, e.nutrients)], entries=[_entry(e, e.nutrients)], values=[override])]
    state = day_state(raw, day)
    if state:
        txns.append(_txn(daily=_daily(state, state.food + kcal)))
    return Plan("log_food", {"add": e.summary()}, [t for _, t in txns], [i for i, _ in txns], e.uid.hex())
