"""
core/security.py — Input sanitisation, rate limiting, and audit utilities.
No network calls; pure in-memory state.
"""
from __future__ import annotations

import logging
import re
import time
from collections import OrderedDict, deque
from functools import wraps
from threading import Lock
from typing import Callable, Optional, TypeVar

import discord
from discord import app_commands
from discord.ext import commands

from core.config import config
from locales.i18n import t

log = logging.getLogger(__name__)

_F = TypeVar("_F", bound=Callable)

# ─────────────────────────────────────────────────────────────────────────────
# Dangerous pattern detection
# ─────────────────────────────────────────────────────────────────────────────

# Patterns that look like SQL injection or script injection attempts.
# Only matches actual injection *sequences*, NOT standalone English words.
# This prevents false positives on task names like:
#   "Select team lead", "Update documentation", "Drop off mail",
#   "Insert batteries", "Delete old files".
_SUSPICIOUS_RE = re.compile(
    r"("
    # SQL statement sequences — must follow a statement terminator or comment
    r";\s*(?:DROP|SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER|TRUNCATE|EXEC)\b"
    r"|"
    # SQL comment injection (two consecutive dashes)
    r"--"
    r"|"
    # Block comment start (used to bypass filters)
    r"/\*"
    r"|"
    # UNION-based injection: UNION (ALL)? SELECT
    r"\bUNION\s+(?:ALL\s+)?SELECT\b"
    r"|"
    # Script tag injection
    r"<script"
    r"|"
    # JavaScript protocol injection
    r"javascript:"
    r"|"
    # Inline event handler injection (onerror=, onclick=, etc.)
    r"\bon\w+\s*="
    r")",
    re.IGNORECASE,
)

# Characters forbidden in task names / descriptions
_FORBIDDEN_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class InputValidator:
    """Static helpers for sanitising user text input."""

    @staticmethod
    def sanitize(text: str, max_length: int | None = None) -> str:
        """
        Strip null bytes and control characters.
        Truncates to max_length if specified.
        """
        text = _FORBIDDEN_CHARS_RE.sub("", text).strip()
        if max_length:
            text = text[:max_length]
        return text

    @staticmethod
    def is_suspicious(text: str) -> bool:
        """Return True if the text contains potentially dangerous patterns."""
        return bool(_SUSPICIOUS_RE.search(text))

    @staticmethod
    def validate_task_name(text: str) -> tuple[bool, str]:
        """
        Returns (is_valid, cleaned_text | error_key).
        error_key is an i18n key string on failure.
        """
        cleaned = InputValidator.sanitize(text, config.rate_limit.max_task_name_length)
        if not cleaned:
            return False, "err_input_invalid"
        if InputValidator.is_suspicious(cleaned):
            return False, "err_suspicious"
        return True, cleaned

    @staticmethod
    def validate_description(text: str) -> tuple[bool, str]:
        cleaned = InputValidator.sanitize(text, config.rate_limit.max_description_length)
        if InputValidator.is_suspicious(cleaned):
            return False, "err_suspicious"
        return True, cleaned


# ─────────────────────────────────────────────────────────────────────────────
# Rate Limiter
# ─────────────────────────────────────────────────────────────────────────────

