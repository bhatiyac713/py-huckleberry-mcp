"""Tests for solid food meal logging."""

import pytest
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo
from fastmcp import Client, FastMCP
from huckleberry_mcp.tools import meal
from huckleberry_mcp.tools.meal import MealFood

CATALOG = {
    "c1": {"id": "c1", "name": "Banana", "source": "curated"},
    "c2": {"id": "c2", "name": "Oatmeal", "source": "curated", "aka": ["Oats", "banana"]},
}


def _custom_doc(food_id, name, **fields):
    doc = MagicMock(id=food_id)
    doc.to_dict.return_value = {"id": food_id, "name": name, "type": "solids", "archived": False, **fields}
    return doc


@pytest.fixture
def docs():
    """One mock Firestore document per top-level collection."""
    docs = {"feed": MagicMock(), "types": MagicMock()}
    docs["feed"].get.return_value.to_dict.return_value = {}
    docs["types"].collection.return_value.stream.return_value = [
        _custom_doc("u1", "Grandma's soup"),
        _custom_doc("u2", "Old stew", archived=True),
    ]
    return docs


@pytest.fixture(autouse=True)
def catalog(docs):
    """Mock the Huckleberry account and its food catalog. Yields the catalog request."""
    client = MagicMock()
    client.collection.side_effect = lambda name: MagicMock(document=MagicMock(return_value=docs[name]))
    api = MagicMock(id_token="token", _timezone=ZoneInfo("America/New_York"))
    api.get_children.return_value = [{"uid": "child1", "name": "Alice"}]
    api._get_firestore_client.return_value = client
    api._get_timezone_offset_minutes.return_value = 300.0

    with patch("huckleberry_mcp.tools.meal.get_authenticated_api", return_value=api), \
         patch("huckleberry_mcp.tools.children.get_authenticated_api", return_value=api), \
         patch("huckleberry_mcp.tools.meal._curated_foods", None), \
         patch("huckleberry_mcp.tools.meal.requests.get") as get:
        get.return_value.json.return_value = CATALOG
        yield get


def _written_meal(docs):
    return docs["feed"].collection.return_value.document.return_value.set.call_args.args[0]


def _created_foods(docs):
    calls = docs["types"].collection.return_value.document.return_value.set.call_args_list
    return [call.args[0] for call in calls]


async def test_log_meal_uses_known_foods(docs):
    result = await meal.log_meal(
        "child1",
        [MealFood(name=" banana ", amount="half"), MealFood(name="oats"), MealFood(name="grandma's  soup")],
        reaction="LOVED",
        notes="Lunch",
        timestamp="2024-01-15T12:00:00",
    )

    written = _written_meal(docs)
    assert written["mode"] == "solids"
    assert written["start"] == 1705338000
    assert written["reactions"] == {"LOVED": True}
    assert written["notes"] == "Lunch"
    assert written["foods"] == {
        "c1": {"id": "c1", "created_name": "banana", "source": "curated", "amount": "half"},
        "c2": {"id": "c2", "created_name": "oats", "source": "curated"},
        "u1": {"id": "u1", "created_name": "grandma's soup", "source": "custom"},
    }
    assert _created_foods(docs) == []

    assert result["success"] is True
    assert result["timestamp"] == "2024-01-15T12:00:00-05:00"
    assert result["foods"][0] == {"name": "banana", "amount": "half", "source": "curated"}

    summary = docs["feed"].set.call_args.args[0]["prefs"]["lastSolid"]
    assert summary["start"] == 1705338000
    assert summary["foods"] == written["foods"]


async def test_log_meal_creates_unknown_food(docs):
    await meal.log_meal("child1", [MealFood(name="Old stew")])

    [created] = _created_foods(docs)
    assert created["name"] == "Old stew"
    assert created["type"] == "solids"
    assert _written_meal(docs)["foods"][created["id"]]["source"] == "custom"


async def test_log_meal_without_catalog(docs, catalog):
    """If the catalog can't be loaded, the meal is logged with custom foods, and the next call retries."""
    catalog.side_effect = OSError("offline")
    result = await meal.log_meal("child1", [MealFood(name="Banana")])
    assert result["foods"][0]["source"] == "custom"

    catalog.side_effect = None
    for _ in range(2):
        result = await meal.log_meal("child1", [MealFood(name="Banana")])
        assert result["foods"][0]["source"] == "curated"
    assert catalog.call_count == 2


@pytest.mark.parametrize("foods, kwargs, error", [
    ([], {}, "At least one food"),
    ([" "], {}, "blank"),
    (["Oatmeal", "Oats"], {}, "more than once"),
    (["New food", "new food"], {}, "more than once"),
    (["Banana"], {"reaction": "YUM"}, "Invalid reaction"),
    (["Banana"], {"timestamp": "noon"}, "isoformat"),
])
async def test_log_meal_invalid_writes_nothing(docs, foods, kwargs, error):
    with pytest.raises(ValueError, match=error):
        await meal.log_meal("child1", [MealFood(name=name) for name in foods], **kwargs)

    assert _created_foods(docs) == []
    docs["feed"].collection.assert_not_called()


async def test_log_meal_through_mcp(docs):
    """Foods arrive as plain JSON objects from MCP clients."""
    mcp = FastMCP("test")
    meal.register_meal_tools(mcp)
    async with Client(mcp) as client:
        result = await client.call_tool(
            "log_meal", {"child_uid": "child1", "foods": [{"name": "Banana", "amount": "half"}]}
        )
    assert result.data["foods"] == [{"name": "Banana", "amount": "half", "source": "curated"}]
