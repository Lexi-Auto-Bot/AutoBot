"""The HTTP request ends at the majority-acknowledged inbox write."""

import hmac
import logging
import time

from flask import Flask, jsonify, request
from pymongo.errors import PyMongoError

from messages import MEDIA
from settings import Config

log = logging.getLogger("autobot")
HEADER = "X-Telegram-Bot-Api-Secret-Token"


def integer(value):
    return type(value) is int and 0 < value < 2**53


def validate(update):
    if (
        not isinstance(update, dict)
        or not integer(update.get("update_id"))
        and update.get("update_id") != 0
    ):
        return False
    if type(update["update_id"]) is not int:
        return False
    types = set(update) - {"update_id"}
    if len(types) != 1:
        return False
    kind = next(iter(types))
    data = update[kind]
    if not isinstance(data, dict):
        return False
    if kind not in ("message", "chat_join_request"):
        return "ignored"
    chat = data.get("chat")
    if (
        not isinstance(chat, dict)
        or type(chat.get("id")) is not int
        or not integer(abs(chat["id"]))
    ):
        return False
    if kind == "message" and chat.get("type") in ("channel", "supergroup", "group"):
        return "ignored"
    user = data.get("from")
    if (
        not isinstance(user, dict)
        or not integer(user.get("id"))
        or not integer(data.get("date"))
    ):
        return False
    if not all(isinstance(user.get(k, ""), str) for k in ("first_name", "last_name")):
        return False
    if kind == "chat_join_request":
        return (
            chat.get("type") in ("channel", "supergroup", "group")
            and chat["id"] < 0
            and integer(data.get("user_chat_id"))
            and isinstance(chat.get("title", ""), str)
        )
    if (
        chat.get("type") != "private"
        or chat["id"] != user["id"]
        or not integer(data.get("message_id"))
    ):
        return False
    if not all(isinstance(data.get(k, ""), str) for k in ("text", "caption")):
        return False
    for key in ("entities", "caption_entities"):
        entities = data.get(key, [])
        if not isinstance(entities, list) or not all(
            isinstance(e, dict)
            and isinstance(e.get("type"), str)
            and type(e.get("offset")) is int
            and e["offset"] >= 0
            and integer(e.get("length"))
            for e in entities
        ):
            return False
    for key in MEDIA:
        if key in data:
            files = data[key] if key == "photo" else [data[key]]
            if (
                not isinstance(files, list)
                or not files
                or not all(
                    isinstance(f, dict) and isinstance(f.get("file_id"), str)
                    for f in files
                )
            ):
                return False
    return True


def create_app(config, service):
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024

    @app.post(config.path)
    def webhook():
        supplied = request.headers.get(HEADER, "")
        if not config.token or not hmac.compare_digest(
            supplied.encode(), config.secret.encode()
        ):
            return jsonify(ok=False), 403
        try:
            data = request.get_json(silent=True)
            valid = validate(data)
        except (ValueError, RecursionError):
            valid = False
        if not valid:
            return jsonify(ok=False), 400
        if valid == "ignored":
            return jsonify(ok=True)
        if not service.accepting:
            return jsonify(ok=False), 503
        start = time.monotonic()
        try:
            service.engine.accept(data)
        except (
            PyMongoError,
            TypeError,
            ValueError,
            OverflowError,
            RecursionError,
        ) as err:
            log.error("inbox write failed type=%s", type(err).__name__)
            return jsonify(ok=False), 503
        log.debug("accepted latency_ms=%.1f", 1000 * (time.monotonic() - start))
        return jsonify(ok=True)

    @app.get("/")
    @app.get("/health")
    def health():
        ok = service.healthy()
        return jsonify(ok=ok), 200 if ok else 503

    return app


if __name__ == "__main__":
    from main import serve

    serve()
else:
    from service import Service

    config = Config.read()
    service = Service(config)
    app = create_app(config, service)
    start_bot = service.start
