"""Sleep tracking tools for Huckleberry MCP server.

Timer State Machine
-------------------
Sleep sessions follow this state machine: IDLE -> RUNNING <-> PAUSED -> COMPLETED/CANCELLED

Valid operations by state:
- start_sleep: IDLE -> RUNNING (fails if session already active for this child)
- pause_sleep: RUNNING -> PAUSED (fails if not running)
- resume_sleep: PAUSED -> RUNNING (fails if not paused)
- complete_sleep: RUNNING/PAUSED -> saved to history (fails if no active session)
- cancel_sleep: RUNNING/PAUSED -> discarded (fails if no active session)

Only one sleep session can be active per child at a time.
"""

import time
import uuid
from typing import Any, Dict, List, Optional
from datetime import datetime, timezone, timedelta
from ..auth import get_authenticated_api
from .children import validate_child_uid
from ..entries import EntryKind, find_entry, pick, save_entry
from ..timers import check_no_active_timer, require_active_timer
from ..utils import (
    get_intervals, iso_to_timestamp, iso_datetime_to_timestamp, timer_start_to_timestamp,
    timestamp_to_local_iso
)

SLEEP = EntryKind(
    label="sleep",
    collection="sleep",
    matches=lambda entry: "duration" in entry,
    summarize=lambda entry: {"lastSleep": pick(entry, "start", "duration", "offset")},
)


async def log_sleep(
    child_uid: str,
    start_time: str,
    end_time: Optional[str] = None,
    duration_minutes: Optional[int] = None
) -> Dict[str, Any]:
    """
    Directly log a completed sleep session without using the timer.

    Useful for retroactive logging or importing sleep data. Does not require
    an active timer session.

    Args:
        child_uid: The child's unique identifier (from list_children)
        start_time: Sleep start time in ISO format (e.g., "2026-01-30T14:30:00" or "2026-01-30T14:30:00Z")
        end_time: Sleep end time in ISO format (optional if duration_minutes provided)
        duration_minutes: Sleep duration in minutes (optional if end_time provided)

    Returns:
        Dict with keys:
        - success (bool): True if sleep was logged
        - message (str): Human-readable confirmation
        - start_time (str): Logged start time in local ISO format
        - end_time (str): Logged end time in local ISO format
        - duration_minutes (int): Total sleep duration in minutes
        - interval_id (str): Unique identifier for this sleep record

    Raises:
        ValueError: If neither end_time nor duration_minutes is provided, or if both are provided
        Exception: When API fails
    """
    try:
        await validate_child_uid(child_uid)
        api = await get_authenticated_api()

        # Validate inputs
        if end_time is None and duration_minutes is None:
            raise ValueError("Either end_time or duration_minutes must be provided")
        if end_time is not None and duration_minutes is not None:
            raise ValueError("Provide either end_time or duration_minutes, not both")

        # Get user's timezone from API for proper timestamp conversion
        user_timezone = api._timezone

        # Convert start time to timestamp (using user's timezone for naive datetimes)
        start_timestamp = iso_datetime_to_timestamp(start_time, user_timezone)

        # Calculate duration
        if duration_minutes is not None:
            duration_sec = duration_minutes * 60
            end_timestamp = start_timestamp + duration_sec
        else:
            end_timestamp = iso_datetime_to_timestamp(end_time, user_timezone)
            duration_sec = end_timestamp - start_timestamp

            if duration_sec <= 0:
                raise ValueError("end_time must be after start_time")

        # Access Firestore client directly (following library's internal pattern)
        client = api._get_firestore_client()
        sleep_ref = client.collection("sleep").document(child_uid)

        # Generate interval ID
        interval_id = uuid.uuid4().hex[:16]

        # Create interval document (matching complete_sleep structure)
        interval_data = {
            "_id": interval_id,
            "start": start_timestamp,
            "duration": duration_sec,
            "offset": api._get_timezone_offset_minutes(),
            "end_offset": api._get_timezone_offset_minutes(),
            "details": {
                "startSleepCondition": {
                    "happy": False,
                    "longTimeToFallAsleep": False,
                    "10-20_minutes": False,
                    "upset": False,
                    "under_10_minutes": False,
                },
                "sleepLocations": {
                    "car": False,
                    "nursing": False,
                    "wornOrHeld": False,
                    "stroller": False,
                    "coSleep": False,
                    "nextToCarer": False,
                    "onOwnInBed": False,
                    "bottle": False,
                    "swing": False,
                },
                "endSleepCondition": {
                    "happy": False,
                    "wokeUpChild": False,
                    "upset": False,
                },
            },
            "lastUpdated": time.time(),
        }

        # Write to intervals subcollection
        sleep_ref.collection("intervals").document(interval_id).set(interval_data)

        # Update prefs.lastSleep (matching complete_sleep behavior)
        current_time = time.time()
        last_sleep_data = {
            "start": start_timestamp,
            "duration": duration_sec,
            "offset": api._get_timezone_offset_minutes(),
        }

        sleep_ref.update({
            "prefs.lastSleep": last_sleep_data,
            "prefs.timestamp": {"seconds": current_time},
            "prefs.local_timestamp": current_time,
        })

        return {
            "success": True,
            "message": f"Sleep logged for child {child_uid}",
            "start_time": timestamp_to_local_iso(start_timestamp, user_timezone),
            "end_time": timestamp_to_local_iso(end_timestamp, user_timezone),
            "duration_minutes": duration_sec // 60,
            "interval_id": interval_id
        }

    except ValueError as e:
        raise
    except Exception as e:
        raise Exception(f"Failed to log sleep: {str(e)}")


