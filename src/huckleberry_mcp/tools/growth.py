"""Growth tracking tools for Huckleberry MCP server."""

import time
import uuid
from typing import Any, Dict, List, Optional
from datetime import datetime, timezone, timedelta
from ..auth import get_authenticated_api
from .children import validate_child_uid
from ..entries import EntryKind, find_entry, save_entry
from ..utils import get_intervals, iso_to_timestamp, iso_datetime_to_timestamp, timestamp_to_local_iso

STORED_UNITS = {
    "metric": {"weight": "kg", "height": "cm", "head": "hcm"},
    "imperial": {"weight": "lbs", "height": "in", "head": "hin"},
}

GROWTH = EntryKind(
    label="growth",
    collection="health",
    subcollection="data",  # Shared with medication and temperature entries
    matches=lambda entry: entry.get("mode") == "growth",
    summarize=lambda entry: {
        "lastGrowthEntry": {
            field: value for field, value in entry.items() if field not in ("interval_id", "is_multi_entry")
        }
    },
)


async def log_growth(
    child_uid: str,
    weight: Optional[float] = None,
    height: Optional[float] = None,
    head: Optional[float] = None,
    units: str = "imperial",
    timestamp: Optional[str] = None
) -> Dict[str, Any]:
    """
    Log growth measurements.

    At least one measurement (weight, height, or head) must be provided.

    Args:
        child_uid: The child's unique identifier (from list_children)
        weight: Weight measurement (lbs if imperial, kg if metric) (optional)
        height: Height measurement (inches if imperial, cm if metric) (optional)
        head: Head circumference (inches if imperial, cm if metric) (optional)
        units: Measurement system - "imperial" or "metric" (default "imperial")
        timestamp: Optional timestamp in ISO format for retroactive logging. If not provided, uses current time.

    Returns:
        Dict with keys:
        - success (bool): True if measurements were logged
        - message (str): Human-readable confirmation with recorded values
        - weight (float | None): Logged weight value, None if not provided
        - height (float | None): Logged height value, None if not provided
        - head (float | None): Logged head circumference, None if not provided
        - units (str): Measurement system used ("imperial" or "metric")
        - timestamp (str): Logged time in local ISO format
        - interval_id (str): Unique identifier for this growth record

    Raises:
        ValueError: If units is invalid or no measurements provided
        Exception: When API fails
    """
    try:
        await validate_child_uid(child_uid)

        if units not in ["imperial", "metric"]:
            raise ValueError(
                f"Invalid units '{units}'. Must be 'imperial' or 'metric'."
            )

        if not any([weight, height, head]):
            raise ValueError(
                "At least one measurement (weight, height, or head) must be provided."
            )

        api = await get_authenticated_api()

        # Determine timestamp to use
        if timestamp:
            user_timezone = api._timezone
            measurement_time = iso_datetime_to_timestamp(timestamp, user_timezone)
        else:
            measurement_time = time.time()

        # Access Firestore client directly for custom timestamp support
        client = api._get_firestore_client()
        health_ref = client.collection("health").document(child_uid)

        # Create interval ID (timestamp in ms + random suffix)
        interval_timestamp_ms = int(measurement_time * 1000)
        interval_id = f"{interval_timestamp_ms}-{uuid.uuid4().hex[:20]}"

        # Build growth entry matching Huckleberry app structure
        growth_entry = {
            "_id": interval_id,
            "type": "health",
            "mode": "growth",
            "start": measurement_time,
            "lastUpdated": measurement_time,
            "offset": api._get_timezone_offset_minutes(),
            "isNight": False,
            "multientry_key": None,
        }

        # Add measurements with proper unit fields
        for name, value in [("weight", weight), ("height", height), ("head", head)]:
            if value is not None:
                growth_entry[name] = float(value)
                growth_entry[f"{name}Units"] = STORED_UNITS[units][name]

        # Create interval document in health/{child_uid}/data subcollection
        health_data_ref = health_ref.collection("data").document(interval_id)
        health_data_ref.set(growth_entry)

        # Update prefs.lastGrowthEntry and timestamps
        health_ref.update({
            "prefs.lastGrowthEntry": growth_entry,
            "prefs.timestamp": {"seconds": measurement_time},
            "prefs.local_timestamp": measurement_time,
        })

        measurements = []
        if weight is not None:
            unit = "lbs" if units == "imperial" else "kg"
            measurements.append(f"weight: {weight}{unit}")
        if height is not None:
            unit = "in" if units == "imperial" else "cm"
            measurements.append(f"height: {height}{unit}")
        if head is not None:
            unit = "in" if units == "imperial" else "cm"
            measurements.append(f"head: {head}{unit}")

        # Get user's timezone for response
        user_timezone = api._timezone

        return {
            "success": True,
            "message": f"Logged growth measurements ({', '.join(measurements)}) for child {child_uid}",
            "weight": weight,
            "height": height,
            "head": head,
            "units": units,
            "timestamp": timestamp_to_local_iso(measurement_time, user_timezone),
            "interval_id": interval_id
        }

    except ValueError as e:
        raise
    except Exception as e:
        raise Exception(f"Failed to log growth measurements: {str(e)}")


