"""Executable characterization of the fixed, pre-upgrade revision."""

import os
import subprocess
import types
import unittest
from unittest.mock import Mock, patch

BASE = "de12373077641aa24030cf487111616bf3ad85a8"


def original():
    source = subprocess.check_output(["git", "show", BASE + ":bot.py"])
    old = types.ModuleType("bot")
    with patch.dict(
        os.environ,
        {"MONGODB_URI": "", "BOT_TOKEN": "fake", "ADMIN_IDS": "42"},
        clear=True,
    ):
        exec(compile(source, "original/bot.py", "exec"), old.__dict__)  # noqa: S102 - fixed baseline SHA
    old.start_chat_action = Mock()
    old.tg = Mock(return_value={"ok": True, "result": {"message_id": 90}})
    return old


def message(text="/start", uid=42, mid=1):
    return {
        "chat": {"type": "private", "id": uid},
        "from": {"id": uid, "first_name": "A&B"},
        "message_id": mid,
        "text": text,
        "date": 1700000000,
    }


class Original(unittest.TestCase):
    def setUp(self):
        self.bot = original()
        self.addCleanup(self.bot.http.close)

    def test_menu_and_start(self):
        b = self.bot
        b.start_bot()
        self.assertEqual(
            [c["command"] for c in b.tg.call_args_list[1].args[1]["commands"]],
            [
                "start",
                "setstart",
                "default",
                "joinmessage",
                "empty",
                "broadcast",
                "stats",
                "cancel",
            ],
        )
        b.handle_message(message(uid=23))
        self.assertIn(
            'Hey <a href="tg://user?id=23">A&amp;B</a> 👋',
            b.tg.call_args.args[1]["text"],
        )
        b.tg.reset_mock()
        b.handle_message(message("/stats", uid=23))
        b.tg.assert_not_called()

    def test_original_rejects_broadcast_text(self):
        self.bot.handle_message(message("/broadcast"))
        self.bot.handle_message(message("hello world"))
        self.assertIn("WAITING FOR MESSAGE", self.bot.tg.call_args.args[1]["text"])

    def test_original_acknowledges_failed_processing(self):
        b = self.bot
        b.process_update = Mock(side_effect=RuntimeError("synthetic"))
        with self.assertLogs("joinbot", level="ERROR"):
            response = b.app.test_client().post(
                "/telegram/" + b.WEBHOOK_PATH,
                headers={"X-Telegram-Bot-Api-Secret-Token": b.WEBHOOK_SECRET},
                json={"update_id": 7, "message": message()},
            )
        self.assertEqual(response.status_code, 200)

    def test_original_caps_and_exhausts_wait(self):
        b = self.bot
        b.db = Mock()
        b.db.users.find.return_value = [{"_id": 77}]
        b.mongo_ready = True
        b.tg.return_value = {"ok": False, "parameters": {"retry_after": 3600}}
        b.time = Mock()
        with self.assertLogs("joinbot", level="WARNING"):
            self.assertEqual(b.broadcast_message(42, 9), (0, 1))
        self.assertEqual(b.tg.call_count, 2)
        self.assertEqual(b.time.sleep.call_args_list[0].args, (30,))
