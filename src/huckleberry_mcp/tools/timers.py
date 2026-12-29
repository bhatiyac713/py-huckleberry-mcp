"""Tool that shows the active timers, for Huckleberry MCP server."""

from typing import Any, Dict, List

from ..auth import get_authenticated_api
from ..timers import TIMER_COLLECTIONS, get_active_timer


async def get_active_timers() -> List[Dict[str, Any]]:
    """
    Get every sleep and breastfeeding timer that is running or paused, for all children.

    Includes timers started in the Huckleberry app. Use this before cancelling a timer, to tell the user
    what is running and ask what to do with it.

    Returns:
        List of dicts, empty if no timer is active, each containing:
        - child_uid (str): The child's unique identifier
        - child_name (str): Child's display name
        - timer_type (str): "sleep" or "breastfeeding"
        - state (str): "running" or "paused"
        - start_time (str | None): When the session started, in local ISO format. None if it isn't recorded
        - paused_at (str | None): Sleep only. When the timer was paused, None if it's running
        - side (str): Breastfeeding only. The current side, or the last one if paused
        - left_duration_minutes (int): Breastfeeding only. Time on left breast so far
        - right_duration_minutes (int): Breastfeeding only. Time on right breast so far

    Raises:
        Exception: When API fails
    """
    try:
        api = await get_authenticated_api()
        children = api.get_children()
        # The library also returns an empty list when it can't read the children.
        if not children:
            raise Exception("No children were found, so their timers can't be checked")

        result = []
        for child in children:
            for timer_type in TIMER_COLLECTIONS:
                timer = get_active_timer(api, child["uid"], timer_type)
                if timer:
                    result.append({"child_uid": child["uid"], "child_name": child.get("name"), **timer})
        return result

    except Exception as e:
        raise Exception(f"Failed to get active timers: {str(e)}")


def register_timer_tools(mcp):
    """Register the active timers tool with FastMCP instance."""
    mcp.tool()(get_active_timers)
