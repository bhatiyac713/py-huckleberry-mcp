"""Tests for the tools that correct logged entries."""

import pytest
from unittest.mock import patch
from huckleberry_mcp.tools import diaper, feeding, growth, meal, sleep
from huckleberry_mcp.tools.meal import MealFood

CHILD = "child1"
UPDATE_TOOLS = [
    sleep.update_sleep, feeding.update_bottle_feeding, feeding.update_breastfeeding, meal.update_meal,
    diaper.update_diaper, diaper.update_potty, growth.update_growth,
]


def _prefs(db, collection):
    return db.collection(collection).document(CHILD).get().to_dict()["prefs"]


def _stored(db, collection, interval_id, subcollection="intervals"):
    return db.collection(collection).document(CHILD).collection(subcollection).document(interval_id).get().to_dict()


@pytest.fixture(autouse=True)
def child_docs(db):
    """The child's documents, which already exist in a real account."""
    for name in ("sleep", "feed", "diaper", "health"):
        db.collection(name).document(CHILD).set({"prefs": {"reminder": "keep"}})


async def _log_nap(start="2024-01-15T13:44:00", end="2024-01-15T15:00:00"):
    return (await sleep.log_sleep(CHILD, start, end_time=end))["interval_id"]


async def test_sleep_start_keeps_end(db):
    """The case from the issue: the timer was started late."""
    nap = await _log_nap()
    before = _stored(db, "sleep", nap)

    result = await sleep.update_sleep(CHILD, nap, start_time="2024-01-15T13:40:00")

    assert result["start_time"] == "2024-01-15T13:40:00-05:00"
    assert result["end_time"] == "2024-01-15T15:00:00-05:00"
    assert result["duration_minutes"] == 80
    after = _stored(db, "sleep", nap)
    assert after["lastUpdated"] >= before["lastUpdated"]
    assert after == {**before, "start": before["start"] - 240, "duration": 4800, "lastUpdated": after["lastUpdated"]}
    prefs = _prefs(db, "sleep")
    assert prefs["lastSleep"] == {"start": after["start"], "duration": 4800, "offset": 300.0}
    assert prefs["reminder"] == "keep"

    [entry] = await sleep.get_sleep_history(CHILD, "2024-01-15", "2024-01-16")
    assert entry["interval_id"] == nap
    assert entry["end_time"] == "2024-01-15T15:00:00-05:00"


@pytest.mark.parametrize("kwargs, start, end", [
    ({"end_time": "2024-01-15T15:30:00"}, "13:44", "15:30"),
    ({"duration_minutes": 30}, "13:44", "14:14"),
    ({"start_time": "2024-01-15T16:00:00", "duration_minutes": 30}, "16:00", "16:30"),
])
async def test_sleep_end(db, kwargs, start, end):
    result = await sleep.update_sleep(CHILD, await _log_nap(), **kwargs)
    assert (result["start_time"][11:16], result["end_time"][11:16]) == (start, end)


@pytest.mark.parametrize("kwargs, error", [
    ({"start_time": "2024-01-15T15:00:00"}, "must end after"),
    ({"duration_minutes": 0}, "must end after"),
    ({"end_time": "2024-01-15T15:30:00", "duration_minutes": 5}, "not both"),
])
async def test_sleep_invalid(db, kwargs, error):
    nap = await _log_nap()
    before = _stored(db, "sleep", nap)
    with pytest.raises(ValueError, match=error):
        await sleep.update_sleep(CHILD, nap, **kwargs)
    assert _stored(db, "sleep", nap) == before


async def test_summary_ignores_older_entry(db):
    """Editing an older entry must not make it the latest one."""
    older = await _log_nap()
    await _log_nap("2024-01-15T18:00:00", "2024-01-15T19:00:00")
    latest = _prefs(db, "sleep")["lastSleep"]

    await sleep.update_sleep(CHILD, older, duration_minutes=10)

    assert _prefs(db, "sleep")["lastSleep"] == latest


async def test_summary_when_latest_changes(db):
    """Moving the latest entry back makes another one the latest, and moving it forward undoes that."""
    first = await _log_nap()
    second = await _log_nap("2024-01-15T18:00:00", "2024-01-15T19:00:00")

    await sleep.update_sleep(CHILD, second, start_time="2024-01-15T08:00:00", duration_minutes=60)
    assert _prefs(db, "sleep")["lastSleep"]["start"] == _stored(db, "sleep", first)["start"]

    await sleep.update_sleep(CHILD, second, start_time="2024-01-15T18:00:00", duration_minutes=60)
    assert _prefs(db, "sleep")["lastSleep"]["start"] == _stored(db, "sleep", second)["start"]


