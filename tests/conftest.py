"""Shared test helpers."""

from unittest.mock import MagicMock


def set_intervals(api, single=(), multi=()):
    """Set what the mock Firestore returns: single events, and batches of events."""
    intervals = api._get_firestore_client().collection("any").document("child1").collection("intervals")
    by_date = intervals.where.return_value.where.return_value.order_by.return_value
    by_date.stream.return_value = [MagicMock(**{"to_dict.return_value": event}) for event in single]
    intervals.where.return_value.stream.return_value = [
        MagicMock(**{"to_dict.return_value": {"multi": True, "data": dict(enumerate(batch))}}) for batch in multi
    ]
