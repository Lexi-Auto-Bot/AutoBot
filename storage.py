"""MongoDB inbox, fenced job claims and shared retry scheduling."""

import logging
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from pymongo import ReturnDocument
from pymongo.errors import AutoReconnect
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

from telegram import Limiter, Outcome, backoff, classify, sending

log = logging.getLogger("autobot")
YEAR = 365 * 86400
LEASE = 90
MAJORITY = WriteConcern(w="majority", wtimeout=5000)


class Deferred(Exception):
    """The current claim ended or was superseded."""


def utc(seconds):
    return datetime.fromtimestamp(seconds, UTC)


def inc(db, session, **counts):
    db.stats.update_one(
        {"_id": "global"},
        {"$inc": counts, "$currentDate": {"updated_at": True}},
        upsert=True,
        session=session,
    )


def register(db, session, uid, when):
    # Keep the original fixed lifetime, including re-registration during TTL monitor lag.
    db.users.update_one(
        {"_id": uid},
        [
            {
                "$set": {
                    "created_at": {
                        "$cond": [
                            {
                                "$lte": [
                                    {"$ifNull": ["$created_at", utc(0)]},
                                    when - timedelta(days=365),
                                ]
                            },
                            when,
                            "$created_at",
                        ]
                    }
                }
            }
        ],
        upsert=True,
        session=session,
    )


def job(key, lane, now, **fields):
    return dict(
        _id=key,
        lane=lane,
        status="pending",
        stage="new",
        due=now,
        accepted=now,
        **fields,
    )


def finish(now, outcome="ok", **fields):
    state = dict(
        status="done",
        outcome=outcome,
        stage="done",
        due=None,
        claim=None,
        flight=None,
        update=None,
        reply=None,
        record=None,
        **fields,
    )
    if outcome != "unknown" and not fields.get("unresolved"):
        state["expires"] = utc(now + 7 * 86400)
    return state


