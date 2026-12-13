"""
portal/tokens.py — Dual-tier security tokens for Pillar 4 Micro-Portal.

Tier 1 — Ephemeral HMAC-SHA256 Signed Tokens (stateless, 15-min default TTL):
    Used by /portal/board, /portal/graph, /portal/invoice.
    Format: <base64url(compact_json)>.<base64url(hmac_sha256)>
    Verified in constant time with hmac.compare_digest().

Tier 2 — Rotatable Persistent Hashed Tokens (stored as SHA-256 hex digest in portal_tokens):
    Used by /portal/status/{token}, /feed/{token}.xml, /badge/{token}/{metric}.svg.
    Raw token is shown ONCE to the user via ephemeral Discord reply.
    Lookup bypasses L1 QueryCache so brute-force guesses cannot evict bot cache.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from typing import Any, Optional

from core.config import config
from core.database import db
from portal.models import EphemeralTokenPayload, RotatableTokenRecord

log = logging.getLogger(__name__)

VALID_EPHEMERAL_KINDS = frozenset({"board", "graph", "invoice", "flow"})
VALID_ROTATABLE_TYPES = frozenset({"status", "rss", "badge"})

_FALLBACK_PROCESS_SECRET: Optional[bytes] = None


class PortalTokenError(Exception):
    """Raised when an ephemeral portal token is malformed, forged, expired, or wrong kind."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason  # "invalid" | "expired" | "wrong_kind"
        self.message = message


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    if not text or len(text) > 8192:
        raise PortalTokenError("invalid", "Malformed token encoding.")
    pad = "=" * ((4 - len(text) % 4) % 4)
    try:
        return base64.urlsafe_b64decode((text + pad).encode("ascii"))
    except Exception as exc:
        raise PortalTokenError("invalid", "Malformed base64url token.") from exc


def get_signing_key() -> bytes:
    """
    Resolve HMAC-SHA256 signing key.
    Priority:
      1. PORTAL_HMAC_SECRET env var (checked live so tests/rotations take effect)
      2. config.webserver.portal_hmac_secret
      3. Deterministic derivation from DISCORD_TOKEN (zero-config production default)
      4. Process-ephemeral random 32-byte key (unit test fallback)
    """
    global _FALLBACK_PROCESS_SECRET
    env_secret = os.getenv("PORTAL_HMAC_SECRET", "").strip()
    if env_secret:
        return hashlib.sha256(env_secret.encode("utf-8")).digest()

    cfg_secret = getattr(config.webserver, "portal_hmac_secret", None)
    if cfg_secret:
        return hashlib.sha256(str(cfg_secret).encode("utf-8")).digest()

    bot_token = (os.getenv("DISCORD_TOKEN", "") or getattr(config.bot, "token", "") or "").strip()
    if bot_token:
        return hmac.new(
            bot_token.encode("utf-8"),
            b"todo-bot-portal-hmac-v1",
            hashlib.sha256,
        ).digest()

    if _FALLBACK_PROCESS_SECRET is None:
        _FALLBACK_PROCESS_SECRET = secrets.token_bytes(32)
    return _FALLBACK_PROCESS_SECRET


def sign_ephemeral_token(
    kind: str,
    user_id: str,
    *,
    guild_id: Optional[str] = None,
    project_id: Optional[int] = None,
    opts: Optional[dict[str, Any]] = None,
    ttl_seconds: Optional[int] = None,
    now: Optional[int] = None,
) -> tuple[str, int]:
    """
    Create an HMAC-SHA256 signed ephemeral token.
    Returns (token_str, exp_epoch_seconds).
    """
    if kind not in VALID_EPHEMERAL_KINDS:
        raise ValueError(f"Unsupported ephemeral token kind: {kind!r}")

    ttl = ttl_seconds if ttl_seconds is not None else getattr(config.webserver, "portal_token_ttl_sec", 900)
    ttl = max(60, min(3600, int(ttl)))
    iat = int(time.time()) if now is None else int(now)
    exp = iat + ttl

    payload: dict[str, Any] = {
        "v": 1,
        "kind": kind,
        "uid": str(user_id),
        "gid": str(guild_id) if guild_id is not None else None,
        "pid": int(project_id) if project_id is not None else None,
        "iat": iat,
        "exp": exp,
        "opts": opts or {},
    }
    raw_json = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64u_encode(raw_json)
    sig = hmac.new(get_signing_key(), payload_b64.encode("ascii"), hashlib.sha256).digest()
    sig_b64 = _b64u_encode(sig)
    return f"{payload_b64}.{sig_b64}", exp


