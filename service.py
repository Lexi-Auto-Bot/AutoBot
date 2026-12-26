"""Gunicorn worker lifecycle. Only the elected process dispatches Telegram operations."""

import logging
import platform
import resource
import threading
import time
from uuid import uuid4

import pymongo
from pymongo import MongoClient
from pymongo.errors import DuplicateKeyError, PyMongoError

from engine import Engine
from messages import menu
from storage import job
from telegram import Transport

log = logging.getLogger("autobot")
LANES = ("join", "admin", "user", "bulk", "maintenance")


class Service:
    def __init__(self, config):
        self.config = config
        self.instance = uuid4().hex
        self.stop_event = threading.Event()
        self.events = {lane: threading.Event() for lane in LANES}
        self.threads = []
        self.accepting = False
        self.deadline = 0
        self.client = self.engine = self.transport = None

    def start(self):
        if self.threads:
            return
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
        )
        log.info(
            "starting python=%s pymongo=%s", platform.python_version(), pymongo.version
        )
        self.transport = Transport(self.config.token)
        self.threads = [
            threading.Thread(target=self.supervise, name="supervisor", daemon=True)
        ]
        self.threads.extend(
            threading.Thread(target=self.work, args=(lane,), daemon=True, name=lane)
            for lane in LANES
        )
        for thread in self.threads:
            thread.start()

    def initialize(self):
        cfg = self.config
        cfg.validate()
        if not cfg.admins:
            log.warning("Owner commands disabled, no valid IDs configured")
        if self.client is None:
            self.client = MongoClient(
                cfg.uri,
                maxPoolSize=14,
                minPoolSize=0,
                connectTimeoutMS=3500,
                serverSelectionTimeoutMS=4500,
                waitQueueTimeoutMS=2000,
                socketTimeoutMS=10000,
                maxIdleTimeMS=60000,
                appname="AutoBot",
                retryWrites=True,
            )
        engine = Engine(self.client[cfg.database], self.transport, cfg.admins)
        engine.initialize()
        engine.enabled = self.active
        engine.wake = lambda lane: self.events[lane].set()
        engine.config = cfg
        self.engine = engine
        self.accepting = True

    def active(self):
        return time.time() < self.deadline and not self.stop_event.is_set()

    def elect(self):
        now = time.time()
        try:
            result = self.engine.db.runtime.update_one(
                {
                    "_id": "dispatcher",
                    "$or": [{"owner": self.instance}, {"until": {"$lte": now}}],
                },
                {"$set": {"owner": self.instance, "until": now + 45}},
                upsert=True,
            )
        except DuplicateKeyError:
            return False
        if not result.matched_count and not result.upserted_id:
            return False
        acquired = not self.active()
        if acquired:
            self.engine.restore_limit()
            self.setup()
            log.info("dispatcher acquired, recovering pending work")
        self.deadline = now + 35
        if acquired:
            for event in self.events.values():
                event.set()
        return True

    def setup(self):
        db = self.engine.db
        now = time.time()

        # Only store method names and menu payloads, never webhook credentials.
        def schedule(key, method, payload):
            doc = job(key, "maintenance", now, method=method, payload=payload)
            db.jobs.update_one({"_id": key}, {"$setOnInsert": doc}, upsert=True)
            db.jobs.replace_one({"_id": key, "status": "done"}, doc)

        schedule("webhook", "getWebhookInfo", {})
        schedule("menu", "setMyCommands", {"commands": menu()})
        # Remove previously published chat overrides when an owner is revoked.
        prior = db.runtime.find_one({"_id": "owner_menus"}) or {}
        owners = set(prior.get("ids", [])) | set(self.config.admins)
        if not prior:
            for row in db.jobs.find({"_id": {"$regex": "^menu-[0-9]+$"}}, {"_id": 1}):
                owners.add(int(row["_id"][5:]))
        if owners:
            db.runtime.update_one(
                {"_id": "owner_menus"},
                {"$addToSet": {"ids": {"$each": sorted(owners)}}},
                upsert=True,
            )
        for owner in sorted(owners - self.config.admins):
            schedule(
                f"revoke-menu-{owner}",
                "deleteMyCommands",
                {"scope": {"type": "chat", "chat_id": owner}},
            )
        for owner in sorted(self.config.admins):
            schedule(
                f"menu-{owner}",
                "setMyCommands",
                {"commands": menu(True), "scope": {"type": "chat", "chat_id": owner}},
            )

    def supervise(self):
        delay = 1
        cycles = 0
        while not self.stop_event.is_set():
            try:
                if not self.accepting:
                    self.initialize()
                primary = self.elect()
                delay = 1
                cycles += 1
                if cycles % 20 == 0:
                    usage = resource.getrusage(resource.RUSAGE_SELF)
                    log.info(
                        "runtime leader=%s peak_kib=%d cpu_s=%.1f",
                        primary,
                        usage.ru_maxrss,
                        usage.ru_utime + usage.ru_stime,
                    )
                self.stop_event.wait(15 if primary else 3)
            except Exception as exc:  # noqa: BLE001 - isolate workers and redact exception text
                log.error("startup or lease failure type=%s", type(exc).__name__)
                self.stop_event.wait(delay)
                delay = min(30, delay * 2)

    def work(self, lane):
        event = self.events[lane]
        delay = 1
        while not self.stop_event.is_set():
            event.clear()
            if not self.active():
                event.wait(15)
                continue
            try:
                # Leave queued items untouched during a shared cooldown. Owners can
                # still commit cancellation immediately, even when replies must wait.
                remaining = self.engine.gate.until - time.time()
                if lane != "admin" and remaining > 0:
                    event.wait(min(remaining, threading.TIMEOUT_MAX))
                    continue
                if self.engine.step(lane):
                    delay = 1
                    continue
                row = self.engine.db.jobs.find_one(
                    {"lane": lane, "status": "pending"}, {"due": 1}, sort=[("due", 1)]
                )
                timeout = max(0, row["due"] - time.time()) if row else 60
                event.wait(min(timeout, 60))
            except Exception as exc:  # noqa: BLE001 - isolate workers and redact exception text
                log.error("worker retry lane=%s type=%s", lane, type(exc).__name__)
                self.stop_event.wait(delay)
                delay = min(30, delay * 2)

    def healthy(self):
        if (
            not self.accepting
            or self.stop_event.is_set()
            or not all(t.is_alive() for t in self.threads)
        ):
            return False
        try:
            with pymongo.timeout(1.5):
                self.client.admin.command("ping")
            return True
        except PyMongoError:
            return False

    def stop(self):
        self.accepting = False
        self.stop_event.set()
        for event in self.events.values():
            event.set()
        deadline = time.monotonic() + 20
        for thread in self.threads:
            thread.join(timeout=max(0, deadline - time.monotonic()))
        if self.engine and not any(t.is_alive() for t in self.threads):
            try:
                with pymongo.timeout(2):
                    self.engine.db.runtime.delete_one(
                        {"_id": "dispatcher", "owner": self.instance}
                    )
            except PyMongoError:
                log.warning("dispatcher lease will expire")
        if self.transport:
            self.transport.close()
        if self.client:
            self.client.close()
