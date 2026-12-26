"""Diaper tracking tools for Huckleberry MCP server."""

import time
import uuid
from typing import Any, Dict, List, Optional
from datetime import datetime, timezone, timedelta
from ..auth import get_authenticated_api
from .children import validate_child_uid
from ..utils import (
    get_intervals,
    iso_datetime_to_timestamp,
    iso_to_timestamp,
    timestamp_to_local_iso,
    update_last_event,
)


def _validate_details(
    pee_amount: Optional[str],
    poo_amount: Optional[str],
    color: Optional[str],
    consistency: Optional[str]
) -> None:
    """Raise ValueError if a detail that diaper and potty events share is invalid."""
    amounts = ["little", "medium", "big"]
    for name, value, valid in [
        ("pee_amount", pee_amount, amounts),
        ("poo_amount", poo_amount, amounts),
        ("color", color, ["yellow", "brown", "black", "green", "red", "gray"]),
        ("consistency", consistency,
         ["solid", "loose", "runny", "mucousy", "hard", "pebbles", "diarrhea"]),
    ]:
        if value and value not in valid:
            raise ValueError(f"Invalid {name} '{value}'. Must be one of: {', '.join(valid)}")


def _build_details(
    pee_amount: Optional[str],
    poo_amount: Optional[str],
    color: Optional[str],
    consistency: Optional[str]
) -> Dict[str, Any]:
    """Build the interval fields that diaper and potty events share, leaving out unset ones."""
    amount_map = {"little": 0.0, "medium": 50.0, "big": 100.0}
    details: Dict[str, Any] = {}
    quantity = {}
    if pee_amount:
        quantity["pee"] = amount_map[pee_amount]
    if poo_amount:
        quantity["poo"] = amount_map[poo_amount]
    if quantity:
        details["quantity"] = quantity
    if color:
        details["color"] = color
    if consistency:
        details["consistency"] = consistency
    return details


async def log_diaper(
    child_uid: str,
    mode: str = "both",
    pee_amount: Optional[str] = None,
    poo_amount: Optional[str] = None,
    color: Optional[str] = None,
    consistency: Optional[str] = None,
    diaper_rash: bool = False,
    notes: Optional[str] = None,
    timestamp: Optional[str] = None
) -> Dict[str, Any]:
    """
    Log a diaper change.

    Args:
        child_uid: The child's unique identifier (from list_children)
        mode: Diaper mode - "pee", "poo", "both", or "dry"
        pee_amount: Pee amount - "little", "medium", or "big" (optional)
        poo_amount: Poo amount - "little", "medium", or "big" (optional)
        color: Color of poo - "yellow", "brown", "black", "green", "red", or "gray" (optional)
        consistency: Consistency of poo - "solid", "loose", "runny", "mucousy", "hard", "pebbles", or "diarrhea" (optional)
        diaper_rash: Whether baby has diaper rash (default False)
        notes: Optional notes about this diaper change
        timestamp: Optional timestamp in ISO format for retroactive logging. If not provided, uses current time.

    Returns:
        Dict with keys:
        - success (bool): True if diaper change was logged
        - message (str): Human-readable confirmation
        - mode (str): The logged mode ("pee", "poo", "both", or "dry")
        - color (str | None): Color if provided, None otherwise
        - consistency (str | None): Consistency if provided, None otherwise
        - timestamp (str): Logged time in local ISO format

    Raises:
        ValueError: If mode, color, consistency, or amount values are invalid
        Exception: When API fails
    """
    try:
        await validate_child_uid(child_uid)

        valid_modes = ["pee", "poo", "both", "dry"]
        if mode not in valid_modes:
            raise ValueError(
                f"Invalid mode '{mode}'. Must be one of: {', '.join(valid_modes)}"
            )
        _validate_details(pee_amount, poo_amount, color, consistency)

        api = await get_authenticated_api()

        # Determine timestamp to use
        if timestamp:
            user_timezone = api._timezone
            change_time = iso_datetime_to_timestamp(timestamp, user_timezone)
        else:
            change_time = time.time()

        # Access Firestore client directly for custom timestamp support
        client = api._get_firestore_client()
        diaper_ref = client.collection("diaper").document(child_uid)

        # Create interval ID (timestamp in ms + random suffix)
        interval_timestamp_ms = int(change_time * 1000)
        interval_id = f"{interval_timestamp_ms}-{uuid.uuid4().hex[:20]}"

        # Build interval data (matching app behavior)
        interval_data = {
            "start": change_time,
            "lastUpdated": change_time,
            "mode": mode,
            "offset": api._get_timezone_offset_minutes(),
        }

        interval_data.update(_build_details(pee_amount, poo_amount, color, consistency))
        if diaper_rash:
            interval_data["diaperRash"] = True
        if notes:
            interval_data["notes"] = notes

        # Create interval document in subcollection
        diaper_ref.collection("intervals").document(interval_id).set(interval_data)

        # Update prefs.lastDiaper
        last_diaper_data = {
            "start": change_time,
            "mode": mode,
            "offset": api._get_timezone_offset_minutes(),
        }
        diaper_ref.update({
            "prefs.lastDiaper": last_diaper_data,
            "prefs.timestamp": {"seconds": change_time},
            "prefs.local_timestamp": change_time,
        })

        message_parts = [f"Logged diaper change ({mode})"]
        if color:
            message_parts.append(f"color: {color}")
        if consistency:
            message_parts.append(f"consistency: {consistency}")

        # Get user's timezone for response
        user_timezone = api._timezone

        return {
            "success": True,
            "message": f"{', '.join(message_parts)} for child {child_uid}",
            "mode": mode,
            "color": color,
            "consistency": consistency,
            "timestamp": timestamp_to_local_iso(change_time, user_timezone)
        }

    except ValueError as e:
        raise
    except Exception as e:
        raise Exception(f"Failed to log diaper change: {str(e)}")