async def update_sleep(
    child_uid: str,
    interval_id: str,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
    duration_minutes: Optional[int] = None
) -> Dict[str, Any]:
    """
    Correct a sleep session that was already logged. Values that are left out stay as they are.

    Changing only start_time keeps the end time, so the duration changes. To move the whole session,
    pass its end_time or duration_minutes too.

    Args:
        child_uid: The child's unique identifier (from list_children)
        interval_id: The entry to change (from get_sleep_history, or returned when it was logged)
        start_time: New start time in ISO format (optional)
        end_time: New end time in ISO format (optional). Can't be combined with duration_minutes.
        duration_minutes: New duration in minutes, counted from the start time (optional)

    Returns:
        Dict with keys, all showing the entry after the change:
        - success (bool): True if the entry was changed
        - message (str): Human-readable confirmation
        - start_time (str): Start time in local ISO format
        - end_time (str): End time in local ISO format
        - duration_minutes (int): Total sleep duration in minutes
        - interval_id (str): Unique identifier for this sleep record

    Raises:
        ValueError: If the entry isn't found, nothing is changed, both end_time and duration_minutes are
            given, or the end isn't after the start
        Exception: When API fails
    """
    try:
        await validate_child_uid(child_uid)
        if end_time is not None and duration_minutes is not None:
            raise ValueError("Provide either end_time or duration_minutes, not both")

        api = await get_authenticated_api()
        user_timezone = api._timezone
        entry = find_entry(api, child_uid, SLEEP, interval_id)

        if start_time is None and end_time is None and duration_minutes is None:
            raise ValueError("Provide at least one value to change")
        start = entry.data["start"]
        end = start + entry.data["duration"]
        if start_time is not None:
            start = iso_datetime_to_timestamp(start_time, user_timezone)
        if end_time is not None:
            end = iso_datetime_to_timestamp(end_time, user_timezone)
        elif duration_minutes is not None:
            end = start + duration_minutes * 60
        if end <= start:
            raise ValueError("The sleep must end after it starts. To move a whole session, pass its end_time too")

        updated = save_entry(api, child_uid, SLEEP, entry, {"start": start, "duration": end - start})

        return {
            "success": True,
            "message": f"Sleep updated for child {child_uid}",
            "start_time": timestamp_to_local_iso(updated["start"], user_timezone),
            "end_time": timestamp_to_local_iso(updated["start"] + updated["duration"], user_timezone),
            "duration_minutes": int(updated["duration"] // 60),
            "interval_id": interval_id
        }

    except ValueError:
        raise
    except Exception as e:
        raise Exception(f"Failed to update sleep: {str(e)}")


async def start_sleep(child_uid: str, start_time: Optional[str] = None) -> Dict[str, Any]:
    """
    Begin a sleep tracking session.

    Starts the sleep timer for the specified child. Only one sleep session
    can be active per child at a time.

    Args:
        child_uid: The child's unique identifier (from list_children)
        start_time: When the sleep began, in ISO format (e.g., "2026-01-30T14:30:00"), if it already began.
                    Can't be in the future. Defaults to current time if not provided.

    Returns:
        Dict with keys:
        - success (bool): True if session started
        - message (str): Human-readable confirmation
        - timestamp (str): Session start time in local ISO format

    Raises:
        ValueError: If child_uid is invalid, start_time is invalid or in the future, or a sleep session is
            already active (running or paused) for this child
        Exception: When API fails
    """
    try:
        await validate_child_uid(child_uid)
        api = await get_authenticated_api()

        start = time.time() if start_time is None else timer_start_to_timestamp(start_time, api._timezone)

        check_no_active_timer(api, child_uid, "sleep")

        # Start sleep timer
        api.start_sleep(child_uid)
        if start_time is not None:
            # The library always starts at the current time. Sleep timers store milliseconds.
            sleep_ref = api._get_firestore_client().collection("sleep").document(child_uid)
            sleep_ref.update({"timer.timerStartTime": start * 1000})

        return {
            "success": True,
            "message": f"Sleep tracking started for child {child_uid}",
            "timestamp": timestamp_to_local_iso(start, api._timezone)
        }

    except ValueError as e:
        raise
    except Exception as e:
        raise Exception(f"Failed to start sleep session: {str(e)}")


async def pause_sleep(child_uid: str) -> Dict[str, Any]:
    """
    Pause an active sleep tracking session.

    Args:
        child_uid: The child's unique identifier (from list_children)

    Returns:
        Dict with keys:
        - success (bool): True if session paused
        - message (str): Human-readable confirmation
        - timestamp (str): Pause time in local ISO format

    Raises:
        ValueError: If child_uid is invalid
        Exception: If no active (running) sleep session exists, or API fails

    Precondition:
        A sleep session must be active and running (started via start_sleep, not paused).
    """
    try:
        await validate_child_uid(child_uid)
        api = await get_authenticated_api()

        # Pause sleep timer
        api.pause_sleep(child_uid)

        return {
            "success": True,
            "message": f"Sleep tracking paused for child {child_uid}",
            "timestamp": timestamp_to_local_iso(time.time(), api._timezone)
        }

    except ValueError as e:
        raise
    except Exception as e:
        raise Exception(f"Failed to pause sleep session: {str(e)}")


async def resume_sleep(child_uid: str) -> Dict[str, Any]:
    """
    Resume a paused sleep tracking session.

    Args:
        child_uid: The child's unique identifier (from list_children)

    Returns:
        Dict with keys:
        - success (bool): True if session resumed
        - message (str): Human-readable confirmation
        - timestamp (str): Resume time in local ISO format

    Raises:
        ValueError: If child_uid is invalid
        Exception: If no paused sleep session exists, or API fails

    Precondition:
        A sleep session must be paused (via pause_sleep).
    """
    try:
        await validate_child_uid(child_uid)
        api = await get_authenticated_api()

        # Resume sleep timer
        api.resume_sleep(child_uid)

        return {
            "success": True,
            "message": f"Sleep tracking resumed for child {child_uid}",
            "timestamp": timestamp_to_local_iso(time.time(), api._timezone)
        }

    except ValueError as e:
        raise
    except Exception as e:
        raise Exception(f"Failed to resume sleep session: {str(e)}")


async def complete_sleep(child_uid: str) -> Dict[str, Any]:
    """
    Complete and save a sleep tracking session.

    Ends the active sleep session and saves it to the child's sleep history.

    Args:
        child_uid: The child's unique identifier (from list_children)

    Returns:
        Dict with keys:
        - success (bool): True if session completed and saved
        - message (str): Human-readable confirmation
        - timestamp (str): Completion time in local ISO format

    Raises:
        ValueError: If child_uid is invalid
        Exception: If no active sleep session exists (running or paused), or API fails

    Precondition:
        A sleep session must be active (running or paused).
    """
    try:
        await validate_child_uid(child_uid)
        api = await get_authenticated_api()

        # Complete sleep timer
        api.complete_sleep(child_uid)

        return {
            "success": True,
            "message": f"Sleep tracking completed and saved for child {child_uid}",
            "timestamp": timestamp_to_local_iso(time.time(), api._timezone)
        }

    except ValueError as e:
        raise
    except Exception as e:
        raise Exception(f"Failed to complete sleep session: {str(e)}")


async def cancel_sleep(child_uid: str) -> Dict[str, Any]:
    """
    Cancel and discard a sleep tracking session.

    Ends the active sleep session without saving it. The session data is discarded, so unless the user
    knows what is running, tell them first (see get_active_timers). The result describes the discarded
    session, so that it can still be logged with log_sleep.

    Args:
        child_uid: The child's unique identifier (from list_children)

    Returns:
        Dict with keys:
        - success (bool): True if session cancelled
        - message (str): Human-readable confirmation
        - timestamp (str): Cancellation time in local ISO format
        - start_time (str | None): When the cancelled session started, in local ISO format. None if it isn't recorded
        - state (str): Whether it was "running" or "paused"
        - timer_type (str): "sleep"
        - paused_at (str | None): When it was paused, None if it was running

    Raises:
        ValueError: If child_uid is invalid, or no sleep session is active (running or paused)
        Exception: When API fails

    Precondition:
        A sleep session must be active (running or paused).
    """
    try:
        await validate_child_uid(child_uid)
        api = await get_authenticated_api()

        timer = require_active_timer(api, child_uid, "sleep")

        # Cancel sleep timer
        api.cancel_sleep(child_uid)

        return {
            "success": True,
            "message": f"Sleep tracking cancelled for child {child_uid}",
            "timestamp": timestamp_to_local_iso(time.time(), api._timezone),
            **timer
        }

    except ValueError as e:
        raise
    except Exception as e:
        raise Exception(f"Failed to cancel sleep session: {str(e)}")


async def get_sleep_history(
    child_uid: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None
) -> List[Dict[str, Any]]:
    """
    Get sleep history for a child.

    Args:
        child_uid: The child's unique identifier (from list_children)
        start_date: Start date in ISO format (YYYY-MM-DD), defaults to 7 days ago
        end_date: End date in ISO format (YYYY-MM-DD), defaults to today

    Returns:
        List of dicts, each containing:
        - start_time (str): Sleep start time in local ISO format
        - end_time (str | None): Sleep end time in local ISO format, None if ongoing
        - duration_minutes (int): Total sleep duration in minutes
        - interval_id (str): Unique identifier for this sleep record, for update_sleep

    Raises:
        Exception: When API fails
    """
    try:
        await validate_child_uid(child_uid)
        api = await get_authenticated_api()

        # Get user's timezone for proper date interpretation
        user_timezone = api._timezone

        # Default to last 7 days if no dates provided
        if not start_date:
            start_timestamp = int((datetime.now(timezone.utc) - timedelta(days=7)).timestamp())
        else:
            start_timestamp = iso_to_timestamp(start_date, user_timezone)

        if not end_date:
            end_timestamp = int(datetime.now(timezone.utc).timestamp())
        else:
            end_timestamp = iso_to_timestamp(end_date, user_timezone)

        sleep_ref = api._get_firestore_client().collection("sleep").document(child_uid)
        intervals = get_intervals(sleep_ref, start_timestamp, end_timestamp)

        result = []
        for interval in intervals:
            # Convert timestamps to ISO format in user's timezone
            start_time = timestamp_to_local_iso(interval["start"], user_timezone)
            # Only the start and the duration in seconds are stored
            duration = interval.get("duration")
            end_time = (
                timestamp_to_local_iso(interval["start"] + duration, user_timezone) if duration is not None else None
            )

            result.append({
                "start_time": start_time,
                "end_time": end_time,
                "duration_minutes": (duration or 0) // 60,
                "interval_id": interval["interval_id"],
            })

        return result

    except Exception as e:
        raise Exception(f"Failed to get sleep history: {str(e)}")


def register_sleep_tools(mcp):
    """Register sleep tracking tools with FastMCP instance."""
    mcp.tool()(log_sleep)
    mcp.tool()(update_sleep)
    mcp.tool()(start_sleep)
    mcp.tool()(pause_sleep)
    mcp.tool()(resume_sleep)
    mcp.tool()(complete_sleep)
    mcp.tool()(cancel_sleep)
    mcp.tool()(get_sleep_history)
