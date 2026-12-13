"""
knowledge_base/adr_service.py — Architecture Decision Records (ADR) & Incident Postmortem Engine
(Gen 6.0 Feature 52).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import re
from typing import Any, Mapping, Optional

from core.database import db
from core.security import validator
from knowledge_base.service import DocumentAccessDenied, DocumentNotFound, DocumentValidationError, _verify_scope_access
from utils.helpers import ensure_user

log = logging.getLogger(__name__)

ADR_STATUSES: tuple[str, ...] = ("Proposed", "Accepted", "Rejected", "Deprecated", "Superseded")
ADR_STATUS_EMOJI: dict[str, str] = {
    "Proposed": "🟡",
    "Accepted": "🟢",
    "Rejected": "🔴",
    "Deprecated": "⚪",
    "Superseded": "🔄",
}
_ADR_REF_RE = re.compile(r"^(?:adr[-_\s#]*|#)?(\d{1,8})$", re.IGNORECASE)


class ADRError(Exception):
    """Base exception for ADR and postmortem operations."""


class ADRNotFound(ADRError):
    """Raised when an ADR record cannot be found in this guild."""


class ADRAccessDenied(ADRError):
    """Raised when the user lacks permission for the target project or ADR."""


class ADRValidationError(ADRError):
    """Raised when ADR input fields or status transitions are invalid."""


@dataclass
class ArchitectureDecision:
    """Structured Architecture Decision Record (ADR)."""
    adr_id: int
    adr_number: int
    guild_id: str
    project_id: Optional[int]
    title: str
    status: str
    context: str
    options_text: str
    decision: str
    consequences: str
    superseded_by: Optional[int]
    author_id: Optional[str]
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def code(self) -> str:
        return f"ADR-{self.adr_number:03d}"

    @property
    def status_emoji(self) -> str:
        return ADR_STATUS_EMOJI.get(self.status, "⚪")

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "ArchitectureDecision":
        created = row.get("created_at") or datetime.now(timezone.utc)
        updated = row.get("updated_at") or datetime.now(timezone.utc)
        if isinstance(created, str):
            created = datetime.fromisoformat(created)
        if isinstance(updated, str):
            updated = datetime.fromisoformat(updated)
        return cls(
            adr_id=int(row["adr_id"]),
            adr_number=int(row["adr_number"]),
            guild_id=str(row["guild_id"]),
            project_id=int(row["project_id"]) if row.get("project_id") is not None else None,
            title=str(row["title"]),
            status=str(row.get("status") or "Proposed"),
            context=str(row.get("context") or ""),
            options_text=str(row.get("options_text") or ""),
            decision=str(row.get("decision") or ""),
            consequences=str(row.get("consequences") or ""),
            superseded_by=int(row["superseded_by"]) if row.get("superseded_by") is not None else None,
            author_id=str(row["author_id"]) if row.get("author_id") is not None else None,
            created_at=created,
            updated_at=updated,
        )


def parse_adr_number(ref: str | int) -> Optional[int]:
    """Parse 'ADR-003', '#3', or '3' into integer 3."""
    if isinstance(ref, int):
        return ref if ref > 0 else None
    m = _ADR_REF_RE.match(str(ref or "").strip())
    return int(m.group(1)) if m else None


def format_adr_markdown(adr: ArchitectureDecision) -> str:
    """Render an ADR into standard MADR Markdown format."""
    ts = adr.updated_at.strftime("%Y-%m-%d %H:%M UTC") if isinstance(adr.updated_at, datetime) else str(adr.updated_at)[:16]
    parts = [
        f"# {adr.code}: {adr.title}",
        "",
        f"- **Status:** {adr.status}",
        f"- **Author:** <@{adr.author_id or '0'}>",
        f"- **Updated:** {ts}",
    ]
    if adr.superseded_by:
        parts.append(f"- **Superseded By:** ADR ID #{adr.superseded_by}")
    parts.extend([
        "",
        "## Context",
        adr.context or "_(none)_",
        "",
        "## Considered Options",
        adr.options_text or "_(none)_",
        "",
        "## Decision",
        adr.decision or "_(none)_",
        "",
        "## Consequences",
        adr.consequences or "_(none)_",
        "",
    ])
    return "\n".join(parts)


async def create_adr(
    guild_id: str,
    author_id: str,
    title: str,
    context: str,
    decision: str,
    *,
    options_text: str = "",
    consequences: str = "",
    project_id: Optional[int] = None,
    status: str = "Proposed",
    is_guild_admin: bool = False,
) -> ArchitectureDecision:
    """Create a new numbered Architecture Decision Record inside a guild/project."""
    clean_title = validator.sanitize(title, 150)
    clean_ctx = validator.sanitize(context, 3000)
    clean_opt = validator.sanitize(options_text or "", 2000)
    clean_dec = validator.sanitize(decision, 3000)
    clean_cons = validator.sanitize(consequences or "", 2000)
    if not clean_title or not clean_ctx or not clean_dec:
        raise ADRValidationError("adr_invalid_input")

    norm_status = status if status in ADR_STATUSES else "Proposed"
    if project_id is not None:
        try:
            await _verify_scope_access(
                guild_id=guild_id,
                user_id=author_id,
                project_id=project_id,
                require_write=True,
                is_guild_admin=is_guild_admin,
            )
        except DocumentAccessDenied as exc:
            raise ADRAccessDenied(str(exc)) from exc
        except DocumentValidationError as exc:
            raise ADRValidationError(str(exc)) from exc

    await ensure_user(author_id)

    if getattr(db, "_pool", None) is not None:
        async with db.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"adr:{guild_id}",
                )
                max_row = await conn.fetchrow(
                    "SELECT COALESCE(MAX(adr_number), 0) AS max_num FROM architecture_decisions WHERE guild_id = $1",
                    guild_id,
                )
                next_num = int((max_row["max_num"] if max_row else 0) or 0) + 1
                inserted = await conn.fetchrow(
                    """INSERT INTO architecture_decisions
                           (adr_number, guild_id, project_id, title, status, context, options_text, decision, consequences, author_id)
                       VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                       RETURNING adr_id, adr_number, guild_id, project_id, title, status, context,
                                 options_text, decision, consequences, superseded_by, author_id, created_at, updated_at""",
                    next_num,
                    guild_id,
                    project_id,
                    clean_title,
                    norm_status,
                    clean_ctx,
                    clean_opt,
                    clean_dec,
                    clean_cons,
                    author_id,
                )
                row = dict(inserted)
    else:
        max_row = await db.afetchone(
            "SELECT COALESCE(MAX(adr_number), 0) AS max_num FROM architecture_decisions WHERE guild_id = $1",
            (guild_id,),
        )
        next_num = int((max_row or {}).get("max_num") or 0) + 1

        row = await db.afetchone(
            """INSERT INTO architecture_decisions
                   (adr_number, guild_id, project_id, title, status, context, options_text, decision, consequences, author_id)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
               RETURNING adr_id, adr_number, guild_id, project_id, title, status, context,
                         options_text, decision, consequences, superseded_by, author_id, created_at, updated_at""",
            (next_num, guild_id, project_id, clean_title, norm_status, clean_ctx, clean_opt, clean_dec, clean_cons, author_id),
        )
    db.query_cache.invalidate_table("architecture_decisions")
    await db.alog_action(author_id, "adr_created", str(row["adr_id"]), f"ADR-{next_num:03d} {clean_title}")
    return ArchitectureDecision.from_row(row)


async def get_adr(
    guild_id: str,
    adr_ref: str | int,
    user_id: str,
    *,
    is_guild_admin: bool = False,
) -> ArchitectureDecision:
    """Fetch an ADR by `adr_number` (e.g. ADR-003 or 3) within `guild_id`."""
    num = parse_adr_number(adr_ref)
    if num is None:
        raise ADRNotFound("adr_not_found")
    row = await db.afetchone(
        """SELECT adr_id, adr_number, guild_id, project_id, title, status, context,
                  options_text, decision, consequences, superseded_by, author_id, created_at, updated_at
           FROM architecture_decisions
           WHERE guild_id = $1 AND (adr_number = $2 OR adr_id = $2)
           ORDER BY CASE WHEN adr_number = $2 THEN 0 ELSE 1 END
           LIMIT 1""",
        (guild_id, num),
    )
    if not row:
        raise ADRNotFound("adr_not_found")
    adr = ArchitectureDecision.from_row(row)
    if adr.project_id is not None:
        try:
            await _verify_scope_access(
                guild_id=guild_id,
                user_id=user_id,
                project_id=adr.project_id,
                require_write=False,
                is_guild_admin=is_guild_admin,
            )
        except DocumentAccessDenied as exc:
            raise ADRAccessDenied(str(exc)) from exc
        except DocumentValidationError as exc:
            raise ADRAccessDenied(str(exc)) from exc
    return adr


async def list_adrs(
    guild_id: str,
    user_id: str,
    *,
    project_id: Optional[int] = None,
    status: Optional[str] = None,
    limit: int = 25,
    is_guild_admin: bool = False,
) -> list[ArchitectureDecision]:
    """List Architecture Decision Records in a guild (optionally filtered by project/status)."""
    if project_id is not None:
        try:
            await _verify_scope_access(
                guild_id=guild_id,
                user_id=user_id,
                project_id=project_id,
                require_write=False,
                is_guild_admin=is_guild_admin,
            )
        except DocumentAccessDenied as exc:
            raise ADRAccessDenied(str(exc)) from exc
        except DocumentValidationError as exc:
            raise ADRValidationError(str(exc)) from exc

    where = ["a.guild_id = $1"]
    params: list[Any] = [guild_id]
    idx = 2
    if project_id is not None:
        where.append(f"a.project_id = ${idx}")
        params.append(project_id)
        idx += 1
    elif is_guild_admin:
        where.append(
            f"(a.project_id IS NULL OR p.guild_id = $1 OR p.owner_id = ${idx} OR EXISTS ("
            f"SELECT 1 FROM project_members pm WHERE pm.project_id = a.project_id AND pm.user_id = ${idx}))"
        )
        params.append(user_id)
        idx += 1
    else:
        where.append(
            f"(a.project_id IS NULL OR p.owner_id = ${idx} OR EXISTS ("
            f"SELECT 1 FROM project_members pm WHERE pm.project_id = a.project_id AND pm.user_id = ${idx}))"
        )
        params.append(user_id)
        idx += 1

    if status and status in ADR_STATUSES:
        where.append(f"a.status = ${idx}")
        params.append(status)
        idx += 1

    params.append(max(1, min(50, int(limit))))
    rows = await db.afetchall(
        f"""SELECT a.adr_id, a.adr_number, a.guild_id, a.project_id, a.title, a.status,
                   a.context, a.options_text, a.decision, a.consequences, a.superseded_by,
                   a.author_id, a.created_at, a.updated_at
            FROM architecture_decisions a
            LEFT JOIN projects p ON p.project_id = a.project_id
            WHERE {' AND '.join(where)}
            ORDER BY a.adr_number DESC
            LIMIT ${idx}""",
        tuple(params),
    )
    return [ArchitectureDecision.from_row(r) for r in (rows or [])]


async def update_adr_status(
    guild_id: str,
    adr_ref: str | int,
    new_status: str,
    actor_id: str,
    *,
    superseded_by_ref: Optional[str | int] = None,
    is_guild_admin: bool = False,
) -> ArchitectureDecision:
    """Transition an ADR's lifecycle status (Proposed / Accepted / Rejected / Deprecated / Superseded)."""
    if new_status not in ADR_STATUSES:
        raise ADRValidationError("adr_invalid_status")

    adr = await get_adr(guild_id, adr_ref, actor_id, is_guild_admin=is_guild_admin)
    if adr.project_id is not None:
        try:
            await _verify_scope_access(
                guild_id=guild_id,
                user_id=actor_id,
                project_id=adr.project_id,
                require_write=True,
                is_guild_admin=is_guild_admin,
            )
        except DocumentAccessDenied as exc:
            raise ADRAccessDenied(str(exc)) from exc
    elif adr.author_id != actor_id and not is_guild_admin:
        raise ADRAccessDenied("permission_denied")

    sup_id: Optional[int] = adr.superseded_by
    if new_status == "Superseded" and superseded_by_ref is not None:
        target = await get_adr(guild_id, superseded_by_ref, actor_id, is_guild_admin=is_guild_admin)
        if target.adr_id == adr.adr_id:
            raise ADRValidationError("adr_self_supersede")
        sup_id = target.adr_id

    row = await db.afetchone(
        """UPDATE architecture_decisions
              SET status = $1,
                  superseded_by = $2,
                  updated_at = NOW()
            WHERE adr_id = $3
           RETURNING adr_id, adr_number, guild_id, project_id, title, status, context,
                     options_text, decision, consequences, superseded_by, author_id, created_at, updated_at""",
        (new_status, sup_id, adr.adr_id),
    )
    db.query_cache.invalidate_table("architecture_decisions")
    await db.alog_action(actor_id, "adr_status_updated", str(adr.adr_id), f"{adr.code} -> {new_status}")
    return ArchitectureDecision.from_row(row)


