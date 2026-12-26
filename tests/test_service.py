import os
import socket
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import uuid4

import requests
from pymongo import MongoClient

from service import Service
from settings import Config
from telegram import Outcome
from tests.local import URI
from tests.test_engine import join
from tests.test_original import message


def eventually(check, seconds=25):
    limit = time.monotonic() + seconds
    while time.monotonic() < limit:
        try:
            result = check()
            if result:
                return result
        except requests.ConnectionError:
            pass
        time.sleep(0.1)
    raise AssertionError("deadline exceeded")


@unittest.skipUnless(
    os.getenv("AUTOBOT_TEST_REPLICA") == "1", "run python -m tests.local"
)
class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.client = MongoClient(URI)
        self.db = self.client["test_" + uuid4().hex]
        self.cfg = Config(
            "test-token", URI, self.db.name, "https://test.invalid", frozenset({42})
        )

    def tearDown(self):
        self.client.drop_database(self.db.name)
        self.client.close()

    def test_revoke_old_menus(self):
        service = Service(self.cfg)
        service.initialize()
        try:
            self.db.runtime.insert_one({"_id": "owner_menus", "ids": [42, 66]})
            service.setup()
            stale = self.db.jobs.find_one({"method": "deleteMyCommands"})
            self.assertEqual(stale["payload"]["scope"], {"type": "chat", "chat_id": 66})
            owner = self.db.jobs.find_one({"_id": "menu-42"})
            self.assertEqual(len(owner["payload"]["commands"]), 8)
        finally:
            service.stop()

    def test_leader_and_registration(self):
        calls = []

        class FakeTransport:
            def __init__(self, token):
                pass

            def __call__(self, method, payload):
                calls.append((method, payload))
                if method == "getWebhookInfo":
                    prior = next((p for m, p in calls if m == "setWebhook"), {})
                    return Outcome("ok", prior)
                return Outcome(
                    "ok",
                    True if method == "approveChatJoinRequest" else {"message_id": 900},
                )

            def close(self):
                pass

        a, b = Service(self.cfg), Service(self.cfg)
        with patch("service.Transport", FakeTransport):
            try:
                a.start()
                eventually(lambda: a.active() and a.healthy())
                b.start()
                eventually(b.healthy)
                self.assertFalse(b.active())
                eventually(
                    lambda: (
                        self.db.jobs.count_documents(
                            {"lane": "maintenance", "status": "done"}
                        )
                        == 3
                    )
                )
                self.assertEqual(sum(m == "setWebhook" for m, p in calls), 1)
                self.assertFalse(
                    next(
                        p["drop_pending_updates"] for m, p in calls if m == "setWebhook"
                    )
                )
                self.assertEqual(
                    sorted(
                        len(p["commands"]) for m, p in calls if m == "setMyCommands"
                    ),
                    [1, 8],
                )
                a.stop()
                eventually(b.active)
                b.engine.accept(join())
                eventually(lambda: self.db.jobs.find_one({"_id": 1, "approved": True}))
                eventually(lambda: sum(m == "getWebhookInfo" for m, p in calls) == 2)
                self.assertEqual(sum(m == "setWebhook" for m, p in calls), 1)
                self.assertEqual(
                    sum(m == "approveChatJoinRequest" for m, p in calls), 1
                )
            finally:
                if not a.stop_event.is_set():
                    a.stop()
                b.stop()
        self.assertTrue(all(not t.is_alive() for t in a.threads + b.threads))

    def test_gunicorn_real_http_and_shutdown(self):
        # An existing shared cooldown prevents any external request from this process.
        self.db.runtime.insert_one({"_id": "telegram", "until": time.time() + 86400})
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        environment = dict(
            os.environ,
            PORT=str(port),
            BOT_TOKEN=self.cfg.token,
            MONGODB_URI=URI,
            MONGODB_DB=self.cfg.database,
            RENDER_EXTERNAL_URL=self.cfg.public_url,
            OWNER_IDS="42",
        )
        base = f"http://127.0.0.1:{port}"
        proc = subprocess.Popen(
            [sys.executable, "main.py"], env=environment, stderr=subprocess.PIPE
        )
        try:
            eventually(lambda: requests.get(base + "/health", timeout=4).ok, 60)

            def post(n):
                return requests.post(
                    base + self.cfg.path,
                    headers={"X-Telegram-Bot-Api-Secret-Token": self.cfg.secret},
                    json={"update_id": n % 4, "message": message(uid=10 + n % 4)},
                    timeout=12,
                ).status_code

            with ThreadPoolExecutor(8) as pool:
                self.assertEqual(list(pool.map(post, range(16))), [200] * 16)
            self.assertEqual(self.db.jobs.count_documents({"lane": "user"}), 4)
            self.assertEqual(
                self.db.jobs.count_documents({"lane": "user", "status": "pending"}), 4
            )
        finally:
            proc.terminate()
            logs = proc.communicate(timeout=35)[1].decode()
            self.assertNotIn(self.cfg.token, logs)
            self.assertNotIn(self.cfg.secret, logs)
            self.assertIn("gthread", logs)
            self.assertEqual(proc.returncode, 0, logs)
