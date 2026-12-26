"""Private commands, join processing and the durable delivery state machine."""

import logging
import time
from hashlib import sha256

import broadcast
import messages as ui
from storage import Deferred, Queue, finish, inc, job, register, show_reply, utc

log = logging.getLogger("autobot")
SETUP_SECONDS = 1800
SETTINGS = {"setstart": "start_message", "joinmessage": "join_message"}


def command_of(msg):
    text = (msg.get("text") or "").strip()
    return (
        text.split(maxsplit=1)[0].split("@", 1)[0].lower().removeprefix("/")
        if text.startswith("/")
        else ""
    )


class Engine(Queue):
    metadata = None

    def step(self, lane):
        item = self.claim(lane)
        if not item:
            return False
        started = time.monotonic()
        try:
            if lane == "bulk":
                broadcast.deliver(self, item)
            elif lane == "join":
                self.join(item)
            elif lane == "maintenance":
                self.maintenance(item)
            else:
                self.message(item)
        except Deferred:
            pass
        finally:
            log.debug(
                "job lane=%s duration_ms=%.1f age_s=%.2f",
                lane,
                (time.monotonic() - started) * 1000,
                self.clock() - item["accepted"],
            )
        return item

    def prepare(self, item, s):
        db = self.db
        msg = item["update"]["message"]
        user = msg["from"]
        uid = user["id"]
        mid = msg["message_id"]
        admin = uid in self.admins
        now = self.clock()
        cmd = command_of(msg)
        if s is not None:
            register(db, s, uid, utc(item["accepted"]))
        if not admin and cmd != "start":
            return self.patch(item, s, **finish(now))
        flow = (db.flows.find_one({"_id": uid}, session=s) or {}) if admin else {}
        if mid <= flow.get("last", 0):
            return self.patch(item, s, **finish(now, "stale"))
        mode = flow.get("mode") if item["accepted"] < flow.get("until", 0) else None
        reply = None
        record = None
        remove_input = (msg.get("text") or "").lstrip().startswith("/")
        # A different command must not leave an invisible input handler active.
        if cmd in ("start", "stats"):
            mode = None
        if cmd == "start":
            if s is not None:
                inc(db, s, starts=1)
            record = db.settings.find_one({"_id": "start_message"}, session=s)
            if not record:
                reply = ui.welcome(user)
        elif cmd in ("setstart", "joinmessage", "broadcast"):
            mode = cmd
            reply = ui.prompt(cmd)
        elif cmd == "cancel":
            cancelled = False
            if not mode or mode == "broadcast":
                cancelled = broadcast.cancel(db, s, uid, now)
            if cancelled:
                reply = ui.card(
                    "Broadcast cancelled",
                    "No new deliveries will start. Check /stats for the final counts.",
                    success=True,
                )
            elif mode:
                reply = ui.card(
                    "Setup cancelled",
                    "Setup has ended. Your saved settings are unchanged.",
                    success=True,
                )
            else:
                reply = ui.card(
                    "No active task",
                    "There is no setup or broadcast in progress to cancel.",
                )
            mode = None
        elif cmd in ("default", "empty"):
            db.settings.delete_one(
                {"_id": "start_message" if cmd == "default" else "join_message"},
                session=s,
            )
            mode = None
            reply = (
                ui.card(
                    "Welcome Reset",
                    "The built-in welcome message will appear on /start.",
                    success=True,
                )
                if cmd == "default"
                else ui.card(
                    "Join Message Disabled",
                    "Join requests will still be approved without a welcome message.",
                    success=True,
                )
            )
        elif cmd == "stats":
            stats = db.stats.find_one({"_id": "global"}, session=s) or {}
            count = db.users.count_documents({}, hint="_id_", session=s)
            reply = ui.analytics(
                stats, count, now - self.started, flow.get("last_report")
            )
        elif mode and remove_input:
            reply = ui.card(
                "Waiting for message",
                "Send the message to broadcast or use /cancel to exit."
                if mode == "broadcast"
                else "Send text or supported media, or use /cancel to exit.",
            )
        elif mode == "broadcast":
            if db.jobs.find_one(
                {
                    "lane": "bulk",
                    "owner": uid,
                    "status": "pending",
                    "stage": {"$ne": "report"},
                },
                session=s,
            ):
                reply = ui.card(
                    "Broadcast in progress",
                    "A broadcast is in progress. Use /cancel to stop it.",
                )
            else:
                broadcast.snapshot(db, s, "b" + str(item["_id"]), msg, now)
            mode = None
        elif mode in SETTINGS:
            saved = ui.saved_record(SETTINGS[mode], msg)
            if saved:
                db.settings.replace_one(
                    {"_id": saved["_id"]}, saved, upsert=True, session=s
                )
                mode = None
                reply = ui.card(
                    "Message saved",
                    "Your saved welcome message will now appear on /start."
                    if saved["_id"] == "start_message"
                    else "Your saved message will be used for future join requests.",
                    success=True,
                )
            else:
                reply = ui.card(
                    "Unsupported Message",
                    "Send text or supported media, or use /cancel to exit.",
                )
        if admin:
            db.flows.update_one(
                {"_id": uid},
                {
                    "$set": {
                        "last": mid,
                        "mode": mode,
                        "until": item["accepted"] + SETUP_SECONDS if mode else 0,
                        "expires": utc(now + 7 * 86400),
                    }
                },
                upsert=True,
                session=s,
            )
        if reply is None and record is None:
            return self.patch(item, s, **finish(now))
        return self.patch(
            item,
            s,
            stage="reply",
            reply=reply,
            record=record,
            remove_input=remove_input,
            register_after=s is None,
        )

    def message(self, item):
        msg = item["update"]["message"]
        uid = msg["from"]["id"]
        cmd = command_of(msg)
        if item["lane"] == "admin" and uid not in self.admins and cmd != "start":
            # Owner IDs may change while a privileged reply is parked.
            self.patch(
                item,
                **finish(self.clock(), "unknown" if item.get("flight") else "revoked"),
            )
            return
        if item["stage"] == "new":
            if item["lane"] == "admin" and cmd == "stats":
                action = job(
                    "a" + str(item["_id"]),
                    "maintenance",
                    self.clock(),
                    method="sendChatAction",
                    payload={"chat_id": uid, "action": "typing"},
                    parent=item["_id"],
                    parent_claim=item["claim"],
                )
                action["due"] += 0.8
                self.db.jobs.update_one(
                    {"_id": action["_id"]}, {"$setOnInsert": action}, upsert=True
                )
                self.wake("maintenance")
            if item["lane"] == "user" and cmd == "start" and uid not in self.admins:
                # Public /start originally replied before registration. Its durable reply
                # stage lets the same completion transaction handle crash recovery.
                self.prepare(item, None)
            else:
                item.update(self.transaction(lambda s: self.prepare(item, s)))
            if item["lane"] == "admin" and (
                cmd == "cancel" or (item["status"] == "done" and not cmd)
            ):
                self.wake("bulk")
            if item["status"] == "done":
                return
        if item.get("record"):
            reply = self.saved(item, uid, msg["from"], {})
        else:
            reply = self.call(
                item,
                "sendMessage",
                {"chat_id": uid, "parse_mode": "HTML", "text": item["reply"]},
            )

        def complete(s):
            if item.get("register_after"):
                register(self.db, s, uid, utc(item["accepted"]))
                inc(self.db, s, starts=1)
            if reply.kind == "ok":
                show_reply(
                    self.db,
                    s,
                    self.clock(),
                    "d" + str(item["_id"]),
                    uid,
                    msg["message_id"],
                    reply.value["message_id"],
                    command=item["remove_input"],
                )
            elif cmd in (*SETTINGS, "broadcast"):
                # A rejected or ambiguous setup prompt must never arm a hidden broadcast.
                self.db.flows.update_one(
                    {"_id": uid, "last": msg["message_id"]},
                    {"$set": {"mode": None, "until": 0}},
                    session=s,
                )
            return self.patch(
                item, s, **finish(self.clock(), reply.kind, reason=reply.reason)
            )

        item.update(self.transaction(complete))
        if reply.kind == "ok":
            self.wake("maintenance")

    def saved(self, item, target, user, chat):
        record = item["record"]
        template = record.get("text") or record.get("caption") or ""
        if item.get("flight"):
            return self.call(item, item["flight"], {})
        metadata = item.get("bot_identity") or self.metadata
        if "{bot_mention}" in template and not metadata:
            reply = self.call(item, "getMe", {})
            if reply.kind != "ok":
                return reply
            self.metadata = metadata = reply.value
        if "{bot_mention}" in template and not item.get("bot_identity"):
            # Keep this render stable when the API call must resume in a fresh process.
            self.patch(
                item,
                bot_identity={
                    k: metadata[k] for k in ("first_name", "username") if k in metadata
                },
            )
        method, payload = ui.content(
            record, target, user, chat, metadata or {}, item.get("fallback", False)
        )
        reply = self.call(item, method, payload)
        if (
            method == "copyMessage"
            and reply.reason == "source_missing"
            and (record.get("file_id") or record.get("text"))
        ):
            self.park(item, self.clock(), fallback=True)
        return reply

    def join(self, item):
        req = item["update"]["chat_join_request"]
        user, chat = req["from"], req["chat"]
        uid = user["id"]
        now = self.clock()
        if item["stage"] == "new":

            def begin(s):
                inc(self.db, s, requests=1)
                saved = self.db.settings.find_one({"_id": "join_message"}, session=s)
                known = bool(
                    saved
                    and self.db.users.find_one({"_id": uid}, {"_id": 1}, session=s)
                )
                early = bool(
                    saved
                    and not known
                    and req.get("user_chat_id")
                    and now < req["date"] + 300
                )
                return self.patch(
                    item,
                    s,
                    record=saved,
                    stage="contact" if early else "approve",
                    later=bool(saved and not early),
                    welcome="pending" if saved else "disabled",
                )

            item.update(self.transaction(begin))
        if item["stage"] == "contact":
            if self.clock() >= req["date"] + 300 and not item.get("flight"):
                self.patch(item, stage="approve", later=True)
            else:
                result = self.saved(item, req["user_chat_id"], user, chat)
                self.patch(
                    item, stage="approve", welcome=result.kind, flight=None, attempt=0
                )
        args = {"chat_id": chat["id"], "user_id": uid}
        if item["stage"] == "approve":
            result = self.call(item, "approveChatJoinRequest", args)
            if result.kind == "verify":
                self.patch(
                    item, stage="verify", flight=None, verify_reason=result.reason
                )
            else:
                self.approval(
                    item, result.kind == "ok" and result.value is True, result.reason
                )
        if item["stage"] == "verify":
            result = self.call(item, "getChatMember", args)
            member = result.value or {}
            joined = (
                member.get("status") in ("creator", "administrator", "member")
                or member.get("is_member") is True
            )
            if result.kind == "ok" and joined:
                self.approval(item, True, "membership_confirmed")
            elif result.kind != "ok" or item["verify_reason"] == "absent_or_member":
                self.approval(
                    item, False, "absent" if result.kind == "ok" else "unverified"
                )
            else:
                self.park(item, self.clock() + 2, stage="approve")
        if item["stage"] == "after":
            # The temporary contact ID is invalid once Telegram processes the request.
            result = self.saved(item, uid, user, chat)
            self.patch(item, **finish(self.clock(), result.kind, welcome=result.kind))

    def approval(self, item, ok, reason):
        def commit(s):
            if reason != "unverified":
                inc(self.db, s, **({"approved": 1} if ok else {"failed": 1}))
            values = {"approved": ok, "approval_reason": reason}
            if ok and item["later"]:
                values.update(stage="after", flight=None, attempt=0)
            else:
                outcome = (
                    "unknown"
                    if item["welcome"] == "unknown" or reason == "unverified"
                    else ("ok" if ok else "permanent")
                )
                values.update(finish(self.clock(), outcome))
                if item["welcome"] == "pending":
                    values["welcome"] = "not_sent"
            return self.patch(item, s, **values)

        item.update(self.transaction(commit))
        log.debug(
            "approval confirmed=%s age_s=%.2f", ok, self.clock() - item["accepted"]
        )

    def maintenance(self, item):
        method = item["method"]
        payload = item["payload"]
        # Native actions expire when the parent claim completes, even after FloodWait.
        if method == "sendChatAction" and (
            payload["chat_id"] not in self.admins
            or self.clock() > item["accepted"] + 5
            or not self.db.jobs.find_one(
                {
                    "_id": item["parent"],
                    "claim": item["parent_claim"],
                    "stage": "new",
                    "status": "pending",
                },
                {"_id": 1},
            )
        ):
            self.patch(item, **finish(self.clock(), "obsolete", payload=None))
            return
        if method in ("getWebhookInfo", "setWebhook"):
            cfg = self.config
            desired = cfg.public_url + cfg.path
            fingerprint = sha256(desired.encode()).hexdigest()
            allowed = ["message", "chat_join_request"]
            if method == "getWebhookInfo":
                info = self.call(item, method, {})
                marker = self.db.runtime.find_one({"_id": "webhook"})
                if info.kind != "ok":
                    self.patch(
                        item, **finish(self.clock(), info.kind, reason=info.reason)
                    )
                    return
                if (
                    marker
                    and marker.get("fingerprint") == fingerprint
                    and info.value.get("url") == desired
                    and set(info.value.get("allowed_updates", [])) == set(allowed)
                ):
                    self.patch(item, **finish(self.clock()))
                    return
                self.patch(item, method="setWebhook")
                method = "setWebhook"
            payload = {
                "url": desired,
                "secret_token": cfg.secret,
                "allowed_updates": allowed,
                "drop_pending_updates": False,
                "max_connections": 4,
            }
        if method == "deleteMyCommands" and payload["scope"]["chat_id"] in self.admins:
            self.patch(item, **finish(self.clock(), "superseded", payload=None))
            return
        if method == "setMyCommands":
            scope = payload.get("scope", {})
            if scope and scope["chat_id"] not in self.admins:
                self.patch(item, **finish(self.clock(), "revoked", payload=None))
                return
        reply = self.call(item, method, payload)
        if method == "deleteMyCommands" and reply.kind == "ok":
            self.db.runtime.update_one(
                {"_id": "owner_menus"}, {"$pull": {"ids": payload["scope"]["chat_id"]}}
            )
        if method == "setWebhook" and reply.kind == "ok":
            self.db.runtime.update_one(
                {"_id": "webhook"}, {"$set": {"fingerprint": fingerprint}}, upsert=True
            )
            log.info("webhook configured")
        self.patch(
            item, **finish(self.clock(), reply.kind, payload=None, reason=reply.reason)
        )
