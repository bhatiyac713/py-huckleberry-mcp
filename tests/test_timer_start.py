"""Tests for starting timers, using the library's real timer code."""

import time
from datetime import datetime, timedelta, timezone
from functools import partial
from zoneinfo import ZoneInfo

import pytest
from huckleberry_api import HuckleberryAPI
from huckleberry_mcp.tools import feeding, sleep

CHILD = "child1"
TIMEZONE = ZoneInfo("America/New_York")  # The mock account's


@pytest.fixture(autouse=True)
def library_timers(db):
    """Run the library's timer methods against the test Firestore."""
    api = sleep.get_authenticated_api.return_value
    for name in (
        "start_sleep", "pause_sleep", "cancel_sleep", "complete_sleep",
        "start_feeding", "pause_feeding", "cancel_feeding", "complete_feeding", "switch_feeding_side",
    ):
        getattr(api, name).side_effect = partial(getattr(HuckleberryAPI, name), api)


def _minutes_ago(minutes):
    return datetime.now(TIMEZONE).replace(microsecond=0) - timedelta(minutes=minutes)


def _timer(db, collection):
    return db.collection(collection).document(CHILD).get().to_dict()["timer"]


def _entries(db, collection):
    return [doc.to_dict() for doc in db.collection(collection).document(CHILD).collection("intervals").stream()]


async def test_sleep_started_in_the_past(db):
    """The case from the issue: the nap began 10 minutes before the timer was started."""
    start = _minutes_ago(10)

    result = await sleep.start_sleep(CHILD, start_time=start.isoformat())

    assert result["timestamp"] == start.isoformat()
    timer = _timer(db, "sleep")
    assert timer["active"] is True
    assert timer["timerStartTime"] == start.timestamp() * 1000

    await sleep.complete_sleep(CHILD)
    [entry] = _entries(db, "sleep")
    assert entry["start"] == start.timestamp()
    assert entry["duration"] == pytest.approx(600, abs=5)


@pytest.mark.parametrize("to_text", [
    lambda start: start.replace(tzinfo=None).isoformat(),  # In the account's timezone
    lambda start: start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
])
async def test_start_time_formats(db, to_text):
    start = _minutes_ago(10)
    await sleep.start_sleep(CHILD, start_time=to_text(start))
    assert _timer(db, "sleep")["timerStartTime"] == start.timestamp() * 1000


async def test_breastfeeding_started_in_the_past(db):
    """The time since the start counts toward the first side."""
    start = _minutes_ago(10)

    result = await feeding.start_breastfeeding(CHILD, "right", start_time=start.isoformat())
    assert result["timestamp"] == start.isoformat()

    await feeding.switch_feeding_side(CHILD)
    await feeding.complete_feeding(CHILD)
    [entry] = _entries(db, "feed")
    assert entry["start"] == start.timestamp()
    assert entry["rightDuration"] == pytest.approx(600, abs=5)
    assert entry["leftDuration"] == pytest.approx(0, abs=5)


async def test_timers_start_now_by_default(db):
    before = time.time()
    await sleep.start_sleep(CHILD)
    await feeding.start_breastfeeding(CHILD, "left")
    after = time.time()

    assert before * 1000 <= _timer(db, "sleep")["timerStartTime"] <= after * 1000
    assert before <= _timer(db, "feed")["feedStartTime"] <= after


@pytest.mark.parametrize("start_time, error", [
    (_minutes_ago(-10).isoformat(), "in the future"),
    ("ten minutes ago", "Invalid isoformat"),
])
async def test_invalid_start_time_starts_nothing(db, start_time, error):
    with pytest.raises(ValueError, match=error):
        await sleep.start_sleep(CHILD, start_time=start_time)
    with pytest.raises(ValueError, match=error):
        await feeding.start_breastfeeding(CHILD, "left", start_time=start_time)

    for collection in ("sleep", "feed"):
        assert db.collection(collection).document(CHILD).get().to_dict() is None


SLEEP_TIMER = ("sleep", sleep.start_sleep, sleep.pause_sleep, (sleep.complete_sleep, sleep.cancel_sleep))
FEEDING_TIMER = (
    "feed", partial(feeding.start_breastfeeding, side="left"), feeding.pause_feeding,
    (feeding.complete_feeding, feeding.cancel_feeding),
)


@pytest.mark.parametrize("collection, start, pause, ends", [SLEEP_TIMER, FEEDING_TIMER])
async def test_active_timer_is_not_replaced(db, collection, start, pause, ends):
    for end in ends:
        await start(CHILD)
        running = _timer(db, collection)
        with pytest.raises(ValueError, match="already running"):
            await start(CHILD, start_time=_minutes_ago(10).isoformat())
        assert _timer(db, collection) == running

        await pause(CHILD)
        paused = _timer(db, collection)
        with pytest.raises(ValueError, match="already paused"):
            await start(CHILD)
        assert _timer(db, collection) == paused

        await end(CHILD)  # The next round starts a new timer


async def test_sleep_and_feeding_timers_are_independent(db):
    await sleep.start_sleep(CHILD)
    await feeding.start_breastfeeding(CHILD, "left")
    assert _timer(db, "sleep")["active"] and _timer(db, "feed")["active"]