def _units_of(entry: Dict[str, Any], measurement: str) -> str:
    """Measurement system that an entry uses for a measurement or, if it lacks that one, for the others."""
    for name in (measurement, "weight", "height", "head"):
        stored = entry.get(f"{name}Units")
        if stored:
            return "metric" if stored == STORED_UNITS["metric"][name] else "imperial"
    return "imperial"


async def update_growth(
    child_uid: str,
    interval_id: str,
    weight: Optional[float] = None,
    height: Optional[float] = None,
    head: Optional[float] = None,
    units: Optional[str] = None,
    timestamp: Optional[str] = None
) -> Dict[str, Any]:
    """
    Correct growth measurements that were already logged. Values that are left out stay as they are.

    Args:
        child_uid: The child's unique identifier (from list_children)
        interval_id: The entry to change (from get_growth_history, or returned when it was logged)
        weight: New weight (lbs if imperial, kg if metric) (optional)
        height: New height (inches if imperial, cm if metric) (optional)
        head: New head circumference (inches if imperial, cm if metric) (optional)
        units: Measurement system of the new values - "imperial" or "metric". Defaults to the system
               that the entry already uses.
        timestamp: New time in ISO format (optional)

    Returns:
        Dict with keys, all showing the entry after the change:
        - success (bool): True if the entry was changed
        - message (str): Human-readable confirmation
        - weight, height, head (float | None): Measurements, None if not recorded
        - weight_units, height_units, head_units (str | None): Units of each measurement
        - timestamp (str): Measurement time in local ISO format
        - interval_id (str): Unique identifier for this growth record

    Raises:
        ValueError: If the entry isn't found, nothing is changed, or a value is invalid
        Exception: When API fails
    """
    try:
        await validate_child_uid(child_uid)

        measurements = {
            name: value for name, value in [("weight", weight), ("height", height), ("head", head)]
            if value is not None
        }
        if any(value <= 0 for value in measurements.values()):
            raise ValueError("Measurements must be positive numbers")
        if units is not None and units not in STORED_UNITS:
            raise ValueError(f"Invalid units '{units}'. Must be 'imperial' or 'metric'.")
        if units is not None and not measurements:
            raise ValueError("To change the units, pass the measurements in the new units too")

        api = await get_authenticated_api()
        user_timezone = api._timezone
        entry = find_entry(api, child_uid, GROWTH, interval_id)

        changes: Dict[str, Any] = {}
        for name, value in measurements.items():
            changes[name] = float(value)
            changes[f"{name}Units"] = STORED_UNITS[units or _units_of(entry.data, name)][name]
        if timestamp is not None:
            changes["start"] = iso_datetime_to_timestamp(timestamp, user_timezone)

        updated = save_entry(api, child_uid, GROWTH, entry, changes)

        return {
            "success": True,
            "message": f"Growth measurements updated for child {child_uid}",
            "weight": updated.get("weight"),
            "height": updated.get("height"),
            "head": updated.get("head"),
            "weight_units": updated.get("weightUnits"),
            "height_units": updated.get("heightUnits"),
            "head_units": updated.get("headUnits"),
            "timestamp": timestamp_to_local_iso(updated["start"], user_timezone),
            "interval_id": interval_id
        }

    except ValueError:
        raise
    except Exception as e:
        raise Exception(f"Failed to update growth measurements: {str(e)}")


