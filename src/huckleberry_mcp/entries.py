"""Editing of logged entries, shared by the update tools.

huckleberry-api has no way to edit an entry, so this writes to Firestore directly.
"""

import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

from google.cloud import firestore
from google.cloud.firestore_v1.field_path import FieldPath

from .utils import get_intervals

# Later than any entry, for open-ended reads.
_END_OF_TIME = 10**11


@dataclass(frozen=True)
class EntryKind:
    """A kind of entry: where Huckleberry stores it, and how it's summarized on the app's home screen."""

    label: str
    collection: str
    matches: Callable[[Dict[str, Any]], bool]
    # Builds the `prefs` fields that describe the child's latest entry of this kind. The first one's `start`
    # tells which entry they describe.
    summarize: Callable[[Dict[str, Any]], Dict[str, Dict[str, Any]]]
    subcollection: str = "intervals"


@dataclass(frozen=True)
class StoredEntry:
    """An entry as stored. `key` is its key in the document's `data` if the document holds a batch of entries."""

    interval_id: str
    data: Dict[str, Any]
    doc_ref: Any
    key: Optional[str] = None


def pick(entry: Dict[str, Any], *fields: str) -> Dict[str, Any]:
    """Copy the given fields, leaving out missing ones."""
    return {field: entry[field] for field in fields if field in entry}


def set_or_clear(value: Any) -> Any:
    """Value to store for an optional field, where an empty value removes the field."""
    return value or firestore.DELETE_FIELD


def find_entry(api, child_uid: str, kind: EntryKind, interval_id: str) -> StoredEntry:
    """Find a logged entry by its interval_id.

    Raises:
        ValueError: If the child has no such entry, or it's of another kind
    """
    if not interval_id or "/" in interval_id:
        raise ValueError(f"Invalid interval_id '{interval_id}'")

    child_ref = api._get_firestore_client().collection(kind.collection).document(child_uid)
    entries_ref = child_ref.collection(kind.subcollection)

    doc_ref = entries_ref.document(interval_id)
    data = doc_ref.get().to_dict()
    entry = StoredEntry(interval_id, data, doc_ref) if data and not data.get("multi") else None
    if entry is None:
        for doc in entries_ref.where(filter=firestore.FieldFilter("multi", "==", True)).stream():
            batch = (doc.to_dict() or {}).get("data")
            if isinstance(batch, dict) and isinstance(batch.get(interval_id), dict):
                entry = StoredEntry(interval_id, batch[interval_id], doc.reference, interval_id)
                break

    if entry is None:
        raise ValueError(f"No {kind.label} entry with interval_id '{interval_id}' was found for this child")
    if not kind.matches(entry.data):
        raise ValueError(f"Entry '{interval_id}' is not a {kind.label} entry")
    return entry


def save_entry(
    api, child_uid: str, kind: EntryKind, entry: StoredEntry, changes: Dict[str, Any]
) -> Dict[str, Any]:
    """Change some fields of an entry, leaving its other fields as they are.

    Also refreshes the home screen's summary of the latest entry, if the change affects it. Both are written
    together, so a failure changes nothing.

    Args:
        api: Authenticated HuckleberryAPI
        child_uid: The child's unique identifier
        kind: The entry's kind
        entry: The entry, from find_entry
        changes: New values by field name. DELETE_FIELD removes a field

    Returns:
        The entry's fields after the change

    Raises:
        ValueError: If there is nothing to change
    """
    if not changes:
        raise ValueError("Provide at least one value to change")

    now = time.time()
    changes = {**changes, "lastUpdated": now}
    updated = {
        field: value for field, value in {**entry.data, **changes}.items() if value is not firestore.DELETE_FIELD
    }

    client = api._get_firestore_client()
    child_ref = client.collection(kind.collection).document(child_uid)
    batch = client.batch()
    if entry.key is None:
        batch.update(entry.doc_ref, changes)
    else:
        # Ids contain dashes, which must be quoted in a field path.
        paths = {FieldPath("data", entry.key, field).to_api_repr(): value for field, value in changes.items()}
        batch.update(entry.doc_ref, {**paths, "lastUpdated": now})

    summary = summarize_latest(child_ref, kind, entry, updated)
    if summary:
        batch.set(
            child_ref,
            {"prefs": {**summary, "timestamp": {"seconds": now}, "local_timestamp": now}},
            # Merging by field path replaces each old summary whole.
            merge=[f"prefs.{field}" for field in (*summary, "timestamp", "local_timestamp")],
        )
    batch.commit()
    return updated


def summarize_latest(
    child_ref, kind: EntryKind, entry: StoredEntry, updated: Dict[str, Any]
) -> Optional[Dict[str, Dict[str, Any]]]:
    """Build the summary of the child's latest entry of this kind, or None if the edit doesn't affect it."""
    summary = kind.summarize(updated)
    prefs = (child_ref.get().to_dict() or {}).get("prefs") or {}
    last_start = (prefs.get(next(iter(summary))) or {}).get("start")
    if last_start is not None and last_start != entry.data["start"] and last_start > updated["start"]:
        return None

    # An entry that was moved back in time may no longer be the latest.
    later = [
        other for other in get_intervals(child_ref, updated["start"], _END_OF_TIME, kind.subcollection)
        if other["interval_id"] != entry.interval_id and kind.matches(other)
    ]
    return kind.summarize(max([updated, *later], key=lambda other: other["start"]))