async def test_batched_entry(db):
    """The app stores some entries in batches. Only the edited one may change."""
    entry = {"start": 1705332600, "duration": 600, "offset": 300}
    ref = db.collection("sleep").document(CHILD).collection("intervals").document("batch")
    ref.set({"multi": True, "data": {"1705332600000-ab": entry, "1705300000000-cd": {**entry, "start": 1705300000}}})
    history = await sleep.get_sleep_history(CHILD, "2024-01-15", "2024-01-16")
    assert [e["interval_id"] for e in history] == ["1705300000000-cd", "1705332600000-ab"]

    await sleep.update_sleep(CHILD, "1705332600000-ab", duration_minutes=20)

    batch = ref.get().to_dict()
    assert batch["data"]["1705332600000-ab"]["duration"] == 1200
    assert batch["data"]["1705300000000-cd"] == {**entry, "start": 1705300000}
    assert set(batch) == {"multi", "data", "lastUpdated"}
    assert _prefs(db, "sleep")["lastSleep"]["duration"] == 1200


async def test_bottle(db):
    bottle = (await feeding.log_bottle_feeding(CHILD, 4, timestamp="2024-01-15T10:00:00"))["interval_id"]
    assert _prefs(db, "feed")["lastBottle"]["bottleAmount"] == 4

    result = await feeding.update_bottle_feeding(
        CHILD, bottle, amount=120, units="ml", bottle_type="Breast Milk", timestamp="2024-01-15T10:05:00"
    )

    assert (result["amount"], result["units"], result["bottle_type"]) == (120, "ml", "Breast Milk")
    assert result["timestamp"] == "2024-01-15T10:05:00-05:00"
    assert _prefs(db, "feed")["lastBottle"] == {
        "mode": "bottle", "start": 1705331100, "bottleType": "Breast Milk",
        "bottleAmount": 120, "bottleUnits": "ml", "offset": 300.0,
    }
    [entry] = await feeding.get_feeding_history(CHILD, "2024-01-15", "2024-01-16")
    assert (entry["interval_id"], entry["amount"], entry["units"]) == (bottle, 120, "ml")
    assert entry["bottle_type"] == "Breast Milk"


async def test_breastfeeding(db):
    feed = (await feeding.log_breastfeeding(CHILD, "2024-01-15T10:00:00", 10, 5))["interval_id"]

    result = await feeding.update_breastfeeding(CHILD, feed, right_duration_minutes=12)
    assert (result["left_duration_minutes"], result["right_duration_minutes"]) == (10, 12)
    assert result["last_side"] == "left"

    # A side without any time can't be the last one.
    result = await feeding.update_breastfeeding(CHILD, feed, left_duration_minutes=0)
    assert result["last_side"] == "right"
    prefs = _prefs(db, "feed")
    assert (prefs["lastNursing"]["duration"], prefs["lastNursing"]["leftDuration"]) == (720, 0)
    assert prefs["lastSide"] == {"start": 1705330800, "lastSide": "right"}

    with pytest.raises(ValueError, match="At least one side"):
        await feeding.update_breastfeeding(CHILD, feed, right_duration_minutes=0)


async def test_diaper(db):
    change = (await diaper.log_diaper(
        CHILD, "both", "little", "big", "brown", "loose", True, "Outing", "2024-01-15T10:00:00"
    ))["interval_id"]

    result = await diaper.update_diaper(CHILD, change, mode="pee", diaper_rash=False, notes="")

    # Poo details don't fit the new mode.
    stored = _stored(db, "diaper", change)
    del stored["lastUpdated"]
    assert stored == {"start": 1705330800, "mode": "pee", "offset": 300.0, "quantity": {"pee": 0.0}}
    assert (result["pee_amount"], result["poo_amount"], result["color"]) == ("little", None, None)
    assert (result["diaper_rash"], result["notes"]) == (False, None)
    assert _prefs(db, "diaper")["lastDiaper"]["mode"] == "pee"

    with pytest.raises(ValueError, match="Change the mode too"):
        await diaper.update_diaper(CHILD, change, color="brown")
    result = await diaper.update_diaper(CHILD, change, mode="both", poo_amount="medium", color="green")
    assert (result["pee_amount"], result["poo_amount"], result["color"]) == ("little", "medium", "green")