def verify_ephemeral_token(
    token: str,
    expected_kind: str,
    *,
    now: Optional[int] = None,
) -> EphemeralTokenPayload:
    """
    Verify HMAC-SHA256 signature, expiration, and kind of an ephemeral token.
    Raises PortalTokenError on any verification failure.
    """
    if not token or "." not in token or token.count(".") != 1:
        raise PortalTokenError("invalid", "Invalid or missing portal access token.")
    if not token.isascii():
        raise PortalTokenError("invalid", "Malformed portal access token.")

    payload_b64, sig_b64 = token.split(".", 1)
    if not payload_b64 or not sig_b64:
        raise PortalTokenError("invalid", "Malformed portal access token.")

    expected_sig = hmac.new(
        get_signing_key(), payload_b64.encode("ascii"), hashlib.sha256
    ).digest()
    provided_sig = _b64u_decode(sig_b64)
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise PortalTokenError("invalid", "Token signature verification failed.")

    try:
        data = json.loads(_b64u_decode(payload_b64).decode("utf-8"))
    except PortalTokenError:
        raise
    except Exception as exc:
        raise PortalTokenError("invalid", "Corrupted token payload.") from exc

    if not isinstance(data, dict) or data.get("v") != 1:
        raise PortalTokenError("invalid", "Unsupported token version.")

    kind = str(data.get("kind", ""))
    if kind != expected_kind:
        raise PortalTokenError("wrong_kind", "Token is not valid for this portal view.")

    try:
        iat = int(data["iat"])
        exp = int(data["exp"])
    except (KeyError, TypeError, ValueError) as exc:
        raise PortalTokenError("invalid", "Token timestamps are invalid.") from exc

    cur = int(time.time()) if now is None else int(now)
    if cur > exp:
        raise PortalTokenError("expired", "This portal link has expired. Run the slash command again for a fresh link.")

    uid = str(data.get("uid") or "").strip()
    if not uid:
        raise PortalTokenError("invalid", "Token missing user identity.")

    gid_raw = data.get("gid")
    gid = str(gid_raw) if gid_raw is not None else None
    pid_raw = data.get("pid")
    pid = int(pid_raw) if pid_raw is not None else None
    opts = data.get("opts")
    if not isinstance(opts, dict):
        opts = {}

    return EphemeralTokenPayload(
        kind=kind,
        uid=uid,
        gid=gid,
        pid=pid,
        iat=iat,
        exp=exp,
        opts=opts,
    )


# ── Tier 2: Rotatable Persistent Hashed Tokens ────────────────────────────────

def create_raw_token() -> str:
    """Return a cryptographically random 256-bit URL-safe token."""
    return secrets.token_urlsafe(32)


def hash_portal_token(token: str) -> str:
    """Return SHA-256 hex digest of a raw portal token (stored in PostgreSQL)."""
    return hashlib.sha256(token.encode("ascii")).hexdigest()


