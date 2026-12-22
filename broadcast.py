"""One bounded recipient page in memory. No Telegram request inside a transaction."""

from itertools import batched

from messages import card, report
from storage import finish, inc, job

PAGE = 256


def snapshot(db, session, key, message, now, prompt_id=None):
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
    db.jobs.insert_one(
        job(
            key,
            "bulk",
            now,
            owner=message["chat"]["id"],
            source=message["message_id"],
            markup=message.get("reply_markup"),
            prompt_id=prompt_id,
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
                        "Your message is being delivered to saved users. This may take a little time.",
                        "🚀",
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
            if reply.kind == "ok" and item.get("prompt_id"):

                def started(s):
                    q.db.jobs.insert_one(
                        job(
                            "prompt-" + item["_id"],
                            "maintenance",
                            q.clock(),
                            method="deleteMessages",
                            payload={
                                "chat_id": owner,
                                "message_ids": [item["prompt_id"]],
                            },
                        ),
                        session=s,
                    )
                    q.db.flows.update_one(
                        {"_id": owner, "reply_id": item["prompt_id"]},
                        {"$unset": {"reply_id": ""}},
                        session=s,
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
            payload = {
                "chat_id": uid,
                "from_chat_id": owner,
                "message_id": item["source"],
            }
            if item["markup"]:
                payload["reply_markup"] = item["markup"]
            reply = q.call(item, "copyMessage", payload)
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
            return q.patch(item, s, stage="report", flight=None, attempt=0)

        item.update(q.transaction(complete))
    payload = {"chat_id": owner, "parse_mode": "HTML", "text": report(item)}
    if item.get("progress"):
        payload["message_id"] = item["progress"]
        reply = q.call(item, "editMessageText", payload)
        if reply.reason == "edit_missing":
            q.park(item, q.clock(), progress=None)
    else:
        reply = q.call(item, "sendMessage", payload)
    result = (
        "unknown"
        if item["unresolved"] or item.get("progress_outcome") == "unknown"
        else reply.kind
    )
    q.patch(item, **finish(q.clock(), result, report_outcome=reply.kind, markup=None))
