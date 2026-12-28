"""Shared test helpers."""

import copy
import os
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore
from google.cloud.firestore_v1.field_path import FieldPath


def set_intervals(api, single=(), multi=()):
    """Set what the mock Firestore returns: single events, and batches of events."""
    intervals = api._get_firestore_client().collection("any").document("child1").collection("intervals")
    by_date = intervals.where.return_value.where.return_value.order_by.return_value
    by_date.stream.return_value = [
        MagicMock(id=f"single{i}", **{"to_dict.return_value": event}) for i, event in enumerate(single)
    ]
    intervals.where.return_value.stream.return_value = [
        MagicMock(**{"to_dict.return_value": {"multi": True, "data": {f"batched{i}": event for i, event in enumerate(batch)}}}) for batch in multi
    ]


class FakeFirestore:
    """In-memory Firestore with just the operations that the update tools use."""

    def __init__(self):
        self.docs = {}

    def collection(self, path):
        return FakeQuery(self, path)

    def batch(self):
        return FakeBatch()


class FakeQuery:
    def __init__(self, db, path, filters=()):
        self.db, self.path, self.filters = db, path, filters

    def document(self, doc_id):
        return FakeDocument(self.db, f"{self.path}/{doc_id}")

    def where(self, filter):
        return FakeQuery(self.db, self.path, (*self.filters, filter))

    def order_by(self, field):
        return self

    def stream(self):
        compare = {"==": lambda a, b: a == b, ">=": lambda a, b: a >= b, "<": lambda a, b: a < b}
        for path, data in self.db.docs.items():
            if path.rpartition("/")[0] == self.path and all(
                f.field_path in data and compare[f.op_string](data[f.field_path], f.value) for f in self.filters
            ):
                yield FakeDocument(self.db, path)


class FakeDocument:
    """Both a document reference and its snapshot."""

    def __init__(self, db, path):
        self.db, self.path, self.id = db, path, path.rpartition("/")[2]
        self.reference = self

    def collection(self, name):
        return FakeQuery(self.db, f"{self.path}/{name}")

    @property
    def exists(self):
        return self.path in self.db.docs

    def get(self, timeout=None):
        return self

    def to_dict(self):
        return copy.deepcopy(self.db.docs.get(self.path))

    def set(self, data, merge=False):
        if not merge:
            self.db.docs[self.path] = copy.deepcopy(data)
            return
        self.db.docs.setdefault(self.path, {})
        for path in merge if isinstance(merge, list) else data:
            value = data
            for part in FieldPath.from_api_repr(path).parts:
                value = value[part]
            self.update({path: value})

    def update(self, changes):
        for path, value in changes.items():
            *parents, field = FieldPath.from_api_repr(path).parts
            target = self.db.docs[self.path]
            for parent in parents:
                target = target.setdefault(parent, {})
            if value is firestore.DELETE_FIELD:
                target.pop(field, None)
            else:
                target[field] = copy.deepcopy(value)


class FakeBatch:
    def __init__(self):
        self.writes = []

    def update(self, ref, changes):
        self.writes.append(lambda: ref.update(changes))

    def set(self, ref, data, merge=False):
        self.writes.append(lambda: ref.set(data, merge))

    def commit(self):
        for write in self.writes:
            write()


@pytest.fixture
def db():
    """A Huckleberry account with one child, "child1", and an empty Firestore, which is returned.

    Uses the Firestore emulator instead of the fake if FIRESTORE_EMULATOR_HOST is set.
    """
    if os.getenv("FIRESTORE_EMULATOR_HOST"):
        client = firestore.Client(project="test", credentials=AnonymousCredentials())
        for name in ("sleep", "feed", "diaper", "health", "types"):
            client.recursive_delete(client.collection(name))
    else:
        client = FakeFirestore()

    api = MagicMock(id_token="token", _timezone=ZoneInfo("America/New_York"))
    api.get_children.return_value = [{"uid": "child1", "name": "Alice"}]
    api._get_firestore_client.return_value = client
    api._get_timezone_offset_minutes.return_value = 300.0
    modules = ("children", "sleep", "feeding", "meal", "diaper", "growth", "timers")
    patches = [patch(f"huckleberry_mcp.tools.{name}.get_authenticated_api", return_value=api) for name in modules]
    for p in patches:
        p.start()
    yield client
    for p in patches:
        p.stop()