# ─────────────────────────────────────────────────────────────────────────────
# Automated Incident Postmortem Generator (/decision postmortem)
# ─────────────────────────────────────────────────────────────────────────────

def _coerce_dt(val: Any) -> datetime:
    if isinstance(val, datetime):
        return val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
    if isinstance(val, str):
        try:
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def _format_duration_human(seconds: float) -> str:
    secs = max(0, int(round(seconds)))
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    parts.append(f"{mins}m")
    return " ".join(parts)


async def generate_incident_postmortem(
    task_id: int,
    guild_id: str,
    actor_id: str,
    *,
    is_guild_admin: bool = False,
) -> dict[str, Any]:
    """
    Assemble an automated Incident Postmortem Markdown report from:
      - tasks metadata (created_at, started_at, completed_at, priority, description)
      - audit_log timeline events
      - task_comments discussion threads
      - task_review_events (approvals & changes requested)
    """
    from history_reporting.service import _fetch_accessible_task_row

    task_row = await _fetch_accessible_task_row(
        task_id, actor_id, is_guild_admin=is_guild_admin, guild_id=guild_id
    )
    if not task_row:
        raise DocumentNotFound("task_not_found")

    audit_rows = await db.afetchall(
        """SELECT user_id, action, detail, created_at
           FROM audit_log
           WHERE target_id = $1
             AND (action LIKE 'task_%' OR action LIKE 'review_%' OR action IN ('checklist_toggled', 'template_used'))
           ORDER BY created_at ASC
           LIMIT 100""",
        (str(task_id),),
    )
    comment_rows = await db.afetchall(
        """SELECT comment_id, parent_comment_id, user_id, content, created_at
           FROM task_comments
           WHERE task_id = $1
           ORDER BY created_at ASC
           LIMIT 50""",
        (task_id,),
    )
    review_rows = await db.afetchall(
        """SELECT reviewer_id, decision, feedback, created_at
           FROM task_review_events
           WHERE task_id = $1
           ORDER BY created_at ASC
           LIMIT 30""",
        (task_id,),
    )

    timeline: list[tuple[datetime, str]] = []
    created_dt = _coerce_dt(task_row.get("created_at"))
    timeline.append((created_dt, f"🚨 **Incident Opened** by <@{task_row['owner_id']}> — `{task_row['task']}` (P{task_row.get('priority', 0)})"))

    for ar in (audit_rows or []):
        dt = _coerce_dt(ar.get("created_at"))
        detail = f" — {ar['detail'][:120]}" if ar.get("detail") else ""
        timeline.append((dt, f"⚙️ `{ar['action']}` by <@{ar['user_id']}>{detail}"))

    for rr in (review_rows or []):
        dt = _coerce_dt(rr.get("created_at"))
        icon = {"approved": "✅", "changes_requested": "🔁", "submitted": "📤"}.get(str(rr["decision"]), "🔎")
        fb = f": {str(rr['feedback'])[:140]}" if rr.get("feedback") else ""
        timeline.append((dt, f"{icon} **Review {rr['decision']}** by <@{rr['reviewer_id']}>{fb}"))

    for cr in (comment_rows or []):
        dt = _coerce_dt(cr.get("created_at"))
        reply_tag = f" (reply to #{cr['parent_comment_id']})" if cr.get("parent_comment_id") else ""
        snippet = str(cr["content"]).replace("\n", " ")[:160]
        timeline.append((dt, f"💬 **Comment #{cr['comment_id']}**{reply_tag} by <@{cr['user_id']}>: {snippet}"))

    timeline.sort(key=lambda item: item[0])

    # Compute Time-to-Resolve (TTR)
    end_dt = timeline[-1][0] if len(timeline) > 1 else datetime.now(timezone.utc)
    if str(task_row.get("status")) == "Completed":
        comp_events = [dt for dt, msg in timeline if "task_completed" in msg]
        if comp_events:
            end_dt = comp_events[-1]
    ttr_str = _format_duration_human((end_dt - created_dt).total_seconds())

    participants = sorted(
        {str(task_row["owner_id"])}
        | {str(r["user_id"]) for r in (audit_rows or []) if r.get("user_id")}
        | {str(r["user_id"]) for r in (comment_rows or []) if r.get("user_id")}
        | {str(r["reviewer_id"]) for r in (review_rows or []) if r.get("reviewer_id")}
    )

    md_lines = [
        f"# Incident Postmortem: Task #{task_id} — {task_row['task']}",
        "",
        "## Executive Summary",
        f"- **Task ID:** `#{task_id}`",
        f"- **Current Status:** `{task_row.get('status', 'Pending')}` · **Severity/Priority:** `P{task_row.get('priority', 0)}`",
        f"- **Opened:** `{created_dt.strftime('%Y-%m-%d %H:%M UTC')}`",
        f"- **Elapsed / Time-to-Resolve (TTR):** `{ttr_str}`",
        f"- **Participants ({len(participants)}):** " + ", ".join(f"<@{p}>" for p in participants[:15]),
        f"- **Activity Volume:** `{len(audit_rows or [])}` audit events · `{len(comment_rows or [])}` comments · `{len(review_rows or [])}` review decisions",
        "",
        "## Root Cause & Description",
        str(task_row.get("description") or "_(No description recorded — fill in root cause analysis after team review)_"),
        "",
        "## Chronological Incident Timeline",
    ]
    for dt, entry in timeline[:45]:
        md_lines.append(f"- `{dt.strftime('%Y-%m-%d %H:%M')}` {entry}")

    md_lines.extend([
        "",
        "## Action Items & Prevention",
        "- [ ] Document permanent fix and link related `[[doc-slug]]` runbook",
        "- [ ] Add regression test / monitoring alert to prevent recurrence",
    ])
    markdown = "\n".join(md_lines)

    return {
        "task_id": task_id,
        "task_title": str(task_row["task"]),
        "project_id": task_row.get("project_id"),
        "status": str(task_row.get("status", "Pending")),
        "priority": int(task_row.get("priority") or 0),
        "ttr": ttr_str,
        "event_count": len(timeline),
        "participants": participants,
        "markdown": markdown,
    }
