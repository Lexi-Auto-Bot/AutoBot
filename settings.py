"""Read the original Render environment without connecting during module import."""

import logging
import os
import re
from dataclasses import dataclass
from hashlib import sha256
from urllib.parse import urlsplit

log = logging.getLogger("autobot")
OWNER_KEY = re.compile(r"OWNER(?:_IDS?|_[0-9]+)?")


@dataclass(frozen=True, repr=False)
class Config:
    token: str
    uri: str
    database: str
    public_url: str
    admins: frozenset

    @classmethod
    def read(cls):
        owners = set()
        for key, raw in os.environ.items():
            if not OWNER_KEY.fullmatch(key):
                continue
            for entry in raw.split(","):
                value = entry.strip()
                if not value:
                    continue
                if value.isascii() and value.isdecimal() and len(value) <= 16:
                    uid = int(value)
                    if 0 < uid < 2**53:
                        owners.add(uid)
                        continue
                log.warning("Ignoring invalid owner ID in %s", key)
        return cls(
            os.getenv("BOT_TOKEN", "").strip(),
            os.getenv("MONGODB_URI", "").strip(),
            os.getenv("MONGODB_DB", "").strip() or "joinbot",
            os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/"),
            frozenset(owners),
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