async def log_potty(
    child_uid: str,
    result: str,
    mode: Optional[str] = None,
    pee_amount: Optional[str] = None,
    poo_amount: Optional[str] = None,
    color: Optional[str] = None,
    consistency: Optional[str] = None,
    notes: Optional[str] = None,
    timestamp: Optional[str] = None
) -> Dict[str, Any]:
    """
    Log a potty (toilet training) event. Use log_diaper for diaper changes.

    Args:
        child_uid: The child's unique identifier (from list_children)
        result: What happened - "wentPotty", "satButDry", or "accident"
        mode: What came out - "pee", "poo", or "both". Required for "wentPotty" and "accident".
              Leave out for "satButDry".
        pee_amount: Pee amount - "little", "medium", or "big" (optional)
        poo_amount: Poo amount - "little", "medium", or "big" (optional)
        color: Color of poo - "yellow", "brown", "black", "green", "red", or "gray" (optional)
        consistency: Consistency of poo - "solid", "loose", "runny", "mucousy", "hard", "pebbles", or "diarrhea" (optional)
        notes: Optional notes about this potty event
        timestamp: Optional timestamp in ISO format for retroactive logging. If not provided, uses current time.

    Returns:
        Dict with keys:
        - success (bool): True if the potty event was logged
        - message (str): Human-readable confirmation
        - result (str): The logged result
        - mode (str): The logged mode ("pee", "poo", "both", or "dry" for "satButDry")
        - color (str | None): Color if provided, None otherwise
        - consistency (str | None): Consistency if provided, None otherwise
        - timestamp (str): Logged time in local ISO format
        - interval_id (str): Unique identifier for this potty record

    Raises:
        ValueError: If result, mode, color, consistency, or amount values are invalid
        Exception: When API fails
    """
    try:
        await validate_child_uid(child_uid)

        valid_results = ["wentPotty", "satButDry", "accident"]
        if result not in valid_results:
            raise ValueError(
                f"Invalid result '{result}'. Must be one of: {', '.join(valid_results)}"
            )
        if result == "satButDry":
            if mode not in (None, "dry") or pee_amount or poo_amount or color or consistency:
                raise ValueError("A 'satButDry' event can't have a mode, amounts, color, or consistency")
            mode = "dry"
        elif mode not in ("pee", "poo", "both"):
            raise ValueError(f"Invalid mode '{mode}' for '{result}'. Must be one of: pee, poo, both")
        _validate_details(pee_amount, poo_amount, color, consistency)

        api = await get_authenticated_api()
        user_timezone = api._timezone
        current_time = time.time()
        potty_time = iso_datetime_to_timestamp(timestamp, user_timezone) if timestamp else current_time
        offset = api._get_timezone_offset_minutes()

        # Potty events live with the diaper changes, marked by isPotty (schema from huckleberry-api 0.2).
        interval_data = {
            "start": potty_time,
            "lastUpdated": current_time,
            "mode": mode,
            "offset": offset,
            "isPotty": True,
            "howItHappened": result,
            **_build_details(pee_amount, poo_amount, color, consistency),
        }
        if notes:
            interval_data["notes"] = notes

        diaper_ref = api._get_firestore_client().collection("diaper").document(child_uid)
        interval_id = f"{int(potty_time * 1000)}-{uuid.uuid4().hex[:20]}"
        diaper_ref.collection("intervals").document(interval_id).set(interval_data)
        update_last_event(
            diaper_ref, "lastPotty", {"start": potty_time, "mode": mode, "offset": offset}, current_time
        )

        return {
            "success": True,
            "message": f"Logged potty event ({result}, {mode}) for child {child_uid}",
            "result": result,
            "mode": mode,
            "color": color,
            "consistency": consistency,
            "timestamp": timestamp_to_local_iso(potty_time, user_timezone),
            "interval_id": interval_id
        }

    except ValueError:
        raise
    except Exception as e:
        raise Exception(f"Failed to log potty event: {str(e)}")


