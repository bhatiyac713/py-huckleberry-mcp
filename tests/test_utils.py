"""Tests for utility functions."""

from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore
from google.cloud.firestore_v1._helpers import pbs_for_set_with_merge
from huckleberry_mcp.utils import (
    get_intervals,
    iso_to_timestamp,
    iso_datetime_to_timestamp,
    timestamp_to_local_iso,
    update_last_event,
)

from .conftest import set_intervals


def test_timestamp_to_local_iso_without_timezone():
    """Test converting timestamp to ISO string without timezone returns UTC."""
    ts = 1738432800  # 2025-02-01T18:00:00 UTC
    result = timestamp_to_local_iso(ts, None)
    assert result == "2025-02-01T18:00:00+00:00"


def test_timestamp_to_local_iso_with_timezone():
    """Test converting timestamp to ISO string with timezone returns local time."""
    ts = 1738432800  # 2025-02-01T18:00:00 UTC
    est = ZoneInfo("America/New_York")
    result = timestamp_to_local_iso(ts, est)
    assert result == "2025-02-01T13:00:00-05:00"


def test_timestamp_to_local_iso_with_pst():
    """Test converting timestamp to ISO string with PST timezone."""
    ts = 1738432800  # 2025-02-01T18:00:00 UTC
    pst = ZoneInfo("America/Los_Angeles")
    result = timestamp_to_local_iso(ts, pst)
    assert result == "2025-02-01T10:00:00-08:00"


def test_round_trip_conversion():
    """Test that input timezone -> timestamp -> local ISO is consistent."""
    # Start with a local time in EST
    local_time = "2025-02-01T14:30:00"
    est = ZoneInfo("America/New_York")

    # Convert to timestamp
    ts = iso_datetime_to_timestamp(local_time, est)

    # Convert back to local ISO
    result = timestamp_to_local_iso(ts, est)

    # Should get back the same time (with timezone info)
    assert result == "2025-02-01T14:30:00-05:00"


@pytest.mark.parametrize("last_start, updated", [(None, True), (100, True), (300, False)])
def test_update_last_event_keeps_later_event(last_start, updated):
    """Logging a past event must not replace a later one as the child's latest."""
    doc = MagicMock()
    doc.get.return_value.to_dict.return_value = (
        {"prefs": {"lastPotty": {"start": last_start}}} if last_start else None
    )
    update_last_event(doc, "lastPotty", {"start": 200}, 400)
    assert doc.set.called is updated


def test_update_last_event_replaces_whole_summary():
    """The write must cover only its own summary, and replace it instead of merging into it."""
    client = firestore.Client(project="test", credentials=AnonymousCredentials())
    doc = client.collection("feed").document("child1")
    event = {"start": 200, "foods": {"0b-1c": {"id": "0b-1c"}}}
    with patch.object(doc, "get"), patch.object(client, "batch") as batch:
        doc.get.return_value.to_dict.return_value = {}
        update_last_event(doc, "lastSolid", event, 400)
    data, merge = batch.return_value.set.call_args.args[1], batch.return_value.set.call_args.kwargs["merge"]

    [write] = pbs_for_set_with_merge(doc._document_path, data, merge)
    assert sorted(write.update_mask.field_paths) == [
        "prefs.lastSolid", "prefs.local_timestamp", "prefs.timestamp"
    ]


def test_get_intervals_filters_batches_and_sorts():
    """Batched entries can't be queried by date, so they must be filtered here."""
    api = MagicMock()
    set_intervals(api, single=[{"start": 150, "isPotty": True}], multi=[[{"start": s} for s in (99, 100, 199, 200)]])
    doc = api._get_firestore_client().collection("diaper").document("child1")

    assert get_intervals(doc, 100, 200) == [
        {"start": 100, "interval_id": "batched1", "is_multi_entry": True},
        {"start": 150, "isPotty": True, "interval_id": "single0", "is_multi_entry": False},
        {"start": 199, "interval_id": "batched2", "is_multi_entry": True},
    ]