class RateLimiter:
    """
    In-memory token-bucket style rate limiter.
    Tracks commands, task creations, searches, and exports per user.
    """

    _MAX_BUCKETS: int = 10_000

    def __init__(self) -> None:
        rl = config.rate_limit
        self._cmds:    OrderedDict[str, deque[float]] = OrderedDict()
        self._tasks:   OrderedDict[str, deque[float]] = OrderedDict()
        self._search:  OrderedDict[str, deque[float]] = OrderedDict()
        self._exports: OrderedDict[str, deque[float]] = OrderedDict()
        self._blocked: OrderedDict[str, float] = OrderedDict()   # user_id → unblock_at

        self._cmd_limit:    int = rl.commands_per_minute
        self._task_limit:   int = rl.tasks_per_hour
        self._search_limit: int = rl.searches_per_minute
        self._export_limit: int = rl.exports_per_day
        self._block_dur:    int = rl.block_duration_seconds
        self._lock = Lock()

        self._stats = {"total": 0, "blocked": 0, "cleanups": 0}

    # ── Internal ──────────────────────────────────────────────────────────────

    def _check(
        self,
        uid: str,
        bucket: OrderedDict[str, deque[float]],
        window: int,
        limit: int,
        label: str,
    ) -> bool:
        now = time.monotonic()
        with self._lock:
            if uid in self._blocked:
                if now < self._blocked[uid]:
                    self._blocked.move_to_end(uid)
                    self._stats["blocked"] += 1
                    return True
                del self._blocked[uid]
            q = bucket.get(uid)
            if q is None:
                if len(bucket) >= self._MAX_BUCKETS:
                    bucket.popitem(last=False)
                q = deque()
                bucket[uid] = q
            else:
                bucket.move_to_end(uid)
            while q and q[0] < now - window:
                q.popleft()
            if len(q) >= limit:
                if len(self._blocked) >= self._MAX_BUCKETS and uid not in self._blocked:
                    self._blocked.popitem(last=False)
                self._blocked[uid] = now + self._block_dur
                self._blocked.move_to_end(uid)
                log.warning("Rate limit [%s] — user=%s count=%d", label, uid, len(q))
                self._stats["blocked"] += 1
                return True           # is limited
            q.append(now)
            return False

    # ── Public ────────────────────────────────────────────────────────────────

    def check_command(self, uid: str) -> bool:
        now = time.monotonic()
        with self._lock:
            self._stats["total"] += 1
            if uid in self._blocked and now < self._blocked[uid]:
                # User is still in the blocked cooldown period.
                self._stats["blocked"] += 1
                return True
            elif uid in self._blocked:
                # Block period expired — remove the entry before continuing
                del self._blocked[uid]
        return self._check(uid, self._cmds, 60, self._cmd_limit, "cmd")

    def check_task_creation(self, uid: str) -> bool:
        return self._check(uid, self._tasks, 3600, self._task_limit, "task")

    def check_search(self, uid: str) -> bool:
        return self._check(uid, self._search, 60, self._search_limit, "search")

    def check_export(self, uid: str) -> bool:
        return self._check(uid, self._exports, 86400, self._export_limit, "export")

    def remaining_block_seconds(self, uid: str) -> float:
        with self._lock:
            if uid in self._blocked:
                return max(0.0, self._blocked[uid] - time.monotonic())
            return 0.0

    def cleanup(self) -> None:
        """Purge stale entries — call periodically from a background task."""
        now = time.monotonic()
        with self._lock:
            for bucket, window in (
                (self._cmds, 60),
                (self._tasks, 3600),
                (self._search, 60),
                (self._exports, 86400),
            ):
                for uid in list(bucket):
                    q = bucket[uid]
                    while q and q[0] < now - window:
                        q.popleft()
                    if not q:
                        del bucket[uid]
            self._blocked = OrderedDict((u, ts) for u, ts in self._blocked.items() if ts > now)
            self._stats["cleanups"] += 1

    @property
    def stats(self) -> dict:
        with self._lock:
            return dict(self._stats)


# ─────────────────────────────────────────────────────────────────────────────
# Module-level singletons
# ─────────────────────────────────────────────────────────────────────────────

validator = InputValidator()
rate_limiter = RateLimiter()


# ─────────────────────────────────────────────────────────────────────────────
# Decorator
# ─────────────────────────────────────────────────────────────────────────────

def rate_limit_check(check_type: str = "command"):
    """
    Slash-command decorator that enforces rate limiting and returns an
    ephemeral error to the user in their language if exceeded.

    Usage:
        @app_commands.command()
        @rate_limit_check("command")
        async def my_cmd(interaction, ...): ...
    """
    def decorator(func: _F) -> _F:
        @wraps(func)
        async def wrapper(self_or_interaction, *args, **kwargs):
            # Handle both bound (self, interaction) and unbound (interaction) cases
            if isinstance(self_or_interaction, discord.Interaction):
                interaction: discord.Interaction = self_or_interaction
                remaining_args = args
            else:
                # self_or_interaction is `self` (Cog), args[0] is interaction
                interaction = args[0]
                remaining_args = args[1:]

            uid = str(interaction.user.id)

            # Determine which rate-limit check to run
            limited = False
            if check_type == "command":
                limited = rate_limiter.check_command(uid)
            elif check_type == "task":
                limited = rate_limiter.check_task_creation(uid)
            elif check_type == "search":
                limited = rate_limiter.check_search(uid)
            elif check_type == "export":
                limited = rate_limiter.check_export(uid)

            if limited:
                lang = config.bot.default_lang
                try:
                    from core.database import db
                    cached_user = db.user_cache.get(uid)
                    if cached_user and getattr(cached_user, "lang", None):
                        lang = cached_user.lang
                except Exception:
                    pass
                secs = rate_limiter.remaining_block_seconds(uid)

                if check_type == "task":
                    msg = t("task_rate_limited", lang,
                            limit=config.rate_limit.tasks_per_hour, seconds=secs)
                else:
                    msg = t("rate_limited", lang, seconds=secs)

                if interaction.response.is_done():
                    await interaction.followup.send(msg, ephemeral=True)
                else:
                    await interaction.response.send_message(msg, ephemeral=True)
                return None

            if isinstance(self_or_interaction, discord.Interaction):
                return await func(self_or_interaction, *remaining_args, **kwargs)
            return await func(self_or_interaction, interaction, *remaining_args, **kwargs)

        return wrapper  # type: ignore[return-value]
    return decorator
