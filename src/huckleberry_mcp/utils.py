"""Shared utility functions for Huckleberry MCP server."""

import time
from datetime import datetime, timezone

from google.cloud import firestore


def iso_to_timestamp(iso_date: str, user_timezone=None) -> int:
    """Convert ISO date string (YYYY-MM-DD) to Unix timestamp.

    Args:
        iso_date: Date string in YYYY-MM-DD format
        user_timezone: ZoneInfo object. If provided, interprets date as midnight in this timezone.
                      Otherwise defaults to UTC.

    Returns:
        Unix timestamp in seconds
    """
    dt = datetime.fromisoformat(iso_date)

    # Apply timezone (user's local or UTC)
    if user_timezone is not None:
        dt = dt.replace(tzinfo=user_timezone)
    else:
        dt = dt.replace(tzinfo=timezone.utc)

    return int(dt.timestamp())


def iso_datetime_to_timestamp(iso_datetime: str, user_timezone=None) -> int:
    """Convert ISO datetime string to Unix timestamp (seconds).

    Args:
        iso_datetime: ISO datetime string (e.g., "2026-01-25T08:15:00" or "2026-01-25T08:15:00Z")
        user_timezone: ZoneInfo object representing user's timezone. If provided and iso_datetime
                       has no timezone, interprets the datetime as being in this timezone.

    Returns:
        Unix timestamp in seconds
    """
    dt = datetime.fromisoformat(iso_datetime.replace('Z', '+00:00'))

    # If no timezone specified in the input string, use user's configured timezone
    if dt.tzinfo is None:
        if user_timezone is not None:
            # Interpret as user's local time
            dt = dt.replace(tzinfo=user_timezone)
        else:
            # Fallback to UTC if no user timezone provided
            dt = dt.replace(tzinfo=timezone.utc)

    return int(dt.timestamp())


def timer_start_to_timestamp(start_time: str, user_timezone=None) -> int:
    """Convert the ISO start time of a running timer to a Unix timestamp. It can't be in the future.

    Args:
        start_time: ISO datetime string, read like in `iso_datetime_to_timestamp`
        user_timezone: ZoneInfo object representing user's timezone

    Returns:
        Unix timestamp in seconds

    Raises:
        ValueError: If start_time is invalid or in the future
    """
    timestamp = iso_datetime_to_timestamp(start_time, user_timezone)
    if timestamp > time.time():
        raise ValueError(f"start_time {timestamp_to_local_iso(timestamp, user_timezone)} is in the future")
    return timestamp


def check_no_active_timer(doc_ref, label: str) -> None:
    """Refuse to start a timer while one is running or paused. The library would replace it without warning.

    Args:
        doc_ref: The child's Firestore document in "sleep" or "feed"
        label: What the timer tracks, for the error message

    Raises:
        ValueError: If a timer is active
    """
    timer = (doc_ref.get().to_dict() or {}).get("timer") or {}
    if timer.get("active"):
        state = "paused" if timer.get("paused") else "running"
        raise ValueError(f"A {label} timer is already {state} for this child. Complete or cancel it first")


def timestamp_to_local_iso(timestamp: float, user_timezone=None) -> str:
    """Convert Unix timestamp to ISO string in user's local timezone.

    Args:
        timestamp: Unix timestamp in seconds
        user_timezone: ZoneInfo object representing user's timezone. If provided,
                       the returned ISO string will be in this timezone.

    Returns:
        ISO datetime string in user's local timezone (or UTC if no timezone provided)
    """
    dt = datetime.fromtimestamp(timestamp, tz=timezone.utc)
    if user_timezone:
        dt = dt.astimezone(user_timezone)
    return dt.isoformat()


def update_last_event(doc_ref, field: str, event: dict, updated_at: float) -> None:
    """Record an event as the child's latest of its kind, which the app shows on its home screen.

    Does nothing if a later event is already recorded, so logging a past event doesn't hide it.

    Args:
        doc_ref: Firestore document that holds the child's `prefs`
        field: Name of the summary in `prefs`, such as "lastPotty"
        event: Summary to store. Its `start` is the event's Unix timestamp
        updated_at: Unix timestamp of this change
    """
    prefs = (doc_ref.get().to_dict() or {}).get("prefs") or {}
    last_start = (prefs.get(field) or {}).get("start")
    if last_start is not None and last_start > event["start"]:
        return

    # Merging by field path replaces the old summary whole, and creates the document if it's missing.
    doc_ref.set(
        {"prefs": {field: event, "timestamp": {"seconds": updated_at}, "local_timestamp": updated_at}},
        merge=[f"prefs.{field}", "prefs.timestamp", "prefs.local_timestamp"],
    )


def get_intervals(
    doc_ref, start_timestamp: float, end_timestamp: float, subcollection: str = "intervals"
) -> list[dict]:
    """Read a child's logged events in a date range, with every field that Huckleberry stores.

    Replaces the history methods of huckleberry-api 0.1.x, which drop the entry ids and the potty and solid
    food fields, and return an incomplete list instead of failing when a query fails.

    Args:
        doc_ref: The child's Firestore document in "sleep", "feed", "diaper" or "health"
        start_timestamp: Start of the range (Unix timestamp), inclusive
        end_timestamp: End of the range (Unix timestamp), exclusive
        subcollection: Where the events are. "data" for "health", "intervals" for the others

    Returns:
        Stored events by start time, each with an added `interval_id` and `is_multi_entry` flag
    """
    intervals_ref = doc_ref.collection(subcollection)
    events = []

    single_docs = (
        intervals_ref.where(filter=firestore.FieldFilter("start", ">=", start_timestamp))
        .where(filter=firestore.FieldFilter("start", "<", end_timestamp))
        .order_by("start")
        .stream()
    )
    for doc in single_docs:
        data = doc.to_dict() or {}
        if data and not data.get("multi"):
            events.append({**data, "interval_id": doc.id, "is_multi_entry": False})

    # Some events are batched into one document, which can't be queried by date.
    for doc in intervals_ref.where(filter=firestore.FieldFilter("multi", "==", True)).stream():
        entries = (doc.to_dict() or {}).get("data")
        if not isinstance(entries, dict):
            continue
        for interval_id, entry in entries.items():
            if isinstance(entry, dict) and "start" in entry and start_timestamp <= entry["start"] < end_timestamp:
                events.append({**entry, "interval_id": interval_id, "is_multi_entry": True})

    return sorted(events, key=lambda event: event["start"])
