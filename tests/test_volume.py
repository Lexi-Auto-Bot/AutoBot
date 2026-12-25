"""Use the real page builder and delivery loop, with virtual recipients and a mock store."""

import time
import tracemalloc
import unittest

from broadcast import PAGE, deliver, snapshot
from storage import Deferred
from telegram import Outcome
from tests.test_original import message


class RangeStore:
    """Verify every written/read page without retaining a per-recipient Python list."""

    def __init__(self, size):
        self.size = size
        self.db = self.users = self.pages = self.jobs = self.flows = self
        self.expected = 0
        self.copies = 0
        self.max_page = 0
        self.item = None
        self.admins = {42}
        self.clock = time.time

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def find(self, *args, **kwargs):
        return self

    sort = batch_size = find

    def __iter__(self):
        return ({"_id": i} for i in range(self.size))

    def insert_one(self, doc, session=None):
        if "ids" in doc:
            ids = doc["ids"]
            assert doc["part"] == self.expected // PAGE
            assert ids == list(range(self.expected, self.expected + len(ids)))
            self.max_page = max(self.max_page, len(ids))
            self.expected += len(ids)
        else:
            self.item = doc

    def wake(self, lane):
        pass

    def find_one(self, query, projection):
        if "shown" in projection:
            return {}
        start = query["part"] * PAGE
        return {"ids": list(range(start, min(start + PAGE, self.size)))}

    def patch(self, item, **values):
        item.update(values)

    def park(self, *args):
        raise Deferred()

    def call(self, item, method, payload):
        if method == "copyMessage":
            assert payload["chat_id"] == self.copies
            self.copies += 1
        return Outcome("ok", {"message_id": 123})

    def transaction(self, work):
        # Skip database-only UI tracking and finalization, covered in replica set tests.
        if self.item["stage"] == "new":
            return {"stage": "copy", "progress": 123}
        assert self.copies == self.size
        return {"stage": "report"}


class Volume(unittest.TestCase):
    def test_streaming(self):
        for count in (1, 10, 100, 1000, 10000, 50000):
            with self.subTest(size=count):
                store = RangeStore(count)
                tracemalloc.start()
                try:
                    snapshot(store, None, "b1", message("news"), time.time())
                    while store.item["status"] == "pending":
                        try:
                            deliver(store, store.item)
                        except Deferred:
                            continue
                    peak = tracemalloc.get_traced_memory()[1]
                    self.assertEqual(
                        (
                            store.expected,
                            store.copies,
                            store.item["sent"],
                            store.item["pending"],
                        ),
                        (count, count, count, 0),
                    )
                    self.assertLessEqual(store.max_page, PAGE)
                    self.assertLess(peak, 512 * 1024)
                    print(f"stream recipients={count} peak_bytes={peak}", flush=True)
                finally:
                    tracemalloc.stop()
