"""Environment-based configuration for the signaling server (project plan,
stage 7.0 - preparing for a real VPS deployment).

Plain stdlib (no pydantic-settings, no new dependency) - reads everything
from ``os.environ`` once at import time. All variables are prefixed
``KDDESK_`` since env vars are the one place an admin actually sees the
product's new name (see README.md for why the rest of the internal Python
layer - module paths, package names - was deliberately left alone).

Rule that must hold forever: with no ``KDDESK_*`` variables set at all,
this must produce exactly today's behavior (STUN-only, no TURN) - that's
the only way this can be tested before a VPS/coturn exist (project plan,
stage 7).
"""

import os
from dataclasses import dataclass

_ENV_PREFIX = "KDDESK_"
_DEFAULT_STUN_URLS = "stun:stun.l.google.com:19302"
_DEFAULT_TURN_TTL_SECONDS = 3600


def _split_urls(raw: str) -> list[str]:
    return [url.strip() for url in raw.split(",") if url.strip()]


@dataclass(frozen=True)
class Settings:
    """Snapshot of ``KDDESK_*`` environment variables, read once at startup."""

    stun_urls: list[str]
    turn_urls: list[str]
    turn_secret: str
    turn_ttl_seconds: int

    @property
    def turn_configured(self) -> bool:
        """Whether enough TURN config is present to actually issue credentials.

        Both a TURN URL and a shared secret are required - one without the
        other can't produce a usable coturn use-auth-secret credential, so
        this is treated the same as "TURN not configured" (STUN-only).
        """
        return bool(self.turn_urls) and bool(self.turn_secret)


def load_settings() -> Settings:
    """Read ``KDDESK_*`` variables from the environment.

    # TODO(этап 7): TURN_URLS/TURN_SECRET are only exercised against a real
    # coturn instance once a VPS exists - locally this only proves the
    # payload shape (see app/turn_credentials.py's tests).
    """
    stun_raw = os.environ.get(f"{_ENV_PREFIX}STUN_URLS", _DEFAULT_STUN_URLS)
    turn_raw = os.environ.get(f"{_ENV_PREFIX}TURN_URLS", "")
    ttl_raw = os.environ.get(f"{_ENV_PREFIX}TURN_TTL_SECONDS", str(_DEFAULT_TURN_TTL_SECONDS))
    return Settings(
        stun_urls=_split_urls(stun_raw),
        turn_urls=_split_urls(turn_raw),
        # Never logged anywhere - same rule as passwords (see
        # client/app/webrtc/verification.py).
        turn_secret=os.environ.get(f"{_ENV_PREFIX}TURN_SECRET", ""),
        turn_ttl_seconds=int(ttl_raw),
    )
