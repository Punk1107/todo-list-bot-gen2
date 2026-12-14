"""
monitoring/audit_ledger.py — Tamper-Evident SHA-256 Hash-Chained Audit Ledger
(Gen 6.0 Feature 63 — /admin audit-verify).

Computes canonical SHA-256 links:
    entry_hash = SHA256(prev_hash || target_id || actor_id || action || timestamp || detail)

Verifies both link continuity (`prev_hash` == previous `entry_hash`, catching row deletions)
and payload integrity (recomputed `SHA256` == stored `entry_hash`, catching row edits).
100% Python stdlib (`hashlib`).
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
from typing import Any, Mapping, Optional, Sequence

from core.database import db

GENESIS_HASH = "0" * 64


def _canonical_ts(ts: Any) -> str:
    """Normalize datetime/string timestamps to second-precision ISO-8601 UTC string."""
    if isinstance(ts, datetime):
        dt = ts.astimezone(timezone.utc) if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
        return dt.replace(microsecond=0).isoformat()
    raw = str(ts or "").strip()
    if not raw:
        return ""
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        dt = parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        return dt.replace(microsecond=0).isoformat()
    except ValueError:
        return raw[:19]


def compute_audit_entry_hash(
    *,
    prev_hash: str,
    target_id: Optional[str],
    actor_id: str,
    action: str,
    timestamp: Any,
    detail: Optional[str] = None,
) -> str:
    """Compute SHA-256 hex digest for a single audit_log ledger record."""
    payload = "|".join(
        (
            str(prev_hash or GENESIS_HASH),
            str(target_id or ""),
            str(actor_id or ""),
            str(action or ""),
            _canonical_ts(timestamp),
            str(detail or ""),
        )
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass
class AuditChainReport:
    """Verification result of the tamper-evident SHA-256 audit ledger."""
    valid: bool
    total_checked: int
    legacy_unchained: int
    head_hash: str
    first_log_id: Optional[int] = None
    last_log_id: Optional[int] = None
    broken_links: list[dict[str, Any]] = field(default_factory=list)


def verify_hash_chain(rows: Sequence[Mapping[str, Any]]) -> AuditChainReport:
    """
    Verify hash-chain integrity across an ordered (`log_id ASC`) sequence of `audit_log` rows.
    Rows created prior to Schema v59 (`entry_hash is None`) are counted as `legacy_unchained`.
    """
    legacy = 0
    checked = 0
    expected_prev: Optional[str] = None
    head_hash = GENESIS_HASH
    first_id: Optional[int] = None
    last_id: Optional[int] = None
    broken: list[dict[str, Any]] = []

    for row in rows:
        stored_hash = row.get("entry_hash")
        if not stored_hash:
            legacy += 1
            continue

        lid = int(row.get("log_id") or 0)
        stored_prev = str(row.get("prev_hash") or "")
        stored_hash_s = str(stored_hash)

        if first_id is None:
            first_id = lid
            # First chained record must anchor to GENESIS_HASH (or its own prev_hash when verifying a slice)
            if expected_prev is None:
                expected_prev = stored_prev or GENESIS_HASH

        if expected_prev is not None and stored_prev != expected_prev:
            broken.append(
                {
                    "log_id": lid,
                    "reason": "broken_prev_link",
                    "expected_prev": expected_prev[:16],
                    "actual_prev": stored_prev[:16],
                }
            )

        recomputed = compute_audit_entry_hash(
            prev_hash=stored_prev,
            target_id=row.get("target_id"),
            actor_id=str(row.get("user_id") or ""),
            action=str(row.get("action") or ""),
            timestamp=row.get("created_at"),
            detail=row.get("detail"),
        )
        if recomputed != stored_hash_s:
            broken.append(
                {
                    "log_id": lid,
                    "reason": "hash_mismatch",
                    "expected_hash": recomputed[:16],
                    "actual_hash": stored_hash_s[:16],
                }
            )

        expected_prev = stored_hash_s
        head_hash = stored_hash_s
        last_id = lid
        checked += 1

    return AuditChainReport(
        valid=(len(broken) == 0),
        total_checked=checked,
        legacy_unchained=legacy,
        head_hash=head_hash,
        first_log_id=first_id,
        last_log_id=last_id,
        broken_links=broken[:20],
    )


async def verify_audit_ledger_db(*, limit: int = 5000) -> AuditChainReport:
    """Fetch audit_log entries from PostgreSQL and verify the SHA-256 hash chain."""
    safe_lim = max(1, min(50_000, int(limit)))
    # Fetch the most recent `safe_lim` rows then verify in chronological log_id ASC order
    rows = await db.afetchall(
        """SELECT log_id, user_id, action, target_id, detail, created_at, prev_hash, entry_hash
           FROM (
               SELECT log_id, user_id, action, target_id, detail, created_at, prev_hash, entry_hash
               FROM audit_log
               ORDER BY log_id DESC
               LIMIT $1
           ) sub
           ORDER BY log_id ASC""",
        (safe_lim,),
    )
    return await asyncio.to_thread(verify_hash_chain, [dict(r) for r in (rows or [])])
