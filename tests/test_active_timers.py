"""Tests for showing active timers, using the library's real timer code."""

import time
from datetime import datetime, timedelta
from functools import partial
from zoneinfo import ZoneInfo

import pytest
from huckleberry_api import HuckleberryAPI
from huckleberry_mcp.tools import feeding, sleep, timers

CHILD = "child1"
TIMEZONE = ZoneInfo("America/New_York")  # The mock account's


@pytest.fixture(autouse=True)
def api(db):
    """The mock account, with the library's timer methods running against the test Firestore."""
    api = sleep.get_authenticated_api.return_value
    for name in (
        "start_sleep", "pause_sleep", "resume_sleep", "cancel_sleep", "complete_sleep",
        "start_feeding", "pause_feeding", "resume_feeding", "cancel_feeding", "switch_feeding_side",
    ):
        getattr(api, name).side_effect = partial(getattr(HuckleberryAPI, name), api)
    return api


def _minutes_ago(minutes):
    return (datetime.now(TIMEZONE).replace(microsecond=0) - timedelta(minutes=minutes)).isoformat()


async def test_no_timer_is_active(db):
    assert await timers.get_active_timers() == []

    # Ended timers stay in the document
    await sleep.start_sleep(CHILD)
    await sleep.complete_sleep(CHILD)
    await feeding.start_breastfeeding(CHILD, "left")
    await feeding.cancel_feeding(CHILD)
    assert await timers.get_active_timers() == []


async def test_all_children_and_types(db, api):
    api.get_children.return_value = [{"uid": "child1", "name": "Alice"}, {"uid": "child2", "name": "Bob"}]
    nap, feed, other_nap = _minutes_ago(120), _minutes_ago(10), _minutes_ago(5)
    await sleep.start_sleep("child1", start_time=nap)
    await feeding.start_breastfeeding("child1", "right", start_time=feed)
    await sleep.start_sleep("child2", start_time=other_nap)

    assert await timers.get_active_timers() == [
        {"child_uid": "child1", "child_name": "Alice", "timer_type": "sleep", "state": "running",
         "start_time": nap, "paused_at": None},
        {"child_uid": "child1", "child_name": "Alice", "timer_type": "breastfeeding", "state": "running",
         "start_time": feed, "side": "right", "left_duration_minutes": 0, "right_duration_minutes": 10},
        {"child_uid": "child2", "child_name": "Bob", "timer_type": "sleep", "state": "running",
         "start_time": other_nap, "paused_at": None},
    ]


async def test_paused_sleep(db):
    start = _minutes_ago(30)
    await sleep.start_sleep(CHILD, start_time=start)
    await sleep.pause_sleep(CHILD)

    [timer] = await timers.get_active_timers()
    assert (timer["state"], timer["start_time"]) == ("paused", start)
    assert datetime.fromisoformat(timer["paused_at"]).timestamp() == pytest.approx(time.time(), abs=5)

    # The stored end time outlives the pause
    await sleep.resume_sleep(CHILD)
    [timer] = await timers.get_active_timers()
    assert (timer["state"], timer["start_time"], timer["paused_at"]) == ("running", start, None)


async def test_breastfeeding_start_survives_side_changes_and_pauses(db):
    """The library restarts the timer's own start time on each of these."""
    start = _minutes_ago(10)
    await feeding.start_breastfeeding(CHILD, "left", start_time=start)
    for change, state, side in (
        (feeding.switch_feeding_side, "running", "right"),
        (feeding.pause_feeding, "paused", "right"),
        (feeding.resume_feeding, "running", "right"),
    ):
        await change(CHILD)
        [timer] = await timers.get_active_timers()
        assert timer["start_time"] == start
        assert (timer["state"], timer["side"]) == (state, side)
        assert (timer["left_duration_minutes"], timer["right_duration_minutes"]) == (10, 0)


async def test_start_time_is_not_recorded(db):
    db.collection("sleep").document(CHILD).set({"timer": {"active": True, "timerStartTime": None}})

    [timer] = await timers.get_active_timers()
    assert timer["start_time"] is None
    with pytest.raises(ValueError, match="already running .* an unknown time"):
        await sleep.start_sleep(CHILD)


async def test_unreadable_children_are_not_reported_as_no_timers(api):
    api.get_children.return_value = []
    with pytest.raises(Exception, match="No children were found"):
        await timers.get_active_timers()


SLEEP_TIMER = (sleep.start_sleep, sleep.cancel_sleep, {"timer_type": "sleep", "paused_at": None})
FEEDING_TIMER = (
    partial(feeding.start_breastfeeding, side="left"), feeding.cancel_feeding,
    {"timer_type": "breastfeeding", "side": "left", "left_duration_minutes": 10, "right_duration_minutes": 0},
)


@pytest.mark.parametrize("start, cancel, details", [SLEEP_TIMER, FEEDING_TIMER])
async def test_refused_start_and_cancel_show_the_start_time(db, start, cancel, details):
    start_time = _minutes_ago(10)
    await start(CHILD, start_time=start_time)

    with pytest.raises(ValueError) as error:
        await start(CHILD)
    assert start_time in str(error.value)

    result = await cancel(CHILD)
    assert result["success"] is True
    assert result.items() >= {"start_time": start_time, "state": "running", **details}.items()


@pytest.mark.parametrize("cancel", [sleep.cancel_sleep, feeding.cancel_feeding])
async def test_cancel_without_a_timer_fails(db, cancel):
    with pytest.raises(ValueError, match="No .* timer is running or paused"):
        await cancel(CHILD)