async def get_diaper_history(
    child_uid: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None
) -> List[Dict[str, Any]]:
    """
    Get diaper change and potty event history for a child.

    Args:
        child_uid: The child's unique identifier (from list_children)
        start_date: Start date in ISO format (YYYY-MM-DD), defaults to 7 days ago
        end_date: End date in ISO format (YYYY-MM-DD), defaults to today

    Returns:
        List of dicts, each containing:
        - timestamp (str): Event time in local ISO format
        - mode (str): What came out ("pee", "poo", "both", or "dry")
        - is_potty (bool): True for a potty event, False for a diaper change
        - result (str | None): Potty result ("wentPotty", "satButDry", or "accident"), None for a diaper change
        - color (str | None): Poo color if recorded, None otherwise
        - consistency (str | None): Poo consistency if recorded, None otherwise
        - notes (str | None): Notes if recorded, None otherwise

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

        diaper_ref = api._get_firestore_client().collection("diaper").document(child_uid)
        intervals = get_intervals(diaper_ref, start_timestamp, end_timestamp)

        result = []
        for interval in intervals:
            # Convert timestamp to ISO format in user's timezone
            timestamp = timestamp_to_local_iso(interval["start"], user_timezone)

            result.append({
                "timestamp": timestamp,
                "mode": interval.get("mode"),
                "is_potty": bool(interval.get("isPotty")),
                "result": interval.get("howItHappened"),
                "color": interval.get("color"),
                "consistency": interval.get("consistency"),
                "notes": interval.get("notes"),
            })

        return result

    except Exception as e:
        raise Exception(f"Failed to get diaper history: {str(e)}")


def register_diaper_tools(mcp):
    """Register diaper tracking tools with FastMCP instance."""
    mcp.tool()(log_diaper)
    mcp.tool()(log_potty)
    mcp.tool()(get_diaper_history)
