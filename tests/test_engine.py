import os
import time
import unittest
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from pymongo import MongoClient
from pymongo.errors import AutoReconnect

from engine import Engine
from storage import LEASE, YEAR, utc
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

    def test_uncertain_and_blocked_recipients(self):
        self.msg(1, "/broadcast")
        self.db.users.insert_many(
            [{"_id": i, "created_at": utc(self.fake.now)} for i in (1, 2)]
        )
        self.msg(2, "news")
        self.step("bulk")
        self.fake.script.extend(
            [
                ("copyMessage", Outcome("unknown", reason="read_timeout")),
                ("copyMessage", Outcome("permanent", reason="blocked")),
            ]
        )
        for _ in range(4):
            self.step("bulk")
        task = self.job("b2")
        self.assertEqual(
            [task[k] for k in ("sent", "failed", "unresolved", "pending")], [1, 1, 1, 0]
        )
        self.assertNotIn("expires", task)
        self.assertIn("Unresolved:", self.calls[-1][1]["text"])
        self.assertEqual(self.db.pages.find_one()["unknown"], [1])
        self.assertEqual(sorted(self.db.users.distinct("_id")), [1, 42])

    def test_cancel_in_flight_and_join_isolated(self):
        from threading import Event

        started = Event()
        finish = Event()

        def block_copy(method, payload):
            if method == "copyMessage":
                started.set()
                self.assertTrue(finish.wait(20))
            return self.fake(method, payload)

        self.bot.send = block_copy
        self.msg(1, "/broadcast")
        self.db.users.insert_one({"_id": 1, "created_at": utc(self.fake.now)})
        self.msg(2, "test")
        self.step("bulk")
        with ThreadPoolExecutor(1) as pool:
            task = pool.submit(self.step, "bulk")
            try:
                self.assertTrue(started.wait(10))
                self.bot.accept(join(3))
                self.step("join")
                self.assertTrue(self.job(3)["approved"])
                self.msg(4, "/cancel")
            finally:
                finish.set()
            task.result()
        self.step("bulk")
        self.restart()
        self.assertFalse(self.step("bulk"))
        self.assertEqual((self.job("b2")["sent"], self.job("b2")["pending"]), (1, 1))
        self.assertEqual(sum(m == "copyMessage" for m, p in self.calls), 1)

    def test_flood_then_network_then_success(self):
        self.fake.flood("sendMessage", 300)
        self.msg(1, "/start", 10)
        self.bot.accept(join(2))
        self.step("join")
        self.assertEqual(len(self.calls), 1)
        self.restart()
        self.fake.script.append(
            ("sendMessage", Outcome("retry", reason="connect_timeout"))
        )
        self.step("user", 300)
        self.assertEqual(self.job(1)["attempt"], 1)
        self.step("join")
        self.step("user")
        self.assertEqual(self.job(1)["outcome"], "ok")
        self.assertEqual(self.db.stats.find_one()["starts"], 1)
        self.assertEqual(
            [p for m, p in self.calls if m == "sendMessage"], [self.calls[0][1]] * 3
        )

    def test_late_admin_input_and_user_retention_index(self):
        self.msg(12, "/setstart")
        self.msg(14, "/cancel")
        self.assertEqual(self.msg(13, "late")["outcome"], "stale")
        self.assertEqual(self.db.settings.count_documents({}), 0)
        self.assertEqual(
            self.db.users.index_information()["user_id_retention_365d"][
                "expireAfterSeconds"
            ],
            YEAR,
        )

    def test_snapshot_10000_and_indexes(self):
        self.msg(1, "/broadcast")
        self.db.users.insert_many(
            [
                {"_id": i, "created_at": utc(self.fake.now)}
                for i in range(1, 10001)
                if i != 42
            ]
        )
        self.msg(2, "large")
        self.assertEqual(self.job("b2")["total"], 10000)
        cursor = self.db.pages.find({"task": "b2"}).sort("part", 1)
        last = 0
        for page in cursor:
            self.assertLessEqual(len(page["ids"]), 256)
            for uid in page["ids"]:
                self.assertEqual(last + 1, uid)
                last = uid
        self.assertEqual(last, 10000)
        plans = [
            self.db.users.find({}, {"_id": 1}).sort("_id", 1),
            self.db.jobs.find(
                {"lane": "bulk", "status": "pending", "due": {"$lte": self.fake.now}}
            ).sort([("due", 1), ("_id", 1)]),
            self.db.pages.find({"task": "b2", "part": 0}),
        ]
        for plan in plans:
            stats = plan.explain()["executionStats"]
            self.assertIn("IXSCAN", str(stats))
            print(
                f"index returned={stats['nReturned']} keys={stats['totalKeysExamined']} docs={stats['totalDocsExamined']}"
            )

    def test_obsolete_action_and_expired_contact(self):
        self.msg(1, "/stats")
        while self.step("maintenance"):
            pass
        self.assertFalse(any(m == "sendChatAction" for m, p in self.calls))
        self.msg(2, "/joinmessage")
        self.msg(3, "hello")
        self.fake.now += 310
        self.bot.accept(join(4))
        self.step("join")
        self.step("join")
        self.assertEqual(self.calls[-2][0], "approveChatJoinRequest")
        self.assertEqual(self.calls[-1][1]["chat_id"], 51)

    def test_withdrawn_and_missing_permissions(self):
        self.bot.accept(join(1))
        self.fake.script.extend(
            [
                (
                    "approveChatJoinRequest",
                    {
                        "ok": False,
                        "error_code": 400,
                        "description": "Bad Request: HIDE_REQUESTER_MISSING",
                    },
                ),
                ("getChatMember", Outcome("ok", {"status": "left"})),
            ]
        )
        self.step("join")
        self.step("join")
        self.assertFalse(self.job(1)["approved"])
        self.bot.accept(join(2))
        self.fake.script.append(
            (
                "approveChatJoinRequest",
                {"ok": False, "error_code": 403, "description": "not enough rights"},
            )
        )
        self.step("join")
        self.assertEqual(self.job(2)["approval_reason"], "permission")
        self.assertEqual(self.db.stats.find_one()["failed"], 2)
        self.assertFalse(self.step("join"))

    def test_copy_falls_back_only_after_confirmed_loss(self):
        self.msg(1, "/setstart")
        self.msg(2, "A&B", entities=[{"type": "bold", "offset": 0, "length": 3}])
        self.fake.script.append(
            ("copyMessage", Outcome("permanent", reason="source_missing"))
        )
        self.msg(3, "/start", 33)
        self.step("user")
        self.assertEqual(self.calls[-1][1]["text"], "A&B")
        self.assertEqual(self.calls[-1][1]["entities"][0]["type"], "bold")
        self.assertEqual(self.job(3)["outcome"], "ok")

    def test_prompt_style_and_page_scoped_input(self):
        for mid, body in enumerate(
            (
                "/broadcast",
                "/stats",
                "must stay private",
                "/setstart",
                "/start",
                "must not be saved",
                "/joinmessage",
                "/other",
                "welcome",
                "/default",
                "/empty",
                "/broadcast",
                "/cancel",
                "/cancel",
            ),
            1,
        ):
            self.msg(mid, body)
        self.assertIsNone(self.job("b3"))
        self.assertIsNone(self.db.settings.find_one())
        self.assertEqual(self.job("d8")["payload"]["message_ids"], [8, 1005])
        self.assertEqual(len(self.calls), 12)
        for i, (method, payload) in enumerate(self.calls):
            self.assertEqual(method, "sendMessage")
            self.assertEqual(payload["parse_mode"], "HTML")
            self.assertNotIn("reply_markup", payload)
            text = payload["text"]
            self.assertRegex(text, r"^<i><b><u>[^<]+</u></b>\n\n\S")
            self.assertTrue(text.endswith("</i>"))
            heading = text.removeprefix("<i><b><u>").split("</u>")[0]
            self.assertEqual(heading, heading.upper())
            self.assertEqual("✨" in text, i in (6, 7, 8, 10))

    def test_cleanup_only_after_fresh_success_and_retry_deletion(self):
        self.msg(1, "/start")
        self.step("maintenance")
        self.fake.flood("sendMessage", 30)
        self.msg(2, "/broadcast")
        self.assertIsNone(self.job("d2"))
        self.assertEqual(self.db.flows.find_one()["reply_id"], 1001)
        self.restart()
        self.step("admin", 30)
        self.assertEqual(self.job("d2")["payload"]["message_ids"], [2, 1001])
        self.fake.flood("deleteMessages", 123456)
        self.step("maintenance")
        self.restart()
        self.assertFalse(self.step("maintenance", 123455))
        self.assertTrue(self.step("maintenance", 1))
        self.assertEqual(self.calls[-1], self.calls[-2])
        self.assertEqual(self.job("d2")["outcome"], "ok")

    def test_unknown_setup_never_arms_broadcast(self):
        self.msg(1, "/start")
        self.fake.script.append(
            ("sendMessage", Outcome("unknown", reason="read_timeout"))
        )
        self.msg(2, "/broadcast")
        self.restart()
        self.msg(3, "private")
        self.assertEqual(self.job(2)["review"]["message_id"], 2)
        self.assertIsNone(self.job(2)["update"])
        self.assertIsNone(self.job("b3"))
        self.assertIsNone(self.job("d2"))
        self.assertEqual(self.db.flows.find_one()["reply_id"], 1001)

    def test_revoked_owner_during_flood(self):
        self.msg(1, "/broadcast")
        self.msg(2, "private")
        self.step("bulk")
        self.fake.flood("sendMessage", 60)
        self.msg(3, "/stats")
        self.bot = Engine(self.db, self.fake, set(), lambda: self.fake.now)
        self.bot.restore_limit()
        self.step("admin", 60)
        self.step("bulk")
        self.assertEqual(self.job(3)["outcome"], "revoked")
        self.assertEqual(self.job("b2")["report_outcome"], "revoked")
        self.assertEqual(self.job("b2")["sent"], 0)
        self.assertEqual(len(self.calls), 3)

    def test_broadcast_report_stays_on_its_page(self):
        self.msg(1, "/broadcast")
        self.msg(2, "news")
        self.step("bulk")
        self.assertEqual(self.db.flows.find_one()["reply_id"], 1002)
        self.msg(3, "/start")
        self.assertEqual(self.job("d3")["payload"]["message_ids"], [3, 1002])
        self.step("bulk")
        self.assertEqual(self.job("b2")["report_outcome"], "superseded")
        self.assertEqual(self.db.flows.find_one()["reply_id"], 1003)
        self.assertFalse(any(m == "editMessageText" for m, _ in self.calls))
        self.msg(4, "/stats")
        self.assertIn("LAST BROADCAST", self.calls[-1][1]["text"])
        self.assertIn("Recipients:</b> 1", self.calls[-1][1]["text"])
        self.assertIn("Delivered:</b> 1", self.calls[-1][1]["text"])

    def test_missing_status_replaced_and_tracked(self):
        self.msg(1, "/broadcast")
        self.msg(2, "news")
        self.step("bulk")
        self.step("bulk")
        self.fake.script.append(
            ("editMessageText", Outcome("permanent", reason="edit_missing"))
        )
        self.step("bulk")
        self.restart()
        self.step("bulk")
        self.assertEqual(self.db.flows.find_one()["reply_id"], 1005)
        self.msg(3, "/start")
        self.assertEqual(self.job("d3")["payload"]["message_ids"], [3, 1005])
        self.assertEqual(sum(m == "copyMessage" for m, _ in self.calls), 1)

    def test_broadcast_file_fallback_repeated_flood_and_restart(self):
        self.msg(1, "/broadcast")
        self.db.users.insert_many([{"_id": 1}, {"_id": 2}])
        fields = {
            "photo": [{"file_id": "thumb"}, {"file_id": "original"}],
            "caption": "🍒 {mention}",
            "caption_entities": [{"type": "bold", "offset": 3, "length": 9}],
            "has_media_spoiler": True,
            "show_caption_above_media": True,
            "reply_markup": {
                "inline_keyboard": [
                    [{"text": "My Link ✚", "url": "https://example.com"}]
                ]
            },
        }
        self.msg(2, "", **fields)
        self.step("bulk")
        self.step("bulk")
        self.fake.script.append(
            ("copyMessage", Outcome("permanent", reason="source_missing"))
        )
        self.step("bulk")
        self.assertEqual(self.job("b2")["offset"], 1)
        self.fake.flood("sendPhoto", 30)
        self.fake.flood("sendPhoto", 90)
        self.step("bulk")
        for wait in (30, 90):
            self.restart()
            self.assertFalse(self.step("bulk", wait - 1))
            self.assertTrue(self.step("bulk", 1))
        self.step("bulk")
        self.step("bulk")
        photos = [p for m, p in self.calls if m == "sendPhoto"]
        self.assertEqual([p["chat_id"] for p in photos], [2, 2, 2, 42])
        self.assertEqual(
            [p["chat_id"] for m, p in self.calls if m == "copyMessage"], [1, 2]
        )
        for photo in photos:
            self.assertEqual(photo["photo"], "original")
            self.assertTrue(photo["has_spoiler"])
            for key in (
                "caption",
                "caption_entities",
                "reply_markup",
                "show_caption_above_media",
            ):
                self.assertEqual(photo[key], fields[key])
        self.assertEqual(self.job("b2")["sent"], 3)
        self.assertIsNone(self.job("b2")["record"])

    def test_bot_identity_survives_wait_without_repeat_lookup(self):
        self.msg(1, "/setstart")
        self.msg(2, "Hello {bot_mention}")
        self.fake.script.append(
            ("getMe", Outcome("ok", {"first_name": "A", "username": "B"}))
        )
        self.msg(3, "/start", 88)
        self.fake.flood("sendMessage", 10)
        self.step("user")
        self.restart()
        self.step("user", 10)
        self.assertEqual(self.calls[-1], self.calls[-2])
        self.assertEqual(sum(m == "getMe" for m, _ in self.calls), 1)
        self.assertEqual(self.job(3)["outcome"], "ok")

    def test_uncertain_approval_needs_evidence_before_retry(self):
        self.bot.accept(join())
        self.fake.script.extend(
            [
                ("approveChatJoinRequest", Outcome("retry", reason="read_timeout")),
                ("getChatMember", Outcome("permanent", reason="permission")),
            ]
        )
        self.step("join")
        self.step("join")
        self.restart()
        self.assertFalse(self.step("join", LEASE + 1))
        self.assertEqual(self.job(1)["outcome"], "unknown")
        self.assertEqual(self.job(1)["review"]["user_id"], 51)
        self.assertNotIn("expires", self.job(1))
        self.assertEqual(len(self.calls), 2)

    def test_cancel_fallback_during_flood_with_concurrent_recovery(self):
        self.msg(1, "/broadcast")
        self.msg(2, "", video={"file_id": "video1"})
        self.step("bulk")
        self.fake.script.append(
            ("copyMessage", Outcome("permanent", reason="source_missing"))
        )
        self.step("bulk")
        self.fake.flood("sendVideo", 30)
        self.step("bulk")
        self.msg(3, "/cancel")
        self.restart()
        self.fake.now += 30
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(self.bot.step, ["bulk"] * 4))
        self.step("admin")
        self.restart()
        self.assertFalse(self.step("bulk", LEASE + 1))
        self.assertEqual(sum(m == "sendVideo" for m, _ in self.calls), 1)
        self.assertEqual(self.job("b2")["sent"], 0)
        self.assertTrue(self.job("b2")["cancel"])
        self.assertEqual(self.job("b2")["status"], "done")

    def test_concurrent_retry_resumes_only_the_throttled_recipient(self):
        self.msg(1, "/broadcast")
        self.db.users.insert_many([{"_id": 1}, {"_id": 2}])
        self.msg(2, "news")
        self.step("bulk")
        self.step("bulk")
        self.fake.flood("copyMessage", 60)
        self.step("bulk")
        self.restart()
        self.fake.now += 60
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(self.bot.step, ["bulk"] * 6))
        self.step("bulk")
        self.step("bulk")
        self.assertEqual(
            [p["chat_id"] for m, p in self.calls if m == "copyMessage"], [1, 2, 2, 42]
        )
        self.assertEqual(self.job("b2")["sent"], 3)
        self.assertEqual(self.job("b2")["status"], "done")
