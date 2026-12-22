"""Read the original Render environment without connecting during module import."""

import logging
import os
from dataclasses import dataclass
from hashlib import sha256
from urllib.parse import urlsplit

log = logging.getLogger("autobot")


@dataclass(frozen=True, repr=False)
class Config:
    token: str
    uri: str
    database: str
    public_url: str
    admins: frozenset

    @classmethod
    def read(cls):
        admins = set()
        for key in ("ADMIN_IDS", "ADMIN_IDS_2", "ADMIN_IDS_3", "ADMIN_ID"):
            for value in os.getenv(key, "").replace(";", ",").split(","):
                value = value.strip()
                if (
                    value.isascii()
                    and value.isdecimal()
                    and 0 < len(value) <= 16
                    and int(value) > 0
                ):
                    admins.add(int(value))
                elif value:
                    log.warning("Ignoring invalid admin ID in %s", key)
        return cls(
            os.getenv("BOT_TOKEN", "").strip(),
            os.getenv("MONGODB_URI", "").strip(),
            os.getenv("MONGODB_DB", "").strip() or "joinbot",
            os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/"),
            frozenset(admins),
        )

    @property
    def path(self):
        return (
            "/telegram/"
            + sha256(("joinbot-webhook:" + self.token).encode()).hexdigest()[:40]
        )

    @property
    def secret(self):
        return sha256(("joinbot-secret:" + self.token).encode()).hexdigest()

    def validate(self):
        url = urlsplit(self.public_url)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("Invalid RENDER_EXTERNAL_URL")
        if not self.token or any(c in self.token for c in "/?# \n") or not self.uri:
            raise ValueError("Invalid bot or database configuration")
