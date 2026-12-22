import os
import time
import unittest
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from pymongo import MongoClient
from pymongo.errors import AutoReconnect

from engine import Engine
from storage import LEASE, utc, YEAR
from telegram import Outcome
from tests.local import URI
from tests.test_original import message


class Fake:
    def __init__(self):
        self.calls = []
        self.script = deque()
        self.now = round(time.time())

    def __call__(self, method, payload):
        self.calls.append((method, payload))
        if self.script:
            wanted, response = self.script.popleft()
            assert wanted == method, (wanted, method)
            return response
        if method == "approveChatJoinRequest":
            return Outcome("ok", True)
        return Outcome("ok", {"message_id": 1000 + len(self.calls)})

    def flood(self, method, n):
        self.script.append(
            (method, {"ok": False, "error_code": 429, "parameters": {"retry_after": n}})
        )


def join(mid=1, uid=51):
    return {
        "update_id": mid,
        "chat_join_request": {
            "from": {"id": uid, "first_name": "Me"},
            "date": int(time.time()),
            "chat": {"id": -12, "type": "channel", "title": "A & B"},
            "user_chat_id": uid + 100,
        },
    }


@unittest.skipUnless(
    os.getenv("AUTOBOT_TEST_REPLICA") == "1", "run python -m tests.local"
)
class Integration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = MongoClient(URI, serverSelectionTimeoutMS=3000)
        cls.db = cls.client["test_" + uuid4().hex]
        Engine(cls.db, Fake(), {42}).initialize()

    @classmethod
    def tearDownClass(cls):
        cls.client.drop_database(cls.db.name)
        cls.client.close()

    def setUp(self):
        for name in ("jobs", "flows", "pages", "settings", "users", "stats", "runtime"):
            self.db[name].delete_many({})
        self.fake = Fake()
        self.calls = self.fake.calls
        self.restart()

    def restart(self):
        self.bot = Engine(self.db, self.fake, {42}, lambda: self.fake.now)
        self.bot.restore_limit()

    def step(self, lane, advance=2):
        self.fake.now += advance
        return self.bot.step(lane)

    def msg(self, mid, body, uid=42, **fields):
        lane = self.bot.accept(
            {"update_id": mid, "message": dict(message(body, uid, mid), **fields)}
        )
        self.assertTrue(self.step(lane))
        return self.job(mid)

    def job(self, key):
        return self.db.jobs.find_one({"_id": key})

    def test_commands_and_cleanup(self):
        self.msg(1, "/start", 23)
        self.assertIn("WELCOME", self.calls[-1][1]["text"])
        for mid, cmd in enumerate(
            (
                "stats",
                "setstart",
                "broadcast",
                "joinmessage",
                "default",
                "empty",
                "cancel",
            ),
            2,
        ):
            self.msg(mid, "/" + cmd, 23)
        self.assertEqual(len(self.calls), 1)
        self.msg(10, "/setstart")
        self.restart()
        self.msg(11, "Welcome {mention}")
        self.assertIn("✨", self.calls[-1][1]["text"])
        self.msg(12, "/start")
        self.assertIn("A&amp;B", self.calls[-1][1]["text"])
        self.msg(13, "/joinmessage")
        self.msg(14, "other")
        self.msg(15, "/default")
        self.assertEqual(self.db.settings.count_documents({}), 1)
        self.msg(16, "/empty")
        self.assertEqual(self.db.settings.count_documents({}), 0)
        self.msg(17, "/stats")
        self.assertIn("Saved users: <b>2</b>", self.calls[-1][1]["text"])
        self.assertIn("Starts: <b>2</b>", self.calls[-1][1]["text"])
        self.assertNotIn(
            11,
            [
                i
                for d in self.db.jobs.find({"method": "deleteMessages"})
                for i in d["payload"]["message_ids"]
            ],
        )
        self.step("maintenance")
        self.assertEqual(self.calls[-1][0], "deleteMessages")

    def test_no_cleanup_on_timeout(self):
        self.msg(1, "/start")
        self.fake.script.append(("sendMessage", Outcome("unknown")))
        self.assertEqual(self.msg(2, "/stats")["outcome"], "unknown")
        self.assertIsNone(self.job("d2"))
        self.assertEqual(self.db.flows.find_one({"_id": 42})["reply_id"], 1001)
        self.assertNotIn("expires", self.job(2))

    def test_snapshot_restart_and_progress_flood(self):
        self.msg(1, "/broadcast")
        self.db.users.insert_many(
            [{"_id": i, "created_at": utc(self.fake.now)} for i in [1, 2]]
        )
        self.msg(
            2,
            "plain text",
            reply_markup={
                "inline_keyboard": [[{"text": "x", "url": "https://example.com"}]]
            },
        )
        self.db.users.delete_one({"_id": 2})
        self.db.users.insert_one({"_id": 3})
        self.step("bulk")
        self.fake.flood("copyMessage", 3600)
        self.step("bulk")
        self.assertEqual(self.job("b2")["offset"], 0)
        self.restart()
        self.assertFalse(self.step("bulk", 3599))
        self.step("bulk", 1)
        self.restart()
        self.step("bulk")
        self.step("bulk")
        self.fake.flood("editMessageText", 60)
        self.step("bulk")
        self.restart()
        self.step("bulk", 60)
        task = self.job("b2")
        self.assertEqual(
            (task["sent"], task["pending"], task["status"]), (3, 0, "done")
        )
        self.assertEqual(
            [p["chat_id"] for m, p in self.calls if m == "copyMessage"], [1, 1, 2, 42]
        )
        self.assertTrue(
            all("reply_markup" in p for m, p in self.calls if m == "copyMessage")
        )
        self.assertEqual(
            [p["message_id"] for m, p in self.calls if m == "editMessageText"],
            [1002, 1002],
        )
        self.assertEqual(self.db.pages.count_documents({}), 0)
        self.assertEqual(self.db.stats.find_one()["broadcasts"], 1)

    def test_setup_switch_cancel_expire_and_order(self):
        self.bot.accept({"update_id": 2, "message": message("/joinmessage", mid=2)})
        self.bot.accept({"update_id": 1, "message": message("/setstart", mid=1)})
        self.step("admin")
        self.step("admin")
        self.msg(3, "saved")
        self.assertEqual(self.db.settings.find_one()["_id"], "join_message")
        self.msg(4, "/setstart")
        self.msg(5, "/cancel")
        self.restart()
        self.msg(6, "no")
        self.msg(7, "/setstart")
        self.fake.now += 1801
        self.msg(8, "no")
        self.assertIsNone(self.db.settings.find_one({"_id": "start_message"}))
        self.assertEqual(self.msg(9, "/default", mid_override=1)["status"], "done")

    def test_cancel_flood(self):
        self.msg(1, "/broadcast")
        self.msg(2, "test")
        self.step("bulk")
        self.fake.flood("copyMessage", 86400)
        self.step("bulk")
        self.msg(3, "/cancel")
        self.restart()
        self.step("bulk")
        self.step("bulk", 86400)
        self.assertTrue(self.job("b2")["cancel"])
        self.assertEqual(self.job("b2")["status"], "done")
        self.assertEqual(sum(m == "copyMessage" for m, p in self.calls), 1)

    def test_duplicate_claim_crash_and_retention(self):
        update = {"update_id": 1, "message": message(uid=23)}
        with ThreadPoolExecutor(5) as pool:
            list(pool.map(self.bot.accept, [update] * 8))
            claims = list(pool.map(self.bot.claim, ["user"] * 8))
        self.assertEqual(sum(bool(c) for c in claims), 1)
        self.restart()
        self.step("user", LEASE + 1)
        self.bot.accept(update)
        self.assertFalse(self.step("user"))
        self.assertEqual(len(self.calls), 1)
        prior = self.db.users.find_one()["created_at"]
        self.msg(2, "hello", 23)
        self.assertEqual(self.db.users.find_one()["created_at"], prior)
        self.fake.now += YEAR + 1
        self.msg(3, "hello", 23)
        self.assertGreater(self.db.users.find_one()["created_at"], prior)
        self.assertEqual(self.db.users.count_documents({}), 1)

    def test_all_flood_deadlines_and_restart(self):
        waits = [1, 10, 30, 60, 300, 3600, 86400]
        for seconds in waits:
            self.fake.flood("approveChatJoinRequest", seconds)
        self.bot.accept(join())
        self.step("join")
        for seconds in waits:
            self.restart()
            self.assertFalse(self.step("join", seconds - 0.01))
            self.assertTrue(self.step("join", 0.02))
        self.assertEqual(len(self.calls), 8)
        self.assertEqual(self.db.stats.find_one()["approved"], 1)
        self.assertTrue(self.job(1)["approved"])

    def test_temporary_contact_and_after(self):
        self.msg(1, "/joinmessage")
        self.msg(2, "join {chat}")
        self.bot.accept(join(3))
        self.fake.flood("sendMessage", 10)
        self.step("join")
        self.restart()
        self.step("join", 10)
        self.step("join")
        self.assertEqual([p["chat_id"] for m, p in self.calls[-3:]], [151, 151, -12])
        self.assertEqual(self.job(3)["welcome"], "ok")
        self.bot.accept(join(4, 42))
        self.step("join")
        self.fake.script.append(("sendMessage", Outcome("permanent", reason="blocked")))
        self.step("join")
        self.assertEqual(self.job(4)["welcome"], "permanent")
        self.assertTrue(self.job(4)["approved"])
        self.assertEqual(self.db.stats.find_one()["approved"], 2)

    def test_ambiguous_crash_and_join_reconciliation(self):
        self.bot.accept({"update_id": 1, "message": message(uid=12)})
        self.bot.send = lambda *args: (_ for _ in ()).throw(AutoReconnect())
        with self.assertRaises(AutoReconnect):
            self.step("user")
        self.restart()
        self.step("user", LEASE + 1)
        self.assertEqual(self.job(1)["outcome"], "unknown")
        self.assertEqual(self.calls, [])
        self.bot.accept(join(2))
        self.fake.script.extend(
            [
                ("approveChatJoinRequest", Outcome("retry", reason="read_timeout")),
                ("getChatMember", Outcome("ok", {"status": "member"})),
            ]
        )
        self.step("join")
        self.step("join")
        self.assertEqual(self.job(2)["approval_reason"], "membership_confirmed")
