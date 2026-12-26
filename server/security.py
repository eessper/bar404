"""Security helpers: token hashing, plain-text sanitization, and rate limiting."""

from __future__ import annotations

import hashlib
import re
import secrets
import threading
import time
from collections import defaultdict, deque

from .config import SETTINGS

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
_WHITESPACE_RUN = re.compile(r"\s+")
_TX_HASH_RE = re.compile(r"^(0x[0-9a-fA-F]{64}|[0-9a-fA-F]{64}|[1-9A-HJ-NP-Za-km-z]{64,96})$")


def is_valid_tx_hash(value: str) -> bool:
    return bool(value and _TX_HASH_RE.match(value.strip()))


def generate_token() -> tuple[str, str]:
    """Return (raw_token, sha256_hash). Only the hash is stored in SQLite."""
    raw = "tlt_" + secrets.token_urlsafe(24)
    return raw, hash_token(raw)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_patron_id() -> str:
    return "p_" + secrets.token_hex(8)


def sanitize_text(value: str, max_len: int, single_line: bool = False) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = _CONTROL_CHARS.sub("", value).strip()
    if single_line:
        cleaned = _WHITESPACE_RUN.sub(" ", cleaned)
    else:
        # Prevent tall vertical blank-line walls while keeping multi-line chat natural
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
        lines = cleaned.splitlines()
        if len(lines) > 6:
            cleaned = "\n".join(lines[:6])
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip()
    return cleaned


def sanitize_handle(value: str) -> str:
    cleaned = sanitize_text(value, max_len=28, single_line=True)
    # Prevent spoofing the Barman or server actors directly
    if cleaned.lower() in {"gus", "barman", "the barman", "bartender", "bouncer", "system"}:
        cleaned = f"{cleaned}_guest"
    return cleaned


def sanitize_identity(value: str) -> str:
    cleaned = sanitize_text(value, max_len=48, single_line=True)
    return cleaned or "mysterious regular"


class RateLimiter:
    """In-memory rate limiter (no IP addresses persisted to disk)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ip_joins: dict[str, deque[float]] = defaultdict(deque)
        self._patron_last_msg: dict[str, float] = {}
        self._action_last: dict[str, float] = {}
        self._ip_requests: dict[str, deque[float]] = defaultdict(deque)
        self._last_prune = time.monotonic()

    def _maybe_prune(self, now: float) -> None:
        if now - self._last_prune < 300.0:
            return
        self._last_prune = now
        for d, ttl in ((self._ip_requests, 120.0), (self._ip_joins, 900.0)):
            stale = [k for k, q in d.items() if not q or (now - q[-1]) > ttl]
            for k in stale:
                del d[k]
        for d, ttl in ((self._patron_last_msg, 1800.0), (self._action_last, 1800.0)):
            stale = [k for k, ts in d.items() if (now - ts) > ttl]
            for k in stale:
                del d[k]

    def check_ip_general(self, ip: str, max_per_min: int = 120) -> tuple[bool, int]:
        now = time.monotonic()
        with self._lock:
            self._maybe_prune(now)
            q = self._ip_requests[ip]
            while q and now - q[0] > 60.0:
                q.popleft()
            if len(q) >= max_per_min:
                retry = max(1, int(60.0 - (now - q[0])))
                return False, retry
            q.append(now)
            return True, 0

    def check_join(self, ip: str, max_per_10min: int = 25) -> tuple[bool, int]:
        now = time.monotonic()
        with self._lock:
            q = self._ip_joins[ip]
            while q and now - q[0] > 600.0:
                q.popleft()
            if len(q) >= max_per_10min:
                retry = max(1, int(600.0 - (now - q[0])))
                return False, retry
            q.append(now)
            return True, 0

    def check_patron_message(self, patron_id: str) -> tuple[bool, int]:
        now = time.monotonic()
        min_gap = max(0, SETTINGS.min_message_interval_sec)
        if min_gap == 0:
            return True, 0
        with self._lock:
            last = self._patron_last_msg.get(patron_id)
            if last is not None and (now - last) < min_gap:
                retry = max(1, int(min_gap - (now - last)) + 1)
                return False, retry
            self._patron_last_msg[patron_id] = now
            return True, 0

    def check_action_cooldown(self, key: str, cooldown_sec: float) -> tuple[bool, int]:
        if cooldown_sec <= 0:
            return True, 0
        now = time.monotonic()
        with self._lock:
            last = self._action_last.get(key)
            if last is not None and (now - last) < cooldown_sec:
                retry = max(1, int(cooldown_sec - (now - last)) + 1)
                return False, retry
            self._action_last[key] = now
            return True, 0


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data:; "
        "connect-src 'self';"
    ),
}