async def test_potty(db):
    await diaper.log_diaper(CHILD, "pee", timestamp="2024-01-15T09:00:00")
    potty = (await diaper.log_potty(CHILD, "satButDry", timestamp="2024-01-15T10:00:00"))["interval_id"]

    with pytest.raises(ValueError, match="Invalid mode 'dry'"):
        await diaper.update_potty(CHILD, potty, result="wentPotty")
    result = await diaper.update_potty(CHILD, potty, result="wentPotty", mode="poo", color="brown")
    assert (result["result"], result["mode"], result["color"]) == ("wentPotty", "poo", "brown")
    assert _prefs(db, "diaper")["lastPotty"]["mode"] == "poo"
    assert _prefs(db, "diaper")["lastDiaper"]["mode"] == "pee"

    result = await diaper.update_potty(CHILD, potty, result="satButDry")
    assert (result["mode"], result["color"]) == ("dry", None)


async def test_growth(db):
    entry = (await growth.log_growth(CHILD, weight=5, height=60, units="metric", timestamp="2024-01-15T10:00:00"))
    entry = entry["interval_id"]
    db.collection("health").document(CHILD).collection("data").document("med").set(
        {"mode": "medication", "start": 1705340000, "amount": 5}
    )

    # New values use the entry's own units by default.
    result = await growth.update_growth(CHILD, entry, weight=5.5, head=40)

    assert (result["weight"], result["height"], result["head"]) == (5.5, 60, 40)
    assert (result["weight_units"], result["height_units"], result["head_units"]) == ("kg", "cm", "hcm")
    assert _prefs(db, "health")["lastGrowthEntry"] == _stored(db, "health", entry, "data")

    result = await growth.update_growth(CHILD, entry, weight=12, units="imperial")
    assert (result["weight_units"], result["height_units"]) == ("lbs", "cm")

    with pytest.raises(ValueError, match="not a growth entry"):
        await growth.update_growth(CHILD, "med", weight=5)
    with pytest.raises(ValueError, match="pass the measurements"):
        await growth.update_growth(CHILD, entry, units="metric")
    with pytest.raises(ValueError, match="positive"):
        await growth.update_growth(CHILD, entry, weight=0)


async def test_meal(db):
    with patch("huckleberry_mcp.tools.meal._curated_foods", {"banana": "c1"}):
        dinner = (await meal.log_meal(
            CHILD, [MealFood(name="Soup"), MealFood(name="Rice")], "MEH", "Dinner", "2024-01-15T18:00:00"
        ))["interval_id"]
        custom = db.collection("types").document(CHILD).collection("custom")
        [soup] = [doc.reference for doc in custom.stream() if doc.to_dict()["name"] == "Soup"]
        soup.update({"archived": True})

        result = await meal.update_meal(
            CHILD, dinner, [MealFood(name="soup", amount="half"), MealFood(name="Banana")], reaction="", notes="Late"
        )

        assert result["foods"] == [
            {"name": "soup", "amount": "half", "source": "custom"},
            {"name": "Banana", "amount": None, "source": "curated"},
        ]
        assert (result["reaction"], result["notes"]) == (None, "Late")
        # The meal keeps its own soup, though it's archived now.
        assert len(list(custom.stream())) == 2
        assert set(_stored(db, "feed", dinner)["foods"]) == {soup.id, "c1"}
        assert _prefs(db, "feed")["lastSolid"]["foods"] == _stored(db, "feed", dinner)["foods"]

        # Nothing is added to the child's foods if another value is invalid.
        with pytest.raises(ValueError, match="isoformat"):
            await meal.update_meal(CHILD, dinner, [MealFood(name="Kiwi")], timestamp="noon")
        assert len(list(custom.stream())) == 2


@pytest.mark.parametrize("tool", UPDATE_TOOLS)
async def test_unknown_entry(db, tool):
    with pytest.raises(ValueError, match="No .* entry with interval_id 'nope'"):
        await tool(CHILD, "nope")
    with pytest.raises(ValueError, match="Invalid interval_id"):
        await tool(CHILD, "a/b/c")


async def test_entry_of_another_kind(db):
    bottle = (await feeding.log_bottle_feeding(CHILD, 4))["interval_id"]
    with pytest.raises(ValueError, match="not a breastfeeding entry"):
        await feeding.update_breastfeeding(CHILD, bottle, left_duration_minutes=5)
    with pytest.raises(ValueError, match="not a meal entry"):
        await meal.update_meal(CHILD, bottle, notes="x")
    potty = (await diaper.log_potty(CHILD, "accident", "pee"))["interval_id"]
    with pytest.raises(ValueError, match="not a diaper entry"):
        await diaper.update_diaper(CHILD, potty, mode="poo")


async def test_nothing_to_change(db):
    nap = await _log_nap()
    bottle = (await feeding.log_bottle_feeding(CHILD, 4))["interval_id"]
    for update in (sleep.update_sleep(CHILD, nap), feeding.update_bottle_feeding(CHILD, bottle)):
        with pytest.raises(ValueError, match="at least one value"):
            await update
