"""Internal HTML prompts and original Telegram content travel on separate paths."""

import html
import re
from datetime import UTC, datetime

COMMANDS = {
    "start": "Start the bot",
    "setstart": "Set welcome message",
    "default": "Restore welcome message",
    "joinmessage": "Set message after approval",
    "empty": "Disable join message",
    "broadcast": "Broadcast a copied message",
    "stats": "View bot statistics",
    "cancel": "Cancel setup or broadcast",
}
# Telegram also includes document on animations.
MEDIA = {
    "photo": "sendPhoto",
    "video": "sendVideo",
    "animation": "sendAnimation",
    "document": "sendDocument",
    "audio": "sendAudio",
    "voice": "sendVoice",
    "video_note": "sendVideoNote",
    "sticker": "sendSticker",
}
VARIABLE = re.compile(r"\{(mention|chat|bot_mention)\}")


def menu(owner=False):
    return [
        {"command": k, "description": v}
        for k, v in COMMANDS.items()
        if owner or k == "start"
    ]


def italic(body):
    return (
        body if body.startswith("<i>") and body.endswith("</i>") else f"<i>{body}</i>"
    )


def card(title, body, *, success=False):
    """Only for bot-authored prompts. Never restyle an owner's content."""
    heading = ("✨ " if success else "") + title.upper()
    return italic(f"<b><u>{heading}</u></b>\n\n{body}")


def welcome(user):
    name = html.escape(full_name(user))
    return card(
        "Welcome",
        f'Hello, <a href="tg://user?id={user["id"]}">{name}</a>.\n\n'
        "I approve join requests automatically. Add me as an administrator "
        "in your channel or group and allow me to invite users.",
    )


def full_name(user):
    return (
        " ".join(filter(None, [user.get("first_name"), user.get("last_name")])).strip()
        or "there"
    )


def prompt(cmd):
    if cmd == "broadcast":
        return card(
            "Broadcast",
            "Send a message to deliver it immediately to all saved users. "
            "You can include media and buttons. Use /cancel to stop.",
        )
    label = "welcome message" if cmd == "setstart" else "join message"
    return card(
        "Message setup",
        f"Send the text or media for your {label}. Use /cancel to exit without saving.",
    )