class Queue:
    def __init__(self, db, send, admins, clock=time.time):
        self.db = db.with_options(write_concern=MAJORITY)
        self.send = send
        self.admins = frozenset(admins)
        self.clock = clock
        self.started = clock()
        self.gate = Limiter(clock)
        self.realtime = clock is time.time
        self.wake = lambda lane: None
        self.enabled = lambda: True

    def initialize(self):
        db = self.db
        hello = db.client.admin.command("hello")
        if not hello.get("setName") and hello.get("msg") != "isdbgrid":
            raise RuntimeError("MongoDB transactions require a replica set or mongos")
        db.users.create_index(
            "created_at", expireAfterSeconds=YEAR, name="user_id_retention_365d"
        )
        db.jobs.create_index([("lane", 1), ("status", 1), ("due", 1), ("_id", 1)])
        db.jobs.create_index(
            [("lane", 1), ("owner", 1), ("status", 1)],
            partialFilterExpression={"lane": "bulk"},
        )
        for collection in (db.jobs, db.flows):
            collection.create_index("expires", expireAfterSeconds=0)
        # Create the collection outside transactions, including on older Atlas deployments.
        db.pages.create_index([("task", 1), ("part", 1)], unique=True)
        self.restore_limit()

    def restore_limit(self):
        self.gate.block(
            (self.db.runtime.find_one({"_id": "telegram"}) or {}).get("until", 0)
        )

    def transaction(self, work):
        with self.db.client.start_session() as session:
            return session.with_transaction(
                work, read_concern=ReadConcern("snapshot"), write_concern=MAJORITY
            )

    def accept(self, update):
        mid = update["update_id"]
        msg = update.get("message")
        if msg:
            uid = msg["from"]["id"]
            lane = "admin" if uid in self.admins else "user"
        else:
            lane = "join"
        now = self.clock()
        item = job(mid, lane, now, update=update)
        # Sort a burst of related inputs by Telegram update ID, not request completion time.
        if lane == "admin":
            item["due"] = int(now * 5) / 5 + 0.2
        result = self.db.jobs.update_one(
            {"_id": mid}, {"$setOnInsert": item}, upsert=True
        )
        if result.matched_count:
            # A no-op upsert on a concurrent retry need not wait for the first writer.
            prior = self.db.jobs.with_options(
                read_concern=ReadConcern("majority")
            ).find_one({"_id": mid}, {"_id": 1})
            if prior is None:
                raise AutoReconnect("Inbox durability not yet established")
        log.debug("webhook lane=%s duplicate=%s", lane, result.matched_count == 1)
        self.wake(lane)
        return lane

    def claim(self, lane):
        now = self.clock()
        return self.db.jobs.find_one_and_update(
            {"lane": lane, "status": "pending", "due": {"$lte": now}},
            {"$set": {"due": now + LEASE, "claim": uuid4().hex}},
            sort=[("due", 1), ("_id", 1)],
            return_document=ReturnDocument.AFTER,
        )

    def patch(self, item, session=None, guard=None, **values):
        if values.get("outcome") == "unknown" and item.get("update"):
            # Keep only identifiers for private reconciliation, never the message body.
            update = item["update"]
            data = update.get("message") or update["chat_join_request"]
            values["review"] = {
                "stage": item["stage"],
                "chat_id": data["chat"]["id"],
                "user_id": data["from"]["id"],
                "message_id": data.get("message_id"),
                "source": (item.get("record") or {}).get("source_message_id"),
            }
        query = {
            "_id": item["_id"],
            "claim": item["claim"],
            "status": "pending",
            **(guard or {}),
        }
        if item["lane"] == "bulk" and (
            "offset" in values or values.get("stage") == "copy"
        ):
            row = self.db.jobs.find_one_and_update(
                query,
                {"$set": values},
                projection={"cancel": 1},
                session=session,
                return_document=ReturnDocument.AFTER,
            )
            if row is None:
                raise Deferred()
            values["cancel"] = row["cancel"]
        elif not self.db.jobs.update_one(
            query, {"$set": values}, session=session
        ).matched_count:
            raise Deferred()
        if session is None:
            item.update(values)
        return values

    def park(self, item, due, **values):
        self.patch(item, due=due, claim=None, flight=None, **values)
        raise Deferred()

    def call(self, item, method, payload):
        # A process died between dispatch and a durable result. Never recopy blindly.
        if item.get("flight"):
            if item["flight"] != method:
                raise RuntimeError("inconsistent operation checkpoint")
            if sending(method):
                return Outcome("unknown", reason="interrupted_send")
            if method == "approveChatJoinRequest":
                return Outcome("verify", reason="interrupted_approval")
        if not self.enabled():
            self.park(item, self.clock())
        due = self.gate.reserve(method, payload.get("chat_id"))
        if (
            due
            and self.realtime
            and self.gate.until <= self.clock()
            and due - self.clock() <= 0.041
        ):
            # A single short pacing slot costs less than a release, re-claim and page read.
            time.sleep(max(0, due - self.clock()))
            due = self.gate.reserve(method, payload.get("chat_id"))
        if due:
            self.park(item, due)
        sensitive = sending(method) or method == "approveChatJoinRequest"
        if sensitive:
            guard = (
                {"cancel": {"$ne": True}}
                if item["lane"] == "bulk" and item["stage"] != "report"
                else None
            )
            self.patch(item, guard=guard, flight=method, due=self.clock() + LEASE)
        if not self.enabled() or self.gate.until > self.clock():
            self.park(item, max(self.clock(), self.gate.until))
        reply = self.send(method, payload)
        if isinstance(reply, dict):
            reply = classify(method, reply)
        if reply.kind == "flood":
            until = self.gate.block(self.clock() + reply.wait)
            log.warning("rate_limit method=%s wait_s=%s", method, reply.wait)

            # The cooldown and removal of the in-flight marker must commit together.
            def save(s):
                self.db.runtime.update_one(
                    {"_id": "telegram"},
                    {"$max": {"until": until}},
                    upsert=True,
                    session=s,
                )
                self.patch(
                    item, s, due=until, claim=None, flight=None, flood_until=until
                )

            self.transaction(save)
            raise Deferred()
        if reply.kind == "retry":
            attempt = item.get("attempt", 0)
            log.warning(
                "retry method=%s reason=%s attempt=%s",
                method,
                reply.reason,
                attempt + 1,
            )
            if method == "approveChatJoinRequest" and reply.reason in (
                "transport",
                "read_timeout",
            ):
                return Outcome("verify", reason=reply.reason)
            self.park(item, self.clock() + backoff(attempt), attempt=attempt + 1)
        if reply.kind != "ok":
            log.warning(
                "telegram method=%s outcome=%s reason=%s",
                method,
                reply.kind,
                reply.reason,
            )
        return reply


def show_reply(
    db, session, now, key, uid, source, reply_id, *, command=False, replace=None
):
    """Publish a confirmed reply and enqueue its cleanup in the same transaction."""
    flow = (
        db.flows.find_one({"_id": uid}, {"shown": 1, "reply_id": 1}, session=session)
        or {}
    )
    shown = flow.get("shown", 0)
    previous = flow.get("reply_id")
    obsolete = [source] if command else []
    # An older reply can finish after navigation or after a more recent command.
    current = source > shown or (source == shown and replace and previous == replace)
    if current:
        if previous and previous != replace:
            obsolete.append(previous)
        db.flows.update_one(
            {"_id": uid},
            {
                "$set": {
                    "shown": source,
                    "reply_id": reply_id,
                    "expires": utc(now + 7 * 86400),
                }
            },
            upsert=True,
            session=session,
        )
    else:
        obsolete.append(reply_id)
    if obsolete:
        db.jobs.insert_one(
            job(
                key,
                "maintenance",
                now,
                method="deleteMessages",
                payload={"chat_id": uid, "message_ids": list(dict.fromkeys(obsolete))},
            ),
            session=session,
        )
