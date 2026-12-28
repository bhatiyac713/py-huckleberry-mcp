"""Reading of active timers, shared by the timer tools.

huckleberry-api 0.1.x has no way to read a timer, so this reads Firestore directly.
"""

import time
from typing import Any, Dict, Optional

from .utils import timestamp_to_local_iso

# Where Huckleberry stores each type of timer.
TIMER_COLLECTIONS = {"sleep": "sleep", "breastfeeding": "feed"}


def get_active_timer(api, child_uid: str, timer_type: str) -> Optional[Dict[str, Any]]:
    """Describe a child's timer, or return None if it's neither running nor paused.

    Args:
        api: Authenticated HuckleberryAPI
        child_uid: The child's unique identifier
        timer_type: "sleep" or "breastfeeding"

    Returns:
        The fields that `get_active_timers` documents, without the child's
    """
    doc_ref = api._get_firestore_client().collection(TIMER_COLLECTIONS[timer_type]).document(child_uid)
    timer = (doc_ref.get().to_dict() or {}).get("timer") or {}
    if not timer.get("active"):
        return None

    def to_iso(timestamp: Optional[float]) -> Optional[str]:
        return timestamp_to_local_iso(timestamp, api._timezone) if timestamp else None

    paused = bool(timer.get("paused"))
    description: Dict[str, Any] = {"timer_type": timer_type, "state": "paused" if paused else "running"}

    if timer_type == "sleep":
        # Sleep timers store milliseconds. The end time stays in the timer after a resume, so it only counts
        # while paused.
        start, end = timer.get("timerStartTime"), timer.get("timerEndTime") if paused else None
        return {**description, "start_time": to_iso(start and start / 1000), "paused_at": to_iso(end and end / 1000)}

    # Feeding timers store seconds. timerStartTime is when the current side started, not the feeding.
    side = timer.get("activeSide") or timer.get("lastSide") or "left"
    side_start = timer.get("timerStartTime")
    seconds = {name: timer.get(f"{name}Duration") or 0 for name in ("left", "right")}
    if not paused and side_start and side in seconds:
        seconds[side] += time.time() - side_start
    return {
        **description,
        "start_time": to_iso(timer.get("feedStartTime") or side_start),
        "side": side,
        "left_duration_minutes": int(seconds["left"] // 60),
        "right_duration_minutes": int(seconds["right"] // 60),
    }


def check_no_active_timer(api, child_uid: str, timer_type: str) -> None:
    """Refuse to start a timer while one is running or paused. The library would replace it without warning.

    Raises:
        ValueError: If a timer is active
    """
    timer = get_active_timer(api, child_uid, timer_type)
    if timer:
        raise ValueError(
            f"A {timer_type} timer is already {timer['state']} for this child. "
            f"It started at {timer['start_time'] or 'an unknown time'}. Complete or cancel it first"
        )


def require_active_timer(api, child_uid: str, timer_type: str) -> Dict[str, Any]:
    """Describe a child's timer, like `get_active_timer`.

    Raises:
        ValueError: If no timer is active
    """
    timer = get_active_timer(api, child_uid, timer_type)
    if not timer:
        raise ValueError(f"No {timer_type} timer is running or paused for this child")
    return timer
