"""Solid food meal logging for Huckleberry MCP server.

huckleberry-api 0.1.x has no solids support, so this writes to Firestore directly, following the
schema that huckleberry-api 0.2 documents (`log_solids`, `create_solids_custom_food`).
"""

import asyncio
import sys
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import requests
from pydantic import BaseModel, Field

from ..auth import get_authenticated_api
from ..entries import EntryKind, find_entry, pick, save_entry, set_or_clear
from ..utils import iso_datetime_to_timestamp, timestamp_to_local_iso, update_last_event
from .children import validate_child_uid

CURATED_FOODS_URL = (
    "https://firebasestorage.googleapis.com/v0/b/simpleintervals.appspot.com/o/"
    + quote("foods/fooddb.json", safe="")
    + "?alt=media"
)
VALID_REACTIONS = ["LOVED", "MEH", "HATED", "ALLERGIC"]

MEAL = EntryKind(
    label="meal",
    collection="feed",
    matches=lambda entry: entry.get("mode") == "solids",
    summarize=lambda entry: {
        "lastSolid": pick(entry, "mode", "start", "foods", "reactions", "notes", "offset")
    },
)

# Huckleberry's own food catalog, as {lowercase name: food id}. Kept after the first successful fetch.
_curated_foods: Optional[Dict[str, str]] = None


class MealFood(BaseModel):
    """One food in a meal."""

    name: str = Field(description='Food name, e.g. "Banana"')
    amount: Optional[str] = Field(default=None, description='Amount eaten, e.g. "2 tbsp" or "most"')


def _food_key(name: str) -> str:
    return " ".join(name.split()).casefold()


def _fetch_curated_foods(id_token: str) -> Dict[str, str]:
    response = requests.get(
        CURATED_FOODS_URL, headers={"Authorization": f"Bearer {id_token}"}, timeout=10
    )
    response.raise_for_status()
    foods = [food for food in response.json().values() if isinstance(food, dict)]

    by_name: Dict[str, str] = {}
    for food in foods:
        for alias in food.get("aka") or []:
            by_name.setdefault(_food_key(alias), food["id"])
    # A food's own name wins over another food's alias.
    for food in foods:
        by_name[_food_key(food["name"])] = food["id"]
    return by_name


async def _get_curated_foods(api) -> Dict[str, str]:
    global _curated_foods
    if _curated_foods is None:
        try:
            # On a thread, because the event loop is shared with other requests.
            _curated_foods = await asyncio.to_thread(_fetch_curated_foods, api.id_token)
        except Exception as e:
            # The meal can still be logged, with custom foods.
            print(f"Could not load the Huckleberry food catalog: {type(e).__name__}", file=sys.stderr)
            return {}
    return _curated_foods


def _get_custom_foods(types_ref) -> Dict[str, str]:
    by_name: Dict[str, str] = {}
    for doc in types_ref.collection("custom").stream():
        food = doc.to_dict() or {}
        if food.get("type") == "solids" and food.get("name") and not food.get("archived"):
            by_name[_food_key(food["name"])] = food.get("id") or doc.id
    return by_name


def _create_custom_food(types_ref, name: str) -> str:
    food_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    types_ref.set({"available_types": {"solids": True}}, merge=True)
    types_ref.collection("custom").document(food_id).set({
        "id": food_id,
        "name": name,
        "type": "solids",
        "source": "custom",
        "image": "",
        "archived": False,
        "created_at": now,
        "updated_at": now,
    })
    return food_id


def _food_names(foods: List[MealFood]) -> List[str]:
    """Tidy up the food names. Raises ValueError if there are none, or one is blank."""
    if not foods:
        raise ValueError("At least one food is required")
    names = [" ".join(food.name.split()) for food in foods]
    if not all(names):
        raise ValueError("Food names must not be blank")
    return names


