"""Microbenchmark with real, ephemeral MongoDB and synthetic Telegram replies."""

import json
import math
import os
import resource
import statistics
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from bson import encode
from pymongo import MongoClient, monitoring

from tests.local import URI
from tests.test_original import message, original


class Monitor(monitoring.CommandListener):
    def __init__(self):
        self.times = []
        self.request_bytes = 0
        self.response_bytes = 0

    def started(self, event):
        # Encoded documents only, excluding wire headers, TLS and compression.
        self.request_bytes += len(encode(event.command))

    def succeeded(self, event):
        self.times.append(event.duration_micros / 1000)
        self.response_bytes += len(encode(event.reply))

    def failed(self, event):
        self.times.append(event.duration_micros / 1000)


def peak():
    line = next(
        line
        for line in Path("/proc/self/status").read_text().splitlines()
        if line.startswith("VmHWM:")
    )
    return max(
        rss(), int(line.split()[1]), resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    )


def rss():
    with open("/proc/self/status") as stream:
        return int(
            next(line.split()[1] for line in stream if line.startswith("VmRSS:"))
        )


def run(old):
    assert os.environ["AUTOBOT_TEST_REPLICA"] == "1"
    listener = Monitor()
    api = Counter()
    serial = 0
    request_bytes = 0
    completed = []
    accepted = []
    start = 0

    def send(method, payload, **kw):
        nonlocal serial, request_bytes
        request_bytes += len(json.dumps(payload).encode())
        serial += 1
        api[method] += 1
        time.sleep(0.003)
        if method in ("sendMessage", "approveChatJoinRequest"):
            completed.append((time.perf_counter() - start) * 1000)
        return {
            "ok": True,
            "result": True
            if method == "approveChatJoinRequest"
            else {"message_id": serial},
        }

    def drain(lane):
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            row = bot.step(lane)
            if row and row["status"] == "done":
                return row
            if not row:
                time.sleep(0.02)
            elif row.get("due"):
                time.sleep(max(0, min(1, row["due"] - time.time())))
        raise TimeoutError(lane)

    with MongoClient(URI, event_listeners=[listener]) as client:
        client.admin.command("ping")
        db = client["bench_" + uuid4().hex]
        # Warm imports on each side, then time app initialization and index checks.
        if old:
            warm = original()
            warm.http.close()
        else:
            from bot import app
            from engine import Engine

            assert app
        t = time.perf_counter()
        if old:
            bot = original()
            bot.db = db
            bot.mongo_ready = True
            bot.tg = send
            bot.start_chat_action = lambda uid, action: send("sendChatAction", {})
            db.users.create_index(
                "created_at", expireAfterSeconds=31536000, name="user_id_retention_365d"
            )
        else:
            bot = Engine(db, send, {42})
            bot.initialize()
        print(
            "init_ms",
            round(1000 * (time.perf_counter() - t), 2),
            "idle_KiB",
            rss(),
            flush=True,
        )
        db.users.insert_many(
            [{"_id": uid, "created_at": datetime.now(UTC)} for uid in range(1, 101)]
        )
        for phase, n in (("start", 100), ("join", 100), ("broadcast", 1)):
            api.clear()
            request_bytes = listener.request_bytes = listener.response_bytes = 0
            accepted.clear()
            completed.clear()
            listener.times.clear()
            times = []
            cpu = time.process_time()
            for i in range(n):
                uid = i + 1
                update = {"update_id": (1 if phase == "start" else 201) + i}
                if phase == "start":
                    update["message"] = message(uid=uid, mid=uid)
                else:
                    update["chat_join_request"] = {
                        "from": {"id": uid},
                        "chat": {"id": -1, "type": "channel"},
                        "user_chat_id": uid,
                        "date": int(time.time()),
                    }
                start = time.perf_counter()
                if phase == "broadcast":
                    for mid, body in [(501, "/broadcast"), (502, None)]:
                        msg = message(body, 42, mid)
                        if not body:
                            del msg["text"]
                            msg["photo"] = [{"file_id": "photo"}]
                        if old:
                            bot.handle_message(msg)
                        else:
                            bot.accept({"update_id": mid, "message": msg})
                            drain("admin")
                    if not old:
                        assert drain("bulk")["sent"] == 100
                    assert api["copyMessage"] == 100
                elif old:
                    bot.process_update(update)
                    accepted.append((time.perf_counter() - start) * 1000)
                else:
                    lane = bot.accept(update)
                    accepted.append((time.perf_counter() - start) * 1000)
                    drain(lane)
                times.append((time.perf_counter() - start) * 1000)
            elapsed = time.process_time() - cpu
            times.sort()
            print(
                phase,
                json.dumps(
                    {
                        "reply_ms": [
                            round(sorted(completed)[math.ceil(n * p) - 1], 3)
                            for p in (0.5, 0.95, 0.99)
                        ]
                        if n > 1
                        else None,
                        "ack_ms": [
                            round(sorted(accepted)[math.ceil(n * p) - 1], 3)
                            for p in (0.5, 0.95, 0.99)
                        ]
                        if n > 1
                        else None,
                        "ms": [
                            round(times[math.ceil(n * p) - 1], 3)
                            for p in (0.5, 0.95, 0.99)
                        ]
                        if n > 1
                        else times,
                        "wall": sum(times) / 1000,
                        "cpu": elapsed,
                        "peak": peak(),
                        "rss": rss(),
                        "mongo": len(listener.times),
                        "db_ms": statistics.mean(listener.times),
                        "api": api,
                        "telegram_request_json_bytes": request_bytes,
                        "mongo_request_bson_bytes": listener.request_bytes,
                        "mongo_response_bson_bytes": listener.response_bytes,
                    }
                ),
                flush=True,
            )
        client.drop_database(db.name)


if __name__ == "__main__":
    run("--original" in sys.argv)
