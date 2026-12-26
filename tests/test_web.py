import os
import unittest
from unittest.mock import Mock, patch

import requests
from pymongo.errors import AutoReconnect

from bot import HEADER, create_app
from settings import Config
from telegram import Transport
from tests.test_engine import join
from tests.test_original import message


class Web(unittest.TestCase):
    def setUp(self):
        self.cfg = Config(
            "fake",
            "mongodb://localhost",
            "joinbot",
            "https://example.org",
            frozenset({42}),
        )
        self.service = Mock(accepting=True)
        self.client = create_app(self.cfg, self.service).test_client()
        self.head = {HEADER: self.cfg.secret}

    def test_accept_and_fail_closed(self):
        item = {"update_id": 1, "message": message()}
        for header in ({}, {HEADER: "wrong"}, {HEADER: "é"}):
            self.assertEqual(
                self.client.post(self.cfg.path, json=item, headers=header).status_code,
                403,
            )
        for data in (
            [],
            {},
            {"update_id": True, "message": message()},
            {"update_id": 3, "message": []},
            {"update_id": 1, "message": {**message(), "photo": [False]}},
            {
                "update_id": 1,
                "message": {**message(), "chat": {"type": "private", "id": 9}},
            },
            {**join(), "message": message()},
        ):
            self.assertEqual(
                self.client.post(
                    self.cfg.path, json=data, headers=self.head
                ).status_code,
                400,
            )
        self.service.engine.accept.assert_not_called()
        self.assertEqual(
            self.client.post(self.cfg.path, json=item, headers=self.head).status_code,
            200,
        )
        self.service.engine.accept.assert_called_once_with(item)
        self.service.engine.accept.side_effect = AutoReconnect("fake-private-value")
        with self.assertLogs("autobot", level="ERROR") as logs:
            self.assertEqual(
                self.client.post(
                    self.cfg.path, json=join(), headers=self.head
                ).status_code,
                503,
            )
        self.assertNotIn("fake-private-value", str(logs.output))
        self.service.accepting = False
        self.assertEqual(
            self.client.post(self.cfg.path, json=item, headers=self.head).status_code,
            503,
        )

    def test_ignore_group_and_health(self):
        data = message()
        data["chat"] = {"type": "group", "id": -1}
        self.client.post(
            self.cfg.path, json={"update_id": 7, "message": data}, headers=self.head
        )
        self.service.engine.accept.assert_not_called()
        self.service.healthy.return_value = False
        self.assertEqual(self.client.get("/health").status_code, 503)
        self.service.healthy.return_value = True
        self.assertEqual(self.client.get("/health").json, {"ok": True})

    def test_owner_lists_merge_and_deduplicate(self):
        env = {
            "OWNER": " 1, 2,1, ,",
            "OWNER_ID": "2,3",
            "OWNER_IDS": "4, 5",
            "OWNER_0": "6",
            "OWNER_3": " 7,8",
            "OWNER_9999999999999999999": "9,10",
            "OWNER_004": "11, 12",
            "ADMIN_IDS": "13",
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(Config.read().admins, frozenset(range(1, 13)))

    def test_old_variables_and_similar_names_grant_nothing(self):
        names = (
            "ADMIN_ID",
            "ADMIN_IDS",
            "ADMIN_IDS_2",
            "ADMIN_IDS_3",
            "ADMIN",
            "OWNER_",
            "OWNER_ID_2",
            "OWNER_1_EXTRA",
            "OWNER_NAME",
            "OWNER1",
        )
        with patch.dict(os.environ, dict.fromkeys(names, "42"), clear=True):
            self.assertFalse(Config.read().admins)

    def test_many_owners_and_invalid_values(self):
        ids = range(5000000001, 5000001001)
        raw = ",".join(map(str, ids)) + ",0,-2,bad,1.2,9007199254740992"
        with patch.dict(os.environ, {"OWNER_81": raw}, clear=True):
            with self.assertLogs("autobot", level="WARNING") as logs:
                self.assertEqual(Config.read().admins, frozenset(ids))
            self.assertNotIn("5000000001", str(logs.output))

    def test_connect_vs_read_timeout_and_reuse(self):
        api = Transport("fake")
        with patch(
            "requests.Session.post",
            side_effect=[
                requests.ConnectTimeout(),
                requests.ReadTimeout(),
                requests.ReadTimeout(),
            ],
        ) as call:
            self.assertEqual(api("sendMessage", {}).kind, "retry")
            self.assertEqual(api("copyMessage", {}).kind, "unknown")
            self.assertEqual(api("getWebhookInfo", {}).kind, "retry")
            self.assertEqual(len(api.sessions), 1)
            self.assertFalse(call.call_args.kwargs["allow_redirects"])
        api.close()
