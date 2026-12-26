import unittest

from messages import MEDIA, content, italic, menu, render, saved_record, welcome
from telegram import Limiter, classify
from tests.test_original import message


class Messages(unittest.TestCase):
    def test_welcome(self):
        self.assertEqual(
            welcome(message()["from"]),
            "<i><b><u>WELCOME</u></b>\n\n"
            'Hello, <a href="tg://user?id=42">A&amp;B</a>.\n\n'
            "I approve join requests automatically. Add me as an administrator "
            "in your channel or group and allow me to invite users.</i>",
        )
        self.assertEqual(italic(italic("a")), italic("a"))
        self.assertEqual(
            menu(), [{"command": "start", "description": "Hᴇʟʟᴏ Wᴏʀʟᴅ ✨"}]
        )
        self.assertEqual(
            {c["command"] for c in menu(True)},
            {
                "start",
                "setstart",
                "default",
                "joinmessage",
                "empty",
                "broadcast",
                "stats",
                "cancel",
            },
        )
        self.assertEqual(len(menu(True)), 8)

    def test_media_copy_and_fallback(self):
        for kind in [*MEDIA, "text"]:
            for key in ("start_message", "join_message"):
                with self.subTest(kind=kind, key=key):
                    m = message("✨hi")
                    m["entities"] = [{"type": "bold", "offset": 0, "length": 1}]
                    m["reply_markup"] = {
                        "inline_keyboard": [
                            [{"text": "Go", "url": "https://example.com"}]
                        ]
                    }
                    if kind != "text":
                        m["caption"] = m.pop("text")
                        m["caption_entities"] = m.pop("entities")
                        m[kind] = {"file_id": "f"}
                        if kind == "photo":
                            m[kind] = [{"file_id": "smaller"}, m[kind]]
                        if kind == "animation":
                            m["document"] = {"file_id": "bad"}
                    record = saved_record(key, m)
                    for fallback in (False, True):
                        method, payload = content(
                            record, 9, m["from"], {}, {}, fallback
                        )
                        self.assertEqual(payload["reply_markup"], m["reply_markup"])
                        if not fallback:
                            self.assertEqual(
                                (method, payload["message_id"]), ("copyMessage", 1)
                            )
                        else:
                            self.assertEqual(method, MEDIA.get(kind, "sendMessage"))
                            self.assertEqual(
                                payload[kind], "f" if kind != "text" else "✨hi"
                            )
                            self.assertIn(
                                "entities" if kind == "text" else "caption_entities",
                                payload,
                            )

    def test_template_entities(self):
        entities = [
            {"type": "bold", "offset": 0, "length": 12},
            {
                "type": "custom_emoji",
                "offset": 12,
                "length": 2,
                "custom_emoji_id": "987",
            },
        ]
        body, meta = render(
            "😀 {mention}🎁", entities, {"id": 2, "first_name": "🐱"}, {}, {}
        )
        self.assertEqual(body, "😀 🐱🎁")
        self.assertEqual(
            [(e["offset"], e["length"]) for e in meta["entities"]],
            [(0, 5), (3, 2), (5, 2)],
        )
        body, meta = render(
            "{chat} {bot_mention}",
            [],
            message()["from"],
            {"title": "<a>"},
            {"first_name": "A&B", "username": "bot"},
        )
        self.assertEqual(body, '&lt;a&gt; <a href="https://t.me/bot">A&amp;B</a>')

    def test_rate_and_errors(self):
        for n in [1, 10, 30, 60, 300, 3600, 86400]:
            for data, code, header in [
                ({"parameters": {"retry_after": n}}, 200, None),
                ({}, 429, str(n)),
                ({"description": f"Too Many Requests: retry after {n}"}, 429, None),
            ]:
                self.assertEqual(classify("sendMessage", data, code, header).wait, n)
        self.assertEqual(classify("copyMessage", {}, 502).kind, "unknown")
        self.assertEqual(classify("sendPhoto", {"ok": False}, 500).kind, "retry")
        self.assertEqual(classify("sendMessage", {}, 401).reason, "authentication")
        gate = Limiter(lambda: 1)
        gate.block(301)
        self.assertEqual(gate.reserve("copyMessage", 43), 301)

    def test_repeated_flood_formats_and_confirmed_send(self):
        for desc in ("FLOOD_WAIT_86401", "FloodWait: 86401", "retry after 86401"):
            result = classify("deleteMessages", {"description": desc}, 400)
            self.assertEqual((result.kind, result.wait), ("flood", 86401))
        data = {"ok": True, "result": {"message_id": 123}}
        self.assertEqual(classify("copyMessage", data, 200, "30").kind, "ok")
        self.assertEqual(classify("copyMessage", {}, 503, "30").kind, "unknown")

    def test_exact_api_delay_and_uncertain_gateway(self):
        rejection = {
            "ok": False,
            "parameters": {"retry_after": 72},
            "description": "retry after 75",
        }
        for method in ("sendPhoto", "copyMessage", "editMessageText", "deleteMessages"):
            self.assertEqual(classify(method, rejection, 429, "120").wait, 72)
        for method in ("copyMessage", "sendMessage"):
            reply = classify(method, {"description": "retry after 30"}, 503)
            self.assertEqual(reply.kind, "unknown")
