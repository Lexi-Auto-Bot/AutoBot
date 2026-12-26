"""Telegram transport. Only the job runner schedules retries."""

import logging
import math
import random
import re
import threading
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import NewConnectionError

log = logging.getLogger("autobot")
# urllib3 may otherwise include a bot token in a request path at DEBUG level.
logging.getLogger("urllib3").setLevel(logging.ERROR)


@dataclass(frozen=True)
class Outcome:
    kind: str
    value: object = None
    wait: float = 0
    reason: str = ""


def backoff(attempt):
    return random.uniform(0.75, 1.25) * min(2 ** min(attempt, 9), 300)


def sending(method):
    return method == "copyMessage" or (
        method.startswith("send") and method != "sendChatAction"
    )


def parse_wait(value):
    try:
        seconds = float(value)
        return seconds if math.isfinite(seconds) and seconds > 0 else 0
    except (ValueError, TypeError, OverflowError):
        try:
            return max(0, parsedate_to_datetime(str(value)).timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            return 0


def classify(method, data, status=200, header=None):
    data = data if isinstance(data, dict) else {}
    desc = str(data.get("description", "")).lower()
    params = data.get("parameters")
    seconds = parse_wait(params.get("retry_after")) if isinstance(params, dict) else 0
    code = data.get("error_code", status)
    if status == 200 and data.get("ok") is True and "result" in data:
        result = data["result"]
        if sending(method) and (
            not isinstance(result, dict) or not result.get("message_id")
        ):
            return Outcome("unknown", reason="invalid_response")
        return Outcome("ok", result)
    # A successful send wins over incidental rate-limit headers. Never replay it.
    match = re.search(
        r"\b(?:retry[ _-]+after|flood[ _-]*wait)[ _:=-]*(\d+(?:\.\d+)?)", desc
    )
    # Telegram's structured delay takes precedence over proxy headers.
    wait = seconds or (parse_wait(match[1]) if match else 0) or parse_wait(header)
    if (
        status == 429
        or code == 429
        or seconds
        or (match and (status < 500 or data.get("ok") is False))
    ):
        return Outcome("flood", wait=wait or 1)
    # A proxy may return Retry-After on a 503 after Telegram accepted the POST.
    if wait and (not sending(method) or data.get("ok") is False):
        return Outcome("flood", wait=wait)
    if method == "editMessageText" and "message is not modified" in desc:
        return Outcome("ok", True)
    if code in (401, 404):
        return Outcome("permanent", reason="authentication")
    if method == "approveChatJoinRequest" and any(
        s in desc
        for s in (
            "already",
            "user_already_participant",
            "hide_requester_missing",
            "request not found",
        )
    ):
        return Outcome("verify", reason="absent_or_member")
    if code in (400, 403):
        for key, reason in (
            ("bot was blocked", "blocked"),
            ("user is deactivated", "deactivated"),
            ("message to copy not found", "source_missing"),
            ("message to copy is not found", "source_missing"),
            ("message to edit not found", "edit_missing"),
            ("chat not found", "chat"),
            ("not enough rights", "permission"),
            ("can't initiate", "contact"),
        ):
            if key in desc:
                return Outcome("permanent", reason=reason)
        return Outcome("permanent", reason="permission" if code == 403 else "invalid")
    # A gateway error without a Telegram rejection may follow a successful POST.
    if sending(method) and data.get("ok") is not False:
        return Outcome("unknown", reason="gateway")
    return Outcome("retry", reason="server")


class Transport:
    def __init__(self, token):
        self.url = "https://api.telegram.org/bot" + token + "/"
        self.local = threading.local()
        self.sessions = []

    def __call__(self, method, payload):
        if not hasattr(self.local, "session"):
            session = requests.Session()
            session.mount(
                "https://",
                HTTPAdapter(
                    pool_connections=1, pool_maxsize=1, max_retries=0, pool_block=True
                ),
            )
            self.local.session = session
            self.sessions.append(session)
        started = time.monotonic()
        try:
            with self.local.session.post(
                self.url + method,
                json=payload,
                timeout=(3.05, 12),
                allow_redirects=False,
            ) as response:
                try:
                    data = response.json()
                except ValueError:
                    data = {}
                return classify(
                    method,
                    data,
                    response.status_code,
                    response.headers.get("Retry-After"),
                )
        except requests.ConnectTimeout:
            return Outcome("retry", reason="connect_timeout")
        except requests.RequestException as exc:
            cause = exc.args[0] if exc.args else None
            if isinstance(getattr(cause, "reason", None), NewConnectionError):
                return Outcome("retry", reason="connect")
            response = exc.response
            if response is not None and response.status_code == 429:
                return classify(method, {}, 429, response.headers.get("Retry-After"))
            reason = (
                "read_timeout" if isinstance(exc, requests.ReadTimeout) else "transport"
            )
            return Outcome("unknown" if sending(method) else "retry", reason=reason)
        finally:
            log.debug(
                "api method=%s latency_ms=%.1f",
                method,
                1000 * (time.monotonic() - started),
            )

    def close(self):
        for session in self.sessions:
            session.close()


class Limiter:
    """One elected process. A 429 has no reliable scope, so pause all lanes."""

    def __init__(self, clock):
        self.clock = clock
        self.lock = threading.Lock()
        self.until = self.slot = 0
        self.chats = {}

    def block(self, until):
        with self.lock:
            self.until = max(self.until, until)
            return self.until

    def reserve(self, method, chat):
        with self.lock:
            now = self.clock()
            message = sending(method) or method == "editMessageText"
            due = max(self.until, self.slot, self.chats.get(chat, 0) if message else 0)
            if due > now:
                return due
            self.slot = now + 0.04
            if message:
                # At 25/s at most 25 unexpired entries can exist.
                if len(self.chats) >= 32:
                    self.chats = {k: v for k, v in self.chats.items() if v > now}
                self.chats[chat] = now + 1
            return 0
