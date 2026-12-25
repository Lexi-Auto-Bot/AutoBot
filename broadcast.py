"""One bounded recipient page in memory. No Telegram request inside a transaction."""

from itertools import batched

from messages import card, content, report, saved_record
from storage import finish, inc, job, show_reply, utc

PAGE = 256


def snapshot(db, session, key, message, now):
    cursor = (
        db.users.find({}, {"_id": 1}, session=session).sort("_id", 1).batch_size(PAGE)
    )
    total = 0
    with cursor:
        for part, ids in enumerate(batched((doc["_id"] for doc in cursor), PAGE)):
            db.pages.insert_one(
                {"task": key, "part": part, "ids": list(ids)}, session=session
            )
            total += len(ids)
    record = saved_record(key, message)
    db.jobs.insert_one(
        job(
            key,
            "bulk",
            now,
            owner=message["chat"]["id"],
            source=message["message_id"],
            markup=None if record else message.get("reply_markup"),
            record=record,
            total=total,
            sent=0,
            failed=0,
            unresolved=0,
            pending=total,
            offset=0,
            cancel=False,
        ),
        session=session,
    )


def cancel(db, session, owner, now):
    active = db.jobs.find_one(
        {
            "lane": "bulk",
            "owner": owner,
            "status": "pending",
            "stage": {"$ne": "report"},
        },
        session=session,
    )
    if not active:
        return False
    values = {"cancel": True}
    if not active.get("flight"):
        values.update(due=now, claim=None)
    db.jobs.update_one({"_id": active["_id"]}, {"$set": values}, session=session)
    return True


def reconcile(q, item, uid, result):
    """Commit counts and cursor together, even if cancellation arrived during the POST."""
    field = {"ok": "sent", "permanent": "failed", "unknown": "unresolved"}[result.kind]
    values = {
        field: item[field] + 1,
        "offset": item["offset"] + 1,
        "pending": item["pending"] - 1,
        "flight": None,
        "attempt": 0,
    }
    if result.kind == "unknown" or result.reason in ("blocked", "deactivated"):

        def save(s):
            if result.kind == "unknown":
                q.db.pages.update_one(
                    {"task": item["_id"], "part": item["offset"] // PAGE},
                    {"$addToSet": {"unknown": uid}},
                    session=s,
                )
            else:
                q.db.users.delete_one({"_id": uid}, session=s)
            return q.patch(item, s, **values)

        item.update(q.transaction(save))
    else:
        q.patch(item, **values)


def deliver(q, item):
    owner = item["owner"]
    if owner not in q.admins and not item["cancel"]:
        q.patch(item, cancel=True)
    if item["stage"] == "new":
        if item.get("cancel") and not item.get("flight"):
            q.patch(item, stage="copy")
        else:
            reply = q.call(
                item,
                "sendMessage",
                {
                    "chat_id": owner,
                    "parse_mode": "HTML",
                    "text": card(
                        "Broadcast Started",
                        "Your message is being delivered to saved users. Use /cancel to stop.",
                        success=True,
                    ),
                },
            )
            values = {
                "stage": "copy",
                "progress": reply.value["message_id"] if reply.kind == "ok" else None,
                "progress_outcome": reply.kind,
                "flight": None,
                "attempt": 0,
            }
            if reply.kind == "ok":

                def started(s):
                    show_reply(
                        q.db,
                        s,
                        q.clock(),
                        "prompt-" + item["_id"],
                        owner,
                        item["source"],
                        values["progress"],
                    )
                    return q.patch(item, s, **values)

                item.update(q.transaction(started))
                q.wake("maintenance")
            else:
                q.patch(item, **values)
    if item["stage"] == "copy":
        part = None
        # Relinquish the lease regularly so another owner's task gets a turn.
        for _ in range(25):
            if not item["pending"] or (item["cancel"] and not item.get("flight")):
                break
            index, slot = divmod(item["offset"], PAGE)
            if index != part:
                page = q.db.pages.find_one(
                    {"task": item["_id"], "part": index}, {"ids": 1}
                )
                part = index
            uid = page["ids"][slot]
            if item.get("fallback"):
                method, payload = content(
                    item["record"], uid, {}, {}, {}, fallback=True, literal=True
                )
            else:
                method = "copyMessage"
                payload = {
                    "chat_id": uid,
                    "from_chat_id": owner,
                    "message_id": item["source"],
                }
                markup = (item.get("record") or {}).get("reply_markup") or item.get(
                    "markup"
                )
                if markup:
                    payload["reply_markup"] = markup
            reply = q.call(item, method, payload)
            if (
                method == "copyMessage"
                and reply.reason == "source_missing"
                and item.get("record")
            ):
                # Preserve this exact offset. Use the original file ID for all remaining recipients.
                q.park(item, q.clock(), fallback=True, attempt=0)
            reconcile(q, item, uid, reply)
        if item["pending"] and not item["cancel"]:
            q.park(item, q.clock())

        def complete(s):
            inc(
                q.db,
                s,
                broadcasts=1,
                broadcast_delivered=item["sent"],
                broadcast_failed=item["failed"],
            )
            if item["unresolved"]:
                q.db.pages.delete_many(
                    {"task": item["_id"], "unknown": {"$exists": False}}, session=s
                )
                q.db.pages.update_many(
                    {"task": item["_id"]}, {"$unset": {"ids": ""}}, session=s
                )
            else:
                q.db.pages.delete_many({"task": item["_id"]}, session=s)
            summary = {
                k: item[k]
                for k in ("sent", "failed", "unresolved", "pending", "cancel")
            }
            q.db.flows.update_one(
                {"_id": owner},
                {
                    "$set": {
                        "last_report": summary,
                        "expires": utc(q.clock() + 7 * 86400),
                    }
                },
                upsert=True,
                session=s,
            )
            return q.patch(item, s, stage="report", flight=None, attempt=0, record=None)

        item.update(q.transaction(complete))
    finish_report(q, item)


def finish_report(q, item):
    owner = item["owner"]
    flow = q.db.flows.find_one({"_id": owner}, {"shown": 1}) or {}
    # A successful later command owns the screen. Never recreate a departed page.
    if not item.get("flight") and (
        owner not in q.admins or flow.get("shown", 0) > item["source"]
    ):
        outcome = "superseded" if owner in q.admins else "revoked"
    else:
        payload = {"chat_id": owner, "parse_mode": "HTML", "text": report(item)}
        if item.get("progress"):
            payload["message_id"] = item["progress"]
            reply = q.call(item, "editMessageText", payload)
            if reply.reason == "edit_missing":
                q.park(item, q.clock(), progress=None, replace=item["progress"])
        else:
            reply = q.call(item, "sendMessage", payload)
            if reply.kind == "ok":

                def publish(s):
                    show_reply(
                        q.db,
                        s,
                        q.clock(),
                        "report-" + item["_id"],
                        owner,
                        item["source"],
                        reply.value["message_id"],
                        replace=item.get("replace"),
                    )
                    return q.patch(
                        item, s, **report_result(item, q.clock(), reply.kind)
                    )

                item.update(q.transaction(publish))
                q.wake("maintenance")
                return
        outcome = reply.kind
    q.patch(item, **report_result(item, q.clock(), outcome))


def report_result(item, now, outcome):
    uncertain = item["unresolved"] or item.get("progress_outcome") == "unknown"
    return finish(
        now, "unknown" if uncertain else outcome, report_outcome=outcome, markup=None
    )