def analytics(stats, users_count, uptime, last_report=None):
    days, rem = divmod(max(0, int(uptime)), 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    return card(
        "Bot statistics",
        "🧩 <b>SYSTEM</b>\n"
        f"🗄️ Database: <b>🟢 Connected</b>\n"
        f"👥 Saved users: <b>{users_count:,}</b>\n"
        f"⏱ Uptime: <b>{days}d {hours}h {minutes}m</b>\n\n"
        "📨 <b>JOIN REQUESTS</b>\n"
        f"📥 Received: <b>{stats.get('requests', 0):,}</b>\n"
        f"✅ Approved: <b>{stats.get('approved', 0):,}</b>\n"
        f"⚠️ Failed: <b>{stats.get('failed', 0):,}</b>\n\n"
        "⚡ <b>BOT ACTIVITY</b>\n"
        f"✉️ Starts: <b>{stats.get('starts', 0):,}</b>\n"
        f"📣 Broadcasts: <b>{stats.get('broadcasts', 0):,}</b>\n"
        f"📤 Delivered: <b>{stats.get('broadcast_delivered', 0):,}</b>\n"
        f"📭 Failed deliveries: <b>{stats.get('broadcast_failed', 0):,}</b>"
        + (
            "\n\n<b>LAST BROADCAST</b>\n" + report_body(last_report)
            if last_report
            else ""
        ),
    )


def report_body(task):
    sent, failed, unknown = (task[k] for k in ("sent", "failed", "unresolved"))
    total = sent + failed + unknown + task["pending"]
    body = f"<b>Recipients:</b> {total:,}\n🟢 <b>Delivered:</b> {sent:,}\n🔴 <b>Failed:</b> {failed:,}"
    if unknown:
        body += f"\n⚠️ <b>Unresolved:</b> {unknown:,}"
    if task["pending"]:
        label = "Cancelled" if task.get("cancel") else "Pending"
        body += f"\n⏳ <b>{label}:</b> {task['pending']:,}"
    body += f"\n\n📊 <b>Attempted:</b> {sent + failed + unknown:,}"
    return body


def report(task):
    return card(
        "Broadcast report",
        report_body(task),
        success=not any(
            task.get(k) for k in ("unresolved", "failed", "cancel", "pending")
        ),
    )


def saved_record(key, message):
    kind = next(
        (k for k in MEDIA if message.get(k)), "text" if message.get("text") else None
    )
    if not kind:
        return None
    item = message.get(kind, {}) if kind in MEDIA else {}
    if kind == "photo":
        item = item[-1]
    return {
        "_id": key,
        "kind": kind,
        "file_id": item.get("file_id"),
        "source_chat_id": message["chat"]["id"],
        "source_message_id": message["message_id"],
        "saved_at": datetime.now(UTC),
        **{
            k: message.get(k)
            for k in (
                "text",
                "caption",
                "entities",
                "caption_entities",
                "reply_markup",
                "has_media_spoiler",
                "show_caption_above_media",
            )
        },
    }


def units(text):
    return len(text.encode("utf-16-le")) // 2


def render(template, entities, user, chat, bot):
    """Rebase Telegram UTF-16 spans after substitutions, including astral characters."""
    names = {
        "mention": full_name(user),
        "chat": chat.get("title") or chat.get("username") or "this chat",
        "bot_mention": bot.get("first_name", "JoinBot"),
    }
    urls = {
        "mention": f"tg://user?id={user['id']}",
        "bot_mention": f"https://t.me/{bot.get('username', '')}",
    }
    if not entities and VARIABLE.search(template):
        # Preserve the original HTML template convention, escaping interpolated values once.
        def substitute(match):
            key = match[1]
            value = html.escape(names[key])
            return (
                f'<a href="{html.escape(urls[key])}">{value}</a>'
                if key in urls
                else value
            )

        return VARIABLE.sub(substitute, template), {"parse_mode": "HTML"}
    output = ""
    end = 0
    changes = []
    links = []
    for match in VARIABLE.finditer(template):
        output += template[end : match.start()]
        start = units(output)
        value = names[match[1]]
        output += value
        end = match.end()
        a, b = units(template[: match.start()]), units(template[:end])
        changes.append((a, b, start, units(output)))
        if match[1] in urls and not any(
            e["type"]
            in {"url", "text_link", "text_mention", "code", "pre", "custom_emoji"}
            and e["offset"] < b
            and e["offset"] + e["length"] > a
            for e in entities
        ):
            links.append(
                {
                    "type": "text_link",
                    "offset": start,
                    "length": units(value),
                    "url": urls[match[1]],
                }
            )

    def translate(pos, right=False):
        delta = 0
        for a, b, c, d in changes:
            if pos <= a:
                break
            if pos < b:
                return d if right else c
            delta = d - b
        return pos + delta

    for e in entities or []:
        a = translate(e["offset"])
        b = translate(e["offset"] + e["length"], True)
        if b > a:
            links.append({**e, "offset": a, "length": b - a})
    return output + template[end:], {
        "entities": sorted(links, key=lambda e: (e["offset"], -e["length"]))
    } if links else {}


def content(record, destination, user, chat, bot, fallback=False, *, literal=False):
    kind = record.get("kind", "text")
    template = record.get("text" if kind == "text" else "caption") or ""
    payload = {"chat_id": destination}
    if record.get("reply_markup"):
        payload["reply_markup"] = record["reply_markup"]
    if (
        not fallback
        and not VARIABLE.search(template)
        and record.get("source_chat_id")
        and record.get("source_message_id")
    ):
        return "copyMessage", dict(
            payload,
            from_chat_id=record["source_chat_id"],
            message_id=record["source_message_id"],
        )
    field = "text" if kind == "text" else "caption"
    if template:
        entities = (
            record.get("entities" if kind == "text" else "caption_entities") or []
        )
        if literal:
            # A broadcast is a verbatim copy, even if it mentions template syntax.
            body, formatting = template, {"entities": entities} if entities else {}
        else:
            body, formatting = render(template, entities, user, chat, bot)
        if field == "caption" and "entities" in formatting:
            formatting["caption_entities"] = formatting.pop("entities")
        payload.update({field: body}, **formatting)
    if kind == "text":
        return "sendMessage", payload
    if record.get("has_media_spoiler"):
        payload["has_spoiler"] = True
    if record.get("show_caption_above_media"):
        payload["show_caption_above_media"] = True
    payload[kind] = record.get("file_id")
    return MEDIA[kind], payload