def _validate_reaction(reaction: Optional[str]) -> None:
    if reaction and reaction not in VALID_REACTIONS:
        raise ValueError(
            f"Invalid reaction '{reaction}'. Must be one of: {', '.join(VALID_REACTIONS)}"
        )


async def _store_foods(
    api, types_ref, foods: List[MealFood], current: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Build a meal's `foods` field, adding unknown foods to the child's custom foods.

    Args:
        api: Authenticated HuckleberryAPI
        types_ref: The child's Firestore document in "types"
        foods: Foods in the meal
        current: The `foods` field of the meal that is being changed. Its foods are matched first
    """
    names = _food_names(foods)
    current_foods = {
        _food_key(food["created_name"]): (food["id"], food["source"]) for food in (current or {}).values()
    }

    # Resolve every name before writing, so that a rejected meal leaves nothing behind.
    custom_foods = _get_custom_foods(types_ref)
    curated_foods = await _get_curated_foods(api)
    resolved = []
    seen = set()
    for name in names:
        key = _food_key(name)
        if key in current_foods:
            food_id, source = current_foods[key]
        elif key in custom_foods:
            food_id, source = custom_foods[key], "custom"
        elif key in curated_foods:
            food_id, source = curated_foods[key], "curated"
        else:
            food_id, source = None, "custom"
        # Foods are stored by id, so a repeated food would overwrite the first one.
        if (food_id or key) in seen:
            raise ValueError(f"Food '{name}' is listed more than once")
        seen.add(food_id or key)
        resolved.append((food_id, source))

    foods_data = {}
    for food, name, (food_id, source) in zip(foods, names, resolved):
        food_id = food_id or _create_custom_food(types_ref, name)
        foods_data[food_id] = {"id": food_id, "created_name": name, "source": source}
        if food.amount:
            foods_data[food_id]["amount"] = food.amount
    return foods_data


def _describe_foods(foods_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [
        {"name": food.get("created_name"), "amount": food.get("amount"), "source": food.get("source")}
        for food in foods_data.values()
    ]


async def log_meal(
    child_uid: str,
    foods: List[MealFood],
    reaction: Optional[str] = None,
    notes: Optional[str] = None,
    timestamp: Optional[str] = None
) -> Dict[str, Any]:
    """
    Log a solid food meal.

    List each food separately, so that Huckleberry can track it. A name that matches one of the child's
    custom foods or Huckleberry's food catalog uses that food. Any other name is added to the child's
    custom foods.

    Args:
        child_uid: The child's unique identifier (from list_children)
        foods: Foods in the meal, each with a name and an optional amount
               (e.g., [{"name": "Banana", "amount": "half"}, {"name": "Oatmeal"}])
        reaction: Reaction to the meal - "LOVED", "MEH", "HATED", or "ALLERGIC" (optional)
        notes: Optional notes about this meal
        timestamp: When the meal occurred in ISO format (e.g., "2026-01-30T12:00:00").
                   Defaults to current time if not provided.

    Returns:
        Dict with keys:
        - success (bool): True if the meal was logged
        - message (str): Human-readable confirmation
        - foods (list): Logged foods, each with name, amount, and source ("curated" or "custom")
        - reaction (str | None): Reaction if provided, None otherwise
        - timestamp (str): Logged meal time in local ISO format
        - interval_id (str): Unique identifier for this meal record

    Raises:
        ValueError: If foods is empty, has a blank or repeated name, or reaction is invalid
        Exception: When API fails
    """
    try:
        await validate_child_uid(child_uid)

        names = _food_names(foods)
        _validate_reaction(reaction)

        api = await get_authenticated_api()
        user_timezone = api._timezone
        current_time = time.time()
        meal_time = iso_datetime_to_timestamp(timestamp, user_timezone) if timestamp else current_time

        client = api._get_firestore_client()
        types_ref = client.collection("types").document(child_uid)

        foods_data = await _store_foods(api, types_ref, foods)

        meal_data = {
            "mode": "solids",
            "start": meal_time,
            "foods": foods_data,
            "offset": api._get_timezone_offset_minutes(),
        }
        if reaction:
            meal_data["reactions"] = {reaction: True}
        if notes:
            meal_data["notes"] = notes

        feed_ref = client.collection("feed").document(child_uid)
        interval_id = f"{int(meal_time * 1000)}-{uuid.uuid4().hex[:20]}"
        feed_ref.collection("intervals").document(interval_id).set(
            {**meal_data, "lastUpdated": current_time}
        )
        update_last_event(feed_ref, "lastSolid", meal_data, current_time)

        return {
            "success": True,
            "message": f"Logged meal ({', '.join(names)}) for child {child_uid}",
            "foods": _describe_foods(foods_data),
            "reaction": reaction,
            "timestamp": timestamp_to_local_iso(meal_time, user_timezone),
            "interval_id": interval_id
        }

    except ValueError:
        raise
    except Exception as e:
        raise Exception(f"Failed to log meal: {str(e)}")


async def update_meal(
    child_uid: str,
    interval_id: str,
    foods: Optional[List[MealFood]] = None,
    reaction: Optional[str] = None,
    notes: Optional[str] = None,
    timestamp: Optional[str] = None
) -> Dict[str, Any]:
    """
    Correct a solid food meal that was already logged. Values that are left out stay as they are.

    Args:
        child_uid: The child's unique identifier (from list_children)
        interval_id: The entry to change (from get_feeding_history, or returned when it was logged)
        foods: The meal's complete new list of foods, replacing the old one (optional). Repeat the foods
               and amounts that stay. Names are matched as in log_meal.
        reaction: New reaction - "LOVED", "MEH", "HATED", or "ALLERGIC". Empty string removes it (optional)
        notes: New notes, replacing the old ones. Empty string removes them (optional)
        timestamp: New time in ISO format (optional)

    Returns:
        Dict with keys, all showing the entry after the change:
        - success (bool): True if the entry was changed
        - message (str): Human-readable confirmation
        - foods (list): Foods, each with name, amount, and source ("curated" or "custom")
        - reaction (str | None): Reaction, None if not recorded
        - notes (str | None): Notes, None if not recorded
        - timestamp (str): Meal time in local ISO format
        - interval_id (str): Unique identifier for this meal record

    Raises:
        ValueError: If the entry isn't found, nothing is changed, or a value is invalid
        Exception: When API fails
    """
    try:
        await validate_child_uid(child_uid)
        _validate_reaction(reaction)

        api = await get_authenticated_api()
        user_timezone = api._timezone
        entry = find_entry(api, child_uid, MEAL, interval_id)

        changes: Dict[str, Any] = {}
        if reaction is not None:
            changes["reactions"] = set_or_clear({reaction: True} if reaction else None)
        if notes is not None:
            changes["notes"] = set_or_clear(notes)
        if timestamp is not None:
            changes["start"] = iso_datetime_to_timestamp(timestamp, user_timezone)
        # Last, because it can add custom foods, which an invalid value above must prevent.
        if foods is not None:
            types_ref = api._get_firestore_client().collection("types").document(child_uid)
            changes["foods"] = await _store_foods(api, types_ref, foods, entry.data.get("foods"))

        updated = save_entry(api, child_uid, MEAL, entry, changes)
        reactions = updated.get("reactions") or {}

        return {
            "success": True,
            "message": f"Meal updated for child {child_uid}",
            "foods": _describe_foods(updated.get("foods") or {}),
            "reaction": next((name for name, is_set in reactions.items() if is_set), None),
            "notes": updated.get("notes"),
            "timestamp": timestamp_to_local_iso(updated["start"], user_timezone),
            "interval_id": interval_id
        }

    except ValueError:
        raise
    except Exception as e:
        raise Exception(f"Failed to update meal: {str(e)}")


def register_meal_tools(mcp):
    """Register solid food tools with FastMCP instance."""
    mcp.tool()(log_meal)
    mcp.tool()(update_meal)