async def upsert_rotatable_token(
    token_type: str,
    user_id: str,
    *,
    guild_id: Optional[str] = None,
    project_id: Optional[int] = None,
) -> tuple[str, bool]:
    """
    Create or atomically rotate a persistent token in portal_tokens.
    Returns (raw_token, was_rotated).
    """
    if token_type not in VALID_ROTATABLE_TYPES:
        raise ValueError(f"Unsupported rotatable token type: {token_type!r}")
    if token_type in ("status", "badge") and project_id is None:
        raise ValueError(f"Token type {token_type!r} requires project_id.")

    raw_token = create_raw_token()
    token_hash = hash_portal_token(raw_token)

    async with db.transaction() as conn:
        if token_type == "rss":
            deactivated = await conn.execute(
                """
                UPDATE portal_tokens
                   SET is_active = FALSE, rotated_at = NOW()
                 WHERE token_type = 'rss'
                   AND user_id = $1
                   AND COALESCE(project_id, 0) = COALESCE($2::integer, 0)
                   AND is_active = TRUE
                """,
                str(user_id),
                project_id,
            )
        else:
            deactivated = await conn.execute(
                """
                UPDATE portal_tokens
                   SET is_active = FALSE, rotated_at = NOW()
                 WHERE token_type = $1
                   AND project_id = $2
                   AND is_active = TRUE
                """,
                token_type,
                int(project_id),  # type: ignore[arg-type]
            )

        await conn.execute(
            """
            INSERT INTO portal_tokens (token_hash, token_type, user_id, guild_id, project_id, is_active)
            VALUES ($1, $2, $3, $4, $5, TRUE)
            """,
            token_hash,
            token_type,
            str(user_id),
            str(guild_id) if guild_id is not None else None,
            int(project_id) if project_id is not None else None,
        )

    was_rotated = not str(deactivated).endswith(" 0")
    return raw_token, was_rotated


async def revoke_rotatable_token(
    token_type: str,
    user_id: str,
    *,
    project_id: Optional[int] = None,
) -> bool:
    """Disable active rotatable token(s) for the given scope. Returns True if any row was revoked."""
    if token_type not in VALID_ROTATABLE_TYPES:
        raise ValueError(f"Unsupported rotatable token type: {token_type!r}")

    if token_type == "rss":
        res = await db.aexecute(
            """
            UPDATE portal_tokens
               SET is_active = FALSE, rotated_at = NOW()
             WHERE token_type = 'rss'
               AND user_id = $1
               AND COALESCE(project_id, 0) = COALESCE($2::integer, 0)
               AND is_active = TRUE
            """,
            (str(user_id), project_id),
        )
    else:
        if project_id is None:
            return False
        res = await db.aexecute(
            """
            UPDATE portal_tokens
               SET is_active = FALSE, rotated_at = NOW()
             WHERE token_type = $1
               AND project_id = $2
               AND is_active = TRUE
            """,
            (token_type, int(project_id)),
        )
    return not str(res).endswith(" 0")


async def resolve_rotatable_token(
    token: str,
    expected_type: str,
) -> Optional[RotatableTokenRecord]:
    """
    Resolve an active rotatable token by SHA-256 hash.
    Bypasses L1 QueryCache (direct pool query) so invalid brute-force tokens
    cannot pollute or evict legitimate bot cache entries.
    """
    if not token or len(token) < 16 or len(token) > 128 or not token.isascii():
        return None
    if expected_type not in VALID_ROTATABLE_TYPES:
        return None

    token_hash = hash_portal_token(token)
    sql = """
        SELECT token_id, token_type, user_id, guild_id, project_id
          FROM portal_tokens
         WHERE token_hash = $1
           AND token_type = $2
           AND is_active = TRUE
         LIMIT 1
    """
    if db._pool is not None:
        async with db.acquire() as conn:
            row = await conn.fetchrow(sql, token_hash, expected_type)
    else:
        # Fallback for unit tests mocking db.fetchone without a live pool
        row = await db.fetchone(sql, (token_hash, expected_type))

    if not row:
        return None

    return RotatableTokenRecord(
        token_id=int(row["token_id"]),
        token_type=str(row["token_type"]),
        user_id=str(row["user_id"]),
        guild_id=str(row["guild_id"]) if row.get("guild_id") is not None else None,
        project_id=int(row["project_id"]) if row.get("project_id") is not None else None,
    )