async def get_latest_growth(child_uid: str) -> Dict[str, Any]:
    """
    Get the latest growth measurements for a child.

    Args:
        child_uid: The child's unique identifier (from list_children)

    Returns:
        Dict with keys (when measurements exist):
        - weight (float | None): Latest weight value
        - height (float | None): Latest height value
        - head (float | None): Latest head circumference
        - weight_units (str | None): Units for weight ("lbs" or "kg")
        - height_units (str | None): Units for height ("in" or "cm")
        - head_units (str | None): Units for head circumference
        - timestamp (str | None): Measurement time in local ISO format

        OR when no measurements exist:
        - message (str): "No growth measurements found for this child"

    Raises:
        Exception: When API fails
    """
    try:
        await validate_child_uid(child_uid)
        api = await get_authenticated_api()

        growth_data = api.get_growth_data(child_uid)

        if not growth_data.get("weight") and not growth_data.get("height") and not growth_data.get("head"):
            return {
                "message": "No growth measurements found for this child"
            }

        # Convert timestamp to user's timezone if available
        timestamp_sec = growth_data.get("timestamp_sec")
        timestamp_str = None
        if timestamp_sec:
            timestamp_str = timestamp_to_local_iso(timestamp_sec, api._timezone)

        return {
            "weight": growth_data.get("weight"),
            "height": growth_data.get("height"),
            "head": growth_data.get("head"),
            "weight_units": growth_data.get("weight_units"),
            "height_units": growth_data.get("height_units"),
            "head_units": growth_data.get("head_units"),
            "timestamp": timestamp_str,
        }

    except Exception as e:
        raise Exception(f"Failed to get latest growth measurements: {str(e)}")


async def get_growth_history(
    child_uid: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None
) -> List[Dict[str, Any]]:
    """
    Get growth measurement history for a child.

    Args:
        child_uid: The child's unique identifier (from list_children)
        start_date: Start date in ISO format (YYYY-MM-DD), defaults to 30 days ago
        end_date: End date in ISO format (YYYY-MM-DD), defaults to today

    Returns:
        List of dicts, each containing:
        - timestamp (str): Measurement time in local ISO format
        - weight (float | None): Weight value if recorded, None otherwise
        - height (float | None): Height value if recorded, None otherwise
        - head (float | None): Head circumference if recorded, None otherwise
        - weight_units, height_units, head_units (str | None): Units of each measurement
        - interval_id (str): Unique identifier for this growth record, for update_growth

    Raises:
        Exception: When API fails
    """
    try:
        await validate_child_uid(child_uid)
        api = await get_authenticated_api()

        # Get user's timezone for proper date interpretation
        user_timezone = api._timezone

        # Default to last 30 days if no dates provided
        if not start_date:
            start_timestamp = int((datetime.now(timezone.utc) - timedelta(days=30)).timestamp())
        else:
            start_timestamp = iso_to_timestamp(start_date, user_timezone)

        if not end_date:
            end_timestamp = int(datetime.now(timezone.utc).timestamp())
        else:
            end_timestamp = iso_to_timestamp(end_date, user_timezone)

        health_ref = api._get_firestore_client().collection("health").document(child_uid)
        entries = get_intervals(health_ref, start_timestamp, end_timestamp, GROWTH.subcollection)

        result = []
        for entry in entries:
            if not GROWTH.matches(entry):
                continue

            # Convert timestamp to ISO format in user's timezone
            timestamp = timestamp_to_local_iso(entry["start"], user_timezone)

            result.append({
                "timestamp": timestamp,
                "weight": entry.get("weight"),
                "height": entry.get("height"),
                "head": entry.get("head"),
                "weight_units": entry.get("weightUnits"),
                "height_units": entry.get("heightUnits"),
                "head_units": entry.get("headUnits"),
                "interval_id": entry["interval_id"],
            })

        return result

    except Exception as e:
        raise Exception(f"Failed to get growth history: {str(e)}")


def register_growth_tools(mcp):
    """Register growth tracking tools with FastMCP instance."""
    mcp.tool()(log_growth)
    mcp.tool()(update_growth)
    mcp.tool()(get_latest_growth)
    mcp.tool()(get_growth_history)
