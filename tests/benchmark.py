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

from pymongo import MongoClient, monitoring

from tests.local import URI
from tests.test_original import message, original


class Monitor(monitoring.CommandListener):
    def __init__(self):
        self.times = []

    def started(self, event):
        pass

    def succeeded(self, event):
        self.times.append(event.duration_micros / 1000)

    failed = succeeded


def peak():
    line = next(
        line
        for line in Path("/proc/self/status").read_text().splitlines()
        if line.startswith("VmHWM:")
    )
    return max(int(line.split()[1]), resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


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

    def send(method, payload, **kw):
        nonlocal serial
        serial += 1
        api[method] += 1
        time.sleep(0.003)
        return {
            "ok": True,
            "result": True
            if method == "approveChatJoinRequest"
            else {"message_id": serial},
        }

    def drain(lane):
        deadline = time.monotonic() + 45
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
            from engine import Engine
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
                if old:
                    if phase == "broadcast":
                        assert bot.broadcast_message(42, 502) == (100, 0)
                    else:
                        bot.process_update(update)
                elif phase == "broadcast":
                    for mid, text in [(501, "/broadcast"), (502, "content")]:
                        bot.accept(
                            {"update_id": mid, "message": message(text, 42, mid)}
                        )
                        drain("admin")
                    assert drain("bulk")["sent"] == 100
                else:
                    lane = bot.accept(update)
                    drain(lane)
                times.append((time.perf_counter() - start) * 1000)
            elapsed = time.process_time() - cpu
            times.sort()
            print(
                phase,
                json.dumps(
                    {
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
                    }
                ),
                flush=True,
            )
        client.drop_database(db.name)


if __name__ == "__main__":
    run("--original" in sys.argv)
