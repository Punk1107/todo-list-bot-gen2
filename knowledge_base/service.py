"""
knowledge_base/service.py — CRUD, access control, and PostgreSQL tsvector Hybrid FTS for /doc.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Optional

from core.database import db
from core.security import validator
from knowledge_base.models import (
    DocBacklink,
    DocDiffResult,
    DocRevision,
    DocType,
    ProjectDocument,
    slugify_title,
)
from utils.helpers import ensure_user

log = logging.getLogger(__name__)

MAX_DOC_TITLE_LEN = 150
MAX_DOC_CONTENT_LEN = 12000

_CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_WIKI_LINK_RE = re.compile(r"\[\[([^\[\]\n]{1,120})\]\]")
_TASK_REF_RE = re.compile(r"^#(\d{1,10})$")


def _db_can_query(fn: Any) -> bool:
    """Return True when DB pool is active or the method is explicitly mocked in unit tests."""
    return getattr(db, "_pool", None) is not None or hasattr(fn, "assert_called")


def parse_wiki_links(content_markdown: str) -> tuple[list[str], list[int]]:
    """
    Parse [[doc-slug]] and [[#task_id]] links from Markdown (ignoring fenced code blocks).
    Supports Obsidian-style aliases like [[doc-slug|Display Label]].
    Returns (unique_doc_slugs_lower, unique_task_ids).
    """
    stripped = _CODE_FENCE_RE.sub("", content_markdown or "")
    doc_slugs: list[str] = []
    task_ids: list[int] = []
    seen_slugs: set[str] = set()
    seen_tasks: set[int] = set()

    for match in _WIKI_LINK_RE.finditer(stripped):
        raw = match.group(1).split("|", 1)[0].strip()
        if not raw:
            continue
        t_m = _TASK_REF_RE.match(raw)
        if t_m:
            tid = int(t_m.group(1))
            if 0 < tid <= 2_147_483_647 and tid not in seen_tasks:
                seen_tasks.add(tid)
                task_ids.append(tid)
        else:
            slug = slugify_title(raw)
            if slug and slug not in seen_slugs:
                seen_slugs.add(slug)
                doc_slugs.append(slug)
    return doc_slugs, task_ids


class DocumentNotFound(Exception):
    """Raised when a document does not exist in the requested guild."""


class DocumentAccessDenied(Exception):
    """Raised when the user lacks permission to read, edit, or delete a document."""


class DocumentValidationError(Exception):
    """Raised when document title, slug, or content fails validation."""


async def _verify_scope_access(
    guild_id: str,
    user_id: str,
    project_id: Optional[int] = None,
    task_id: Optional[int] = None,
    require_write: bool = False,
    is_guild_admin: bool = False,
    allow_deleted_task: bool = False,
) -> Optional[int]:
    """Validate linked project_id / task_id permissions and infer project_id from task if omitted."""
    resolved_project_id = project_id
    task_is_private = False
    task_owner_id: Optional[str] = None

    if task_id is not None:
        t_row = await db.afetchone(
            """SELECT task_id, owner_id, project_id, guild_id, is_private, is_deleted
               FROM tasks WHERE task_id = $1""",
            (task_id,),
        )
        if not t_row or t_row.get("is_deleted"):
            if not allow_deleted_task:
                raise DocumentValidationError("doc_task_not_found")
            # Preserve privacy/owner metadata even when the linked task was soft-deleted
            if t_row is not None:
                task_owner_id = str(t_row["owner_id"]) if t_row.get("owner_id") is not None else None
                task_is_private = bool(t_row.get("is_private"))
            t_row = None
        if t_row is not None:
            t_guild = t_row.get("guild_id")
            t_proj = t_row.get("project_id")
            task_owner_id = str(t_row["owner_id"])
            task_is_private = bool(t_row.get("is_private"))

            if t_guild is None:
                # Personal DM task: strictly accessible only by its owner (never guild admins)
                if task_owner_id != user_id:
                    raise DocumentAccessDenied("permission_denied")
            elif t_proj is None and str(t_guild) != guild_id:
                raise DocumentAccessDenied("permission_denied")

            if t_proj is not None:
                if resolved_project_id is not None and int(t_proj) != resolved_project_id:
                    raise DocumentValidationError("doc_task_project_mismatch")
                resolved_project_id = int(t_proj)
            elif task_owner_id != user_id and (task_is_private or not is_guild_admin):
                raise DocumentAccessDenied("permission_denied")
        elif task_is_private and resolved_project_id is None and task_owner_id != user_id:
            raise DocumentAccessDenied("permission_denied")

    if resolved_project_id is not None:
        from collaboration import service as collab_service
        try:
            proj = await collab_service.get_project(resolved_project_id, guild_id)
        except collab_service.ProjectNotFound:
            raise DocumentValidationError("doc_project_not_found")
        is_home_admin = is_guild_admin and str(proj.guild_id) == str(guild_id)
        if not is_home_admin and proj.owner_id != user_id:
            role = await collab_service.get_member_role(resolved_project_id, user_id)
            if role is None:
                raise DocumentAccessDenied("proj_no_permission")
            if require_write and role not in ("member", "lead"):
                raise DocumentAccessDenied("proj_no_permission")
            if task_is_private and role != "lead" and task_owner_id != user_id:
                raise DocumentAccessDenied("permission_denied")

    return resolved_project_id


async def _ensure_unique_slug(
    guild_id: str,
    project_id: Optional[int],
    raw_slug: str,
    exclude_doc_id: Optional[int] = None,
) -> str:
    """Guarantee a collision-free slug within ``(guild_id, COALESCE(project_id, 0))``."""
    base = slugify_title(raw_slug)
    prefix = base[:50]
    escaped_prefix = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = await db.afetchall(
        """SELECT doc_id, LOWER(slug) AS slug
           FROM project_documents
           WHERE COALESCE(guild_id, '') = $1
             AND COALESCE(project_id, 0) = $2
             AND slug IS NOT NULL
             AND LOWER(slug) LIKE $3 ESCAPE '\\'
           LIMIT 200""",
        (guild_id, project_id or 0, f"{escaped_prefix}%"),
    )
    existing = {
        str(r["slug"])
        for r in (rows or [])
        if exclude_doc_id is None or int(r["doc_id"]) != exclude_doc_id
    }
    if base not in existing:
        return base
    idx = 2
    while True:
        suffix = f"-{idx}"
        stem = base[: 60 - len(suffix)].rstrip("-_") or "doc"
        candidate = f"{stem}{suffix}"
        if candidate not in existing:
            return candidate
        idx += 1


def _normalize_doc_type(doc_type: Optional[str]) -> str:
    val = (doc_type or DocType.GENERAL.value).strip().lower()
    valid = {d.value for d in DocType}
    return val if val in valid else DocType.GENERAL.value


async def create_document(
    guild_id: str,
    author_id: str,
    title: str,
    content_markdown: str,
    doc_type: str = DocType.GENERAL.value,
    project_id: Optional[int] = None,
    task_id: Optional[int] = None,
    slug: Optional[str] = None,
    is_guild_admin: bool = False,
) -> ProjectDocument:
    """Create a new Markdown wiki page inside a guild (project-scoped, task-linked, or SOP)."""
    clean_title = validator.sanitize(title, MAX_DOC_TITLE_LEN)
    # Note: sanitize strips control chars while keeping valid Markdown syntax like `---`.
    clean_body = validator.sanitize(content_markdown, MAX_DOC_CONTENT_LEN)
    if not clean_title:
        raise DocumentValidationError("doc_invalid_title")
    if not clean_body:
        raise DocumentValidationError("doc_empty_content")

    resolved_project_id = await _verify_scope_access(
        guild_id=guild_id,
        user_id=author_id,
        project_id=project_id,
        task_id=task_id,
        require_write=True,
        is_guild_admin=is_guild_admin,
    )
    await ensure_user(author_id)

    unique_slug = await _ensure_unique_slug(
        guild_id=guild_id,
        project_id=resolved_project_id,
        raw_slug=slug or clean_title,
    )
    norm_type = _normalize_doc_type(doc_type)

    import asyncpg
    import secrets
    row = None
    for attempt in range(3):
        candidate_slug = unique_slug if attempt == 0 else f"{unique_slug[:50]}-{secrets.token_hex(3)}"
        try:
            row = await db.afetchone(
                """INSERT INTO project_documents
                       (guild_id, project_id, task_id, title, slug, doc_type, content_markdown, author_id)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                   RETURNING doc_id, guild_id, project_id, task_id, title, slug, doc_type,
                             content_markdown, author_id, created_at, updated_at""",
                (guild_id, resolved_project_id, task_id, clean_title, candidate_slug, norm_type, clean_body, author_id),
            )
            break
        except asyncpg.UniqueViolationError:
            if attempt == 2:
                raise DocumentValidationError("doc_slug_conflict")
    db.query_cache.invalidate_table("project_documents")
    await db.alog_action(author_id, "doc_created", str(row["doc_id"]), clean_title)
    if resolved_project_id:
        from collaboration import service as collab_service
        await collab_service.log_activity(
            resolved_project_id, guild_id, author_id, "doc_created", f"#{row['doc_id']} {clean_title}"
        )
    created_doc = ProjectDocument.from_row(row)
    if _db_can_query(db.aexecute):
        try:
            await sync_doc_backlinks(
                doc_id=created_doc.doc_id,
                guild_id=guild_id,
                project_id=resolved_project_id,
                content_markdown=clean_body,
            )
        except Exception as exc:
            log.warning("Backlink sync after create_document(%s) failed: %s", created_doc.doc_id, exc)
    return created_doc


async def get_document(
    guild_id: str,
    doc_ref: str | int,
    user_id: str,
    is_guild_admin: bool = False,
) -> ProjectDocument:
    """Fetch a single document by numeric ``doc_id`` or ``slug`` (case-insensitive) within ``guild_id``."""
    ref_str = str(doc_ref).strip()
    is_valid_int4 = ref_str.isascii() and ref_str.isdigit() and 0 < int(ref_str) <= 2_147_483_647
    if is_valid_int4:
        row = await db.afetchone(
            """SELECT pd.doc_id, pd.guild_id, pd.project_id, pd.task_id, pd.title, pd.slug,
                      pd.doc_type, pd.content_markdown, pd.author_id, pd.created_at, pd.updated_at,
                      p.name AS project_name
               FROM project_documents pd
               LEFT JOIN projects p ON p.project_id = pd.project_id
               WHERE pd.doc_id = $1 AND (
                   pd.guild_id = $2
                   OR p.guild_id = $2
                   OR EXISTS (
                       SELECT 1 FROM project_federation_guilds pfg
                       WHERE pfg.project_id = pd.project_id AND pfg.guild_id = $2 AND pfg.status = 'active'
                   )
               )""",
            (int(ref_str), guild_id),
        )
    else:
        row = await db.afetchone(
            """SELECT pd.doc_id, pd.guild_id, pd.project_id, pd.task_id, pd.title, pd.slug,
                      pd.doc_type, pd.content_markdown, pd.author_id, pd.created_at, pd.updated_at,
                      p.name AS project_name
               FROM project_documents pd
               LEFT JOIN projects p ON p.project_id = pd.project_id
               WHERE (
                   pd.guild_id = $1
                   OR p.guild_id = $1
                   OR EXISTS (
                       SELECT 1 FROM project_federation_guilds pfg
                       WHERE pfg.project_id = pd.project_id AND pfg.guild_id = $1 AND pfg.status = 'active'
                   )
               )
                 AND LOWER(pd.slug) = LOWER($2)
               ORDER BY pd.updated_at DESC
               LIMIT 1""",
            (guild_id, ref_str),
        )
    if not row:
        raise DocumentNotFound("doc_not_found")

    doc = ProjectDocument.from_row(row)
    await _verify_scope_access(
        guild_id=guild_id,
        user_id=user_id,
        project_id=doc.project_id,
        task_id=doc.task_id,
        require_write=False,
        is_guild_admin=is_guild_admin,
        allow_deleted_task=(is_guild_admin or doc.author_id == user_id or doc.project_id is not None),
    )
    return doc


async def update_document(
    guild_id: str,
    doc_id: int,
    actor_id: str,
    title: Optional[str] = None,
    content_markdown: Optional[str] = None,
    doc_type: Optional[str] = None,
    is_guild_admin: bool = False,
) -> ProjectDocument:
    """Update a wiki document's title, body, or type."""
    doc = await get_document(guild_id, doc_id, actor_id, is_guild_admin=is_guild_admin)

    if doc.project_id is not None:
        await _verify_scope_access(
            guild_id=guild_id,
            user_id=actor_id,
            project_id=doc.project_id,
            require_write=True,
            is_guild_admin=is_guild_admin,
        )
    elif doc.author_id != actor_id and not is_guild_admin:
        raise DocumentAccessDenied("permission_denied")

    new_title = validator.sanitize(title, MAX_DOC_TITLE_LEN) if title is not None else doc.title
    new_body = (
        validator.sanitize(content_markdown, MAX_DOC_CONTENT_LEN)
        if content_markdown is not None
        else doc.content_markdown
    )
    if not new_title:
        raise DocumentValidationError("doc_invalid_title")
    if not new_body:
        raise DocumentValidationError("doc_empty_content")

    new_type = _normalize_doc_type(doc_type) if doc_type is not None else doc.doc_type

    # Feature 50: Record pre-edit snapshot in doc_revisions whenever title/content changes
    if (new_title != doc.title or new_body != doc.content_markdown) and _db_can_query(db.aexecute):
        try:
            await record_doc_revision(
                doc_id=doc_id,
                edited_by=actor_id,
                previous_title=doc.title,
                new_title=new_title,
                previous_content=doc.content_markdown,
                new_content=new_body,
                change_source="edit",
            )
        except Exception as exc:
            log.warning("Doc revision snapshot failed for doc %s: %s", doc_id, exc)

    row = await db.afetchone(
        """UPDATE project_documents
              SET title = $1,
                  content_markdown = $2,
                  doc_type = $3,
                  updated_at = NOW()
            WHERE doc_id = $4
           RETURNING doc_id, guild_id, project_id, task_id, title, slug, doc_type,
                     content_markdown, author_id, created_at, updated_at""",
        (new_title, new_body, new_type, doc_id),
    )
    db.query_cache.invalidate_table("project_documents")
    await db.alog_action(actor_id, "doc_updated", str(doc_id), new_title)
    if doc.project_id:
        from collaboration import service as collab_service
        await collab_service.log_activity(
            doc.project_id, guild_id, actor_id, "doc_updated", f"#{doc_id} {new_title}"
        )
    updated_doc = ProjectDocument.from_row(row)
    if _db_can_query(db.aexecute):
        try:
            await sync_doc_backlinks(
                doc_id=updated_doc.doc_id,
                guild_id=guild_id,
                project_id=doc.project_id,
                content_markdown=new_body,
            )
        except Exception as exc:
            log.warning("Backlink sync after update_document(%s) failed: %s", doc_id, exc)
    return updated_doc


async def delete_document(
    guild_id: str,
    doc_id: int,
    actor_id: str,
    is_guild_admin: bool = False,
) -> bool:
    """Delete a wiki document (author, project lead/owner, or guild admin only)."""
    doc = await get_document(guild_id, doc_id, actor_id, is_guild_admin=is_guild_admin)

    can_delete = (doc.author_id == actor_id)
    if not can_delete and doc.project_id is not None:
        from collaboration import service as collab_service
        proj = await collab_service.get_project(doc.project_id, guild_id)
        is_home_admin = is_guild_admin and str(proj.guild_id) == str(guild_id)
        if is_home_admin or proj.owner_id == actor_id:
            can_delete = True
        else:
            role = await collab_service.get_member_role(doc.project_id, actor_id)
            can_delete = (role == "lead")
    elif not can_delete:
        can_delete = is_guild_admin

    if not can_delete:
        raise DocumentAccessDenied("permission_denied")

    await db.aexecute("DELETE FROM project_documents WHERE doc_id = $1", (doc_id,))
    db.query_cache.invalidate_table("project_documents")
    await db.alog_action(actor_id, "doc_deleted", str(doc_id), doc.title)
    return True


async def list_or_search_documents(
    guild_id: str,
    user_id: str,
    project_id: Optional[int] = None,
    task_id: Optional[int] = None,
    doc_type: Optional[str] = None,
    query: Optional[str] = None,
    limit: int = 25,
    is_guild_admin: bool = False,
    include_content: bool = True,
) -> list[ProjectDocument]:
    """List wiki documents or search with PostgreSQL ``tsvector`` + ``ILIKE`` hybrid matching."""
    if project_id is not None or task_id is not None:
        await _verify_scope_access(
            guild_id=guild_id,
            user_id=user_id,
            project_id=project_id,
            task_id=task_id,
            require_write=False,
            is_guild_admin=is_guild_admin,
        )

    where = [
        "(pd.guild_id = $1 OR p.guild_id = $1 OR EXISTS ("
        "SELECT 1 FROM project_federation_guilds pfg WHERE pfg.project_id = pd.project_id AND pfg.guild_id = $1 AND pfg.status = 'active'))"
    ]
    params: list[object] = [guild_id]
    idx = 2

    if project_id is not None:
        where.append(f"pd.project_id = ${idx}")
        params.append(project_id)
        idx += 1
    elif is_guild_admin:
        # Home-guild admins can see home-guild projects, but partner-guild admins must still be project members
        where.append(
            f"(pd.project_id IS NULL OR p.guild_id = $1 OR p.owner_id = ${idx} OR EXISTS ("
            f"SELECT 1 FROM project_members pm WHERE pm.project_id = pd.project_id AND pm.user_id = ${idx}))"
        )
        params.append(user_id)
        idx += 1
    else:
        # Restrict project-scoped docs to projects where caller is owner or member; server-wide docs remain visible
        where.append(
            f"(pd.project_id IS NULL OR p.owner_id = ${idx} OR EXISTS ("
            f"SELECT 1 FROM project_members pm WHERE pm.project_id = pd.project_id AND pm.user_id = ${idx}))"
        )
        params.append(user_id)
        idx += 1

    # Protect docs linked to personal/DM or confidential tasks from leaking via list/search
    if is_guild_admin:
        where.append(
            f"(pd.task_id IS NULL OR (t.is_deleted = FALSE "
            f"AND (t.guild_id IS NOT NULL OR t.owner_id = ${idx}) "
            f"AND (COALESCE(t.is_private, FALSE) = FALSE OR t.owner_id = ${idx} OR (pd.project_id IS NOT NULL AND p.guild_id = $1))))"
        )
        params.append(user_id)
        idx += 1
    else:
        where.append(
            f"(pd.task_id IS NULL OR (t.is_deleted = FALSE "
            f"AND (pd.project_id IS NOT NULL OR t.owner_id = ${idx}) "
            f"AND (COALESCE(t.is_private, FALSE) = FALSE OR t.owner_id = ${idx} OR p.owner_id = ${idx} "
            f"OR EXISTS (SELECT 1 FROM project_members pm2 WHERE pm2.project_id = pd.project_id AND pm2.user_id = ${idx} AND pm2.role = 'lead'))))"
        )
        params.append(user_id)
        idx += 1

    if task_id is not None:
        where.append(f"pd.task_id = ${idx}")
        params.append(task_id)
        idx += 1

    if doc_type:
        where.append(f"pd.doc_type = ${idx}")
        params.append(_normalize_doc_type(doc_type))
        idx += 1

    content_col = "pd.content_markdown" if include_content else "'' AS content_markdown"
    safe_limit = max(1, min(limit, 50))
    q_clean = (query or "").strip()

    if q_clean:
        # 1. Try GIN-indexed Full-Text Search first (fast index scan)
        fts_where = list(where)
        fts_params = list(params)
        q_idx = idx
        lim_idx = idx + 1
        fts_params.append(q_clean)
        fts_params.append(safe_limit)
        fts_where.append(f"pd.search_vector @@ websearch_to_tsquery('simple', ${q_idx})")
        fts_sql = f"""
            SELECT pd.doc_id, pd.guild_id, pd.project_id, pd.task_id, pd.title, pd.slug,
                   pd.doc_type, {content_col}, pd.author_id, pd.created_at, pd.updated_at,
                   p.name AS project_name,
                   ts_rank(pd.search_vector, websearch_to_tsquery('simple', ${q_idx})) AS rank
              FROM project_documents pd
              LEFT JOIN projects p ON p.project_id = pd.project_id
              LEFT JOIN tasks t ON t.task_id = pd.task_id
             WHERE {' AND '.join(fts_where)}
             ORDER BY rank DESC, pd.updated_at DESC
             LIMIT ${lim_idx}
        """
        rows = await db.afetchall(fts_sql, tuple(fts_params))
        if rows:
            return [ProjectDocument.from_row(r) for r in rows]

        # 2. Fallback to substring ILIKE only when FTS yields zero hits (e.g. partial Thai words)
        like_where = list(where)
        like_params = list(params)
        like_idx = idx
        lim_idx = idx + 1
        like_params.append(f"%{q_clean}%")
        like_params.append(safe_limit)
        like_where.append(
            f"(pd.title ILIKE ${like_idx} "
            f"OR COALESCE(pd.slug, '') ILIKE ${like_idx}"
            + (f" OR pd.content_markdown ILIKE ${like_idx})" if include_content else ")")
        )
        like_sql = f"""
            SELECT pd.doc_id, pd.guild_id, pd.project_id, pd.task_id, pd.title, pd.slug,
                   pd.doc_type, {content_col}, pd.author_id, pd.created_at, pd.updated_at,
                   p.name AS project_name,
                   0.0 AS rank
              FROM project_documents pd
              LEFT JOIN projects p ON p.project_id = pd.project_id
              LEFT JOIN tasks t ON t.task_id = pd.task_id
             WHERE {' AND '.join(like_where)}
             ORDER BY pd.updated_at DESC
             LIMIT ${lim_idx}
        """
        rows = await db.afetchall(like_sql, tuple(like_params))
        return [ProjectDocument.from_row(r) for r in (rows or [])]

    params.append(safe_limit)
    lim_idx = idx

    sql = f"""
        SELECT pd.doc_id, pd.guild_id, pd.project_id, pd.task_id, pd.title, pd.slug,
               pd.doc_type, {content_col}, pd.author_id, pd.created_at, pd.updated_at,
               p.name AS project_name,
               0.0 AS rank
          FROM project_documents pd
          LEFT JOIN projects p ON p.project_id = pd.project_id
          LEFT JOIN tasks t ON t.task_id = pd.task_id
         WHERE {' AND '.join(where)}
         ORDER BY pd.updated_at DESC
         LIMIT ${lim_idx}
    """
    rows = await db.afetchall(sql, tuple(params))
    return [ProjectDocument.from_row(r) for r in (rows or [])]


# ─────────────────────────────────────────────────────────────────────────────
# Local Knowledge Base Passage Q&A (Gen 6.0 Feature 11 — BM25+ Section Retrieval)
# ─────────────────────────────────────────────────────────────────────────────

def chunk_markdown_passages(
    content_markdown: str,
    *,
    doc_title: str = "",
    max_chunk_chars: int = 500,
) -> list[tuple[str, str]]:
    """
    Split Markdown content into (heading_path, passage_text) chunks along
    # / ## / ### headings and blank-line paragraph boundaries.
    """
    import re

    if not content_markdown or not content_markdown.strip():
        return []

    heading_re = re.compile(r"^(#{1,3})\s+(.+?)\s*$")
    current_heading = doc_title.strip() or "Overview"
    buf_lines: list[str] = []
    passages: list[tuple[str, str]] = []

    def _flush() -> None:
        raw = "\n".join(buf_lines).strip()
        buf_lines.clear()
        if not raw:
            return
        # Split oversized paragraphs cleanly by sentences/lines
        if len(raw) <= max_chunk_chars:
            passages.append((current_heading, raw))
        else:
            start = 0
            while start < len(raw):
                piece = raw[start : start + max_chunk_chars].strip()
                if piece:
                    passages.append((current_heading, piece))
                start += max_chunk_chars

    for line in content_markdown.splitlines():
        m = heading_re.match(line.strip())
        if m:
            _flush()
            current_heading = m.group(2).strip()[:80]
        elif not line.strip():
            _flush()
        else:
            buf_lines.append(line.rstrip())
    _flush()
    return passages


def highlight_passage_terms(passage: str, question: str, max_len: int = 380) -> str:
    """Highlight matched query terms in bold (**term**) inside an excerpt."""
    import re
    from search_recommendation.local_nlp import extract_word_tokens

    terms = sorted(
        {tok for tok in extract_word_tokens(question) if len(tok) >= 2},
        key=len,
        reverse=True,
    )[:8]
    snippet = passage[:max_len] + ("…" if len(passage) > max_len else "")
    for term in terms:
        if len(term) < 2:
            continue
        snippet = re.sub(
            rf"(?i)({re.escape(term)})",
            r"**\1**",
            snippet,
            count=3,
        )
    return snippet


async def ask_documents(
    guild_id: str,
    user_id: str,
    question: str,
    *,
    project_id: Optional[int] = None,
    is_guild_admin: bool = False,
    top_k: int = 3,
) -> list[dict]:
    """
    Zero-API Local Knowledge Base Passage Q&A (Feature 11).
    Fetches authorized guild/project Markdown docs, chunks by headings/paragraphs,
    ranks passages via Okapi BM25+ (Thai/EN char n-gram + word), and returns Top-K
    passages with highlighted snippets and source slug references.
    """
    from search_recommendation.local_nlp import bm25_plus_rank, build_token_tf_map

    clean_q = (question or "").strip()
    if not clean_q:
        raise DocumentValidationError("doc_validation_err")

    docs = await list_or_search_documents(
        guild_id=guild_id,
        user_id=user_id,
        project_id=project_id,
        limit=60,
        is_guild_admin=is_guild_admin,
        include_content=True,
    )
    if not docs:
        return []

    def _rank_wiki_passages_sync() -> list[dict]:
        passage_meta: dict[int, dict] = {}
        bm25_inputs: list[tuple[int, dict[str, float], int]] = []
        idx = 0
        for doc in docs:
            chunks = chunk_markdown_passages(doc.content_markdown, doc_title=doc.title)
            for heading, text in chunks:
                combined = f"{doc.title} {heading} {text}"
                tf_map, dl = build_token_tf_map(combined)
                if not tf_map:
                    continue
                passage_meta[idx] = {
                    "doc_id": doc.doc_id,
                    "title": doc.title,
                    "slug": doc.slug or str(doc.doc_id),
                    "doc_type": doc.doc_type,
                    "project_id": doc.project_id,
                    "heading": heading,
                    "passage": text,
                }
                bm25_inputs.append((idx, tf_map, dl))
                idx += 1

        ranked = bm25_plus_rank(clean_q, bm25_inputs)
        out: list[dict] = []
        for p_idx, score in ranked[: max(1, min(5, int(top_k)))]:
            meta = dict(passage_meta[p_idx])
            meta["score"] = score
            meta["highlighted"] = highlight_passage_terms(meta["passage"], clean_q)
            out.append(meta)
        return out

    return await asyncio.to_thread(_rank_wiki_passages_sync)


# ─────────────────────────────────────────────────────────────────────────────
# Gen 6.0 Feature 49: Wiki [[slug]] / [[#task_id]] Backlinks & Knowledge Graph
# ─────────────────────────────────────────────────────────────────────────────

async def sync_doc_backlinks(
    doc_id: int,
    guild_id: str,
    project_id: Optional[int],
    content_markdown: str,
) -> int:
    """Parse internal wiki links and atomically refresh `doc_backlinks` for `doc_id`."""
    slugs, task_ids = parse_wiki_links(content_markdown)

    await db.aexecute("DELETE FROM doc_backlinks WHERE source_doc_id = $1", (doc_id,))

    inserted = 0
    if slugs:
        slug_rows = await db.afetchall(
            """SELECT doc_id, LOWER(slug) AS slug
               FROM project_documents
               WHERE guild_id = $1
                 AND slug IS NOT NULL
                 AND LOWER(slug) = ANY($2::TEXT[])""",
            (guild_id, slugs),
        )
        slug_to_id = {str(r["slug"]): int(r["doc_id"]) for r in (slug_rows or [])}
        slug_targets: list[Optional[int]] = []
        slug_raws: list[str] = []
        for slug in slugs[:40]:
            target_id = slug_to_id.get(slug)
            if target_id == doc_id:
                continue
            slug_targets.append(target_id)
            slug_raws.append(slug)
        if slug_raws:
            await db.aexecute(
                """INSERT INTO doc_backlinks
                       (source_doc_id, target_type, target_doc_id, target_task_id, raw_target, guild_id)
                   SELECT $1, 'doc', u.target_doc_id, NULL, u.raw_target, $4
                   FROM UNNEST($2::INTEGER[], $3::TEXT[]) AS u(target_doc_id, raw_target)
                   ON CONFLICT (source_doc_id, target_type, raw_target) DO UPDATE
                     SET target_doc_id = EXCLUDED.target_doc_id""",
                (doc_id, slug_targets, slug_raws, guild_id),
            )
            inserted += len(slug_raws)

    if task_ids:
        t_rows = await db.afetchall(
            """SELECT task_id
               FROM tasks
               WHERE task_id = ANY($1::INTEGER[])
                 AND is_deleted = FALSE
                 AND (guild_id = $2 OR project_id = $3)""",
            (task_ids, guild_id, project_id or -1),
        )
        valid_tids = {int(r["task_id"]) for r in (t_rows or [])}
        task_targets: list[Optional[int]] = []
        task_raws: list[str] = []
        for tid in task_ids[:40]:
            task_targets.append(tid if tid in valid_tids else None)
            task_raws.append(f"#{tid}")
        if task_raws:
            await db.aexecute(
                """INSERT INTO doc_backlinks
                       (source_doc_id, target_type, target_doc_id, target_task_id, raw_target, guild_id)
                   SELECT $1, 'task', NULL, u.target_task_id, u.raw_target, $4
                   FROM UNNEST($2::INTEGER[], $3::TEXT[]) AS u(target_task_id, raw_target)
                   ON CONFLICT (source_doc_id, target_type, raw_target) DO UPDATE
                     SET target_task_id = EXCLUDED.target_task_id""",
                (doc_id, task_targets, task_raws, guild_id),
            )
            inserted += len(task_raws)

    db.query_cache.invalidate_table("doc_backlinks")
    return inserted


async def get_doc_backlinks(
    doc_id: int,
    guild_id: str,
    limit: int = 12,
    *,
    viewer_id: Optional[str] = None,
    is_guild_admin: bool = False,
) -> list[DocBacklink]:
    """Return documents that link to `doc_id` via `[[slug]]` (Referenced By)."""
    if not _db_can_query(db.afetchall):
        return []
    clamped_limit = max(1, min(25, int(limit)))
    if viewer_id is not None:
        if is_guild_admin:
            access_clause = (
                "AND (pd.project_id IS NULL OR p.guild_id = $2 OR p.owner_id = $4 OR EXISTS ("
                "SELECT 1 FROM project_members pm WHERE pm.project_id = pd.project_id AND pm.user_id = $4)) "
                "AND (pd.task_id IS NULL OR (t.is_deleted = FALSE "
                "AND (t.guild_id IS NOT NULL OR t.owner_id = $4) "
                "AND (COALESCE(t.is_private, FALSE) = FALSE OR t.owner_id = $4 OR (pd.project_id IS NOT NULL AND p.guild_id = $2))))"
            )
        else:
            access_clause = (
                "AND (pd.project_id IS NULL OR p.owner_id = $4 OR EXISTS ("
                "SELECT 1 FROM project_members pm WHERE pm.project_id = pd.project_id AND pm.user_id = $4)) "
                "AND (pd.task_id IS NULL OR (t.is_deleted = FALSE "
                "AND (pd.project_id IS NOT NULL OR t.owner_id = $4) "
                "AND (COALESCE(t.is_private, FALSE) = FALSE OR t.owner_id = $4 OR p.owner_id = $4 "
                "OR EXISTS (SELECT 1 FROM project_members pm2 WHERE pm2.project_id = pd.project_id AND pm2.user_id = $4 AND pm2.role = 'lead'))))"
            )
        rows = await db.afetchall(
            f"""SELECT b.source_doc_id, b.raw_target, pd.title AS source_title, pd.slug AS source_slug
                FROM doc_backlinks b
                JOIN project_documents pd ON pd.doc_id = b.source_doc_id
                LEFT JOIN projects p ON p.project_id = pd.project_id
                LEFT JOIN tasks t ON t.task_id = pd.task_id
                WHERE b.target_doc_id = $1
                  AND b.guild_id = $2
                  {access_clause}
                ORDER BY pd.updated_at DESC
                LIMIT $3""",
            (doc_id, guild_id, clamped_limit, str(viewer_id)),
        )
    else:
        rows = await db.afetchall(
            """SELECT b.source_doc_id, b.raw_target, pd.title AS source_title, pd.slug AS source_slug
               FROM doc_backlinks b
               JOIN project_documents pd ON pd.doc_id = b.source_doc_id
               LEFT JOIN tasks t ON t.task_id = pd.task_id
               WHERE b.target_doc_id = $1
                 AND b.guild_id = $2
                 AND (pd.task_id IS NULL OR (t.is_deleted = FALSE AND COALESCE(t.is_private, FALSE) = FALSE))
               ORDER BY pd.updated_at DESC
               LIMIT $3""",
            (doc_id, guild_id, clamped_limit),
        )
    return [
        DocBacklink(
            source_doc_id=int(r["source_doc_id"]),
            source_title=str(r["source_title"]),
            source_slug=r.get("source_slug"),
            raw_target=str(r["raw_target"]),
        )
        for r in (rows or [])
    ]


async def build_knowledge_graph_data(
    guild_id: str,
    user_id: str,
    *,
    project_id: Optional[int] = None,
    is_guild_admin: bool = False,
) -> dict[str, Any]:
    """
    Build authorized Wiki Knowledge Graph with PageRank (F109) & Louvain Modularity (F128).
    """
    from portal.graph_math import compute_louvain_communities, compute_pagerank

    docs = await list_or_search_documents(
        guild_id=guild_id,
        user_id=user_id,
        project_id=project_id,
        limit=60,
        is_guild_admin=is_guild_admin,
        include_content=False,
    )
    if not docs:
        return {
            "nodes": [],
            "edges": [],
            "pagerank": {},
            "communities": {},
            "modularity": 0.0,
            "keystone_docs": [],
        }

    doc_ids = [d.doc_id for d in docs]
    doc_id_set = set(doc_ids)
    nodes: list[dict[str, Any]] = [
        {"id": f"doc:{d.doc_id}", "label": d.slug or d.title, "title": d.title, "doc_id": d.doc_id, "kind": "doc"}
        for d in docs
    ]
    node_set = {n["id"] for n in nodes}

    link_params: list[Any] = [doc_ids, guild_id]
    task_project_filter = ""
    if project_id is not None:
        task_project_filter = " AND t.project_id = $3"
        link_params.append(project_id)
    else:
        uid_param = f"${len(link_params) + 1}"
        link_params.append(user_id)
        if is_guild_admin:
            task_project_filter = (
                f" AND ("
                f"t.owner_id = {uid_param}"
                f" OR EXISTS (SELECT 1 FROM projects p WHERE p.project_id = t.project_id AND (p.guild_id = $2 OR p.owner_id = {uid_param}))"
                f" OR EXISTS (SELECT 1 FROM project_members pm WHERE pm.project_id = t.project_id AND pm.user_id = {uid_param})"
                f")"
            )
        else:
            task_project_filter = (
                f" AND ("
                f"t.owner_id = {uid_param}"
                f" OR EXISTS (SELECT 1 FROM projects p WHERE p.project_id = t.project_id AND p.owner_id = {uid_param})"
                f" OR EXISTS (SELECT 1 FROM project_members pm WHERE pm.project_id = t.project_id AND pm.user_id = {uid_param})"
                f")"
            )

    link_rows = await db.afetchall(
        f"""SELECT b.source_doc_id, b.target_type, b.target_doc_id, b.target_task_id, b.raw_target,
                   t.task_id AS resolved_task_id, t.project_id AS task_project_id,
                   t.is_deleted AS task_is_deleted, COALESCE(t.is_private, FALSE) AS task_is_private
            FROM doc_backlinks b
            LEFT JOIN tasks t ON t.task_id = b.target_task_id
            WHERE b.source_doc_id = ANY($1::INTEGER[])
              AND b.guild_id = $2
              AND (
                  b.target_type <> 'task'
                  OR (
                      t.task_id IS NOT NULL
                      AND t.is_deleted = FALSE
                      AND COALESCE(t.is_private, FALSE) = FALSE
                      AND (t.guild_id = $2 OR t.project_id IN (
                          SELECT project_id FROM projects WHERE guild_id = $2
                          UNION
                          SELECT project_id FROM project_federation_guilds WHERE guild_id = $2 AND status = 'active'
                      )){task_project_filter}
                  )
              )
            LIMIT 500""",
        tuple(link_params),
    )

    edges: list[tuple[str, str]] = []
    weighted_edges: list[tuple[str, str, float]] = []
    seen_edges: set[tuple[str, str]] = set()

    for r in (link_rows or []):
        src = f"doc:{int(r['source_doc_id'])}"
        if r["target_type"] == "doc" and r.get("target_doc_id") is not None:
            td = int(r["target_doc_id"])
            if td not in doc_id_set:
                continue
            dst = f"doc:{td}"
        elif r["target_type"] == "task" and r.get("target_task_id") is not None:
            if "resolved_task_id" in r:
                if r.get("resolved_task_id") is None or r.get("task_is_deleted") or r.get("task_is_private"):
                    continue
                if project_id is not None and r.get("task_project_id") != project_id:
                    continue
            tt = int(r["target_task_id"])
            dst = f"task:{tt}"
            if dst not in node_set:
                nodes.append({"id": dst, "label": f"Task #{tt}", "title": f"Task #{tt}", "kind": "task"})
                node_set.add(dst)
        else:
            continue

        if src != dst and (src, dst) not in seen_edges:
            seen_edges.add((src, dst))
            edges.append((src, dst))
            weighted_edges.append((src, dst, 1.0))

    all_node_ids = [n["id"] for n in nodes]
    pr = compute_pagerank(all_node_ids, edges)
    communities, modularity = compute_louvain_communities(all_node_ids, weighted_edges)

    doc_nodes = [n for n in nodes if n["kind"] == "doc"]
    keystone_docs = sorted(
        [
            {
                "doc_id": n["doc_id"],
                "title": n["title"],
                "slug": n["label"],
                "pagerank": round(pr.get(n["id"], 0.0), 4),
                "cluster": communities.get(n["id"], 0),
            }
            for n in doc_nodes
        ],
        key=lambda x: (-x["pagerank"], x["doc_id"]),
    )[:5]

    return {
        "nodes": nodes,
        "edges": edges,
        "pagerank": pr,
        "communities": communities,
        "modularity": modularity,
        "keystone_docs": keystone_docs,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Gen 6.0 Feature 50: Document Revision History, Unified Diff & Rollback
# ─────────────────────────────────────────────────────────────────────────────

async def record_doc_revision(
    doc_id: int,
    edited_by: str,
    previous_title: str,
    new_title: str,
    previous_content: str,
    new_content: str,
    change_source: str = "edit",
) -> None:
    """Persist a historical snapshot before updating or rolling back a wiki document."""
    src = change_source if change_source in ("edit", "rollback") else "edit"
    await ensure_user(str(edited_by))
    await db.aexecute(
        """INSERT INTO doc_revisions
               (doc_id, edited_by, previous_title, new_title, previous_content, new_content, change_source)
           VALUES ($1, $2, $3, $4, $5, $6, $7)""",
        (doc_id, str(edited_by), previous_title, new_title, previous_content, new_content, src),
    )
    db.query_cache.invalidate_table("doc_revisions")


async def get_doc_revisions(
    guild_id: str,
    doc_ref: str | int,
    user_id: str,
    *,
    is_guild_admin: bool = False,
    limit: int = 25,
) -> tuple[ProjectDocument, list[DocRevision]]:
    """Fetch authorized wiki document and its recent revisions (newest first)."""
    doc = await get_document(guild_id, doc_ref, user_id, is_guild_admin=is_guild_admin)
    rows = await db.afetchall(
        """SELECT revision_id, doc_id, edited_by, previous_title, new_title,
                  previous_content, new_content, change_source, created_at
           FROM doc_revisions
           WHERE doc_id = $1
           ORDER BY created_at DESC, revision_id DESC
           LIMIT $2""",
        (doc.doc_id, max(1, min(50, int(limit)))),
    )
    return doc, [DocRevision.from_row(r) for r in (rows or [])]


async def get_doc_revision_diff(
    guild_id: str,
    doc_ref: str | int,
    user_id: str,
    *,
    revision_id: Optional[int] = None,
    is_guild_admin: bool = False,
) -> DocDiffResult:
    """Build unified diff payload comparing selected revision snapshot vs current/new version."""
    from history_reporting.service import compute_unified_diff

    doc, revisions = await get_doc_revisions(
        guild_id, doc_ref, user_id, is_guild_admin=is_guild_admin
    )

    can_rollback = False
    if doc.project_id is not None:
        try:
            await _verify_scope_access(
                guild_id=guild_id,
                user_id=user_id,
                project_id=doc.project_id,
                require_write=True,
                is_guild_admin=is_guild_admin,
            )
            can_rollback = True
        except (DocumentAccessDenied, DocumentValidationError):
            can_rollback = False
    else:
        can_rollback = (doc.author_id == user_id) or is_guild_admin

    if not revisions:
        return DocDiffResult(
            doc_id=doc.doc_id,
            doc_title=doc.title,
            doc_slug=doc.slug,
            revisions=[],
            selected_revision=None,
            preview_diff="",
            full_diff="",
            added_lines=0,
            removed_lines=0,
            truncated=False,
            can_rollback=can_rollback,
        )

    selected = next(
        (r for r in revisions if revision_id is not None and r.revision_id == revision_id),
        revisions[0],
    )
    preview, added, removed, full_diff, truncated = await asyncio.to_thread(
        compute_unified_diff,
        selected.previous_content,
        selected.new_content,
        f"doc-{doc.doc_id}@rev-{selected.revision_id}-before",
        f"doc-{doc.doc_id}@rev-{selected.revision_id}-after",
    )
    return DocDiffResult(
        doc_id=doc.doc_id,
        doc_title=doc.title,
        doc_slug=doc.slug,
        revisions=revisions,
        selected_revision=selected,
        preview_diff=preview,
        full_diff=full_diff,
        added_lines=added,
        removed_lines=removed,
        truncated=truncated,
        can_rollback=can_rollback,
    )


async def rollback_document(
    guild_id: str,
    doc_id: int,
    revision_id: int,
    actor_id: str,
    *,
    is_guild_admin: bool = False,
) -> ProjectDocument:
    """
    Revert a wiki document to `revision.previous_title` and `revision.previous_content`,
    recording a non-destructive compensating `rollback` snapshot first.
    """
    doc = await get_document(guild_id, doc_id, actor_id, is_guild_admin=is_guild_admin)
    if doc.project_id is not None:
        await _verify_scope_access(
            guild_id=guild_id,
            user_id=actor_id,
            project_id=doc.project_id,
            require_write=True,
            is_guild_admin=is_guild_admin,
        )
    elif doc.author_id != actor_id and not is_guild_admin:
        raise DocumentAccessDenied("permission_denied")

    rev_row = await db.afetchone(
        """SELECT revision_id, doc_id, previous_title, previous_content
           FROM doc_revisions
           WHERE revision_id = $1 AND doc_id = $2""",
        (revision_id, doc_id),
    )
    if not rev_row:
        raise DocumentNotFound("doc_rev_not_found")

    target_title = str(rev_row["previous_title"])
    target_content = str(rev_row["previous_content"])

    await record_doc_revision(
        doc_id=doc_id,
        edited_by=actor_id,
        previous_title=doc.title,
        new_title=target_title,
        previous_content=doc.content_markdown,
        new_content=target_content,
        change_source="rollback",
    )
    updated_row = await db.afetchone(
        """UPDATE project_documents
              SET title = $1,
                  content_markdown = $2,
                  updated_at = NOW()
            WHERE doc_id = $3
           RETURNING doc_id, guild_id, project_id, task_id, title, slug, doc_type,
                     content_markdown, author_id, created_at, updated_at""",
        (target_title, target_content, doc_id),
    )
    db.query_cache.invalidate_tables(["project_documents", "doc_revisions"])
    await db.alog_action(actor_id, "doc_rollback", str(doc_id), f"rev={revision_id}")

    updated = ProjectDocument.from_row(updated_row)
    if _db_can_query(db.aexecute):
        try:
            await sync_doc_backlinks(
                doc_id=updated.doc_id,
                guild_id=guild_id,
                project_id=doc.project_id,
                content_markdown=target_content,
            )
        except Exception as exc:
            log.warning("Backlink sync after rollback_document(%s) failed: %s", doc_id, exc)
    return updated


# ─────────────────────────────────────────────────────────────────────────────
# Gen 6.0 Feature 55: Project Onboarding Handbook Bundle
# ─────────────────────────────────────────────────────────────────────────────

async def get_project_onboarding_bundle(
    project_id: int,
    guild_id: str,
) -> dict[str, list[ProjectDocument]]:
    """
    Fetch `onboarding` handbook docs and top essential SOP/Requirement/Design docs
    for a project so new members receive an automated onboarding DM.
    """
    if not _db_can_query(db.afetchall):
        return {"onboarding_docs": [], "essential_docs": []}
    rows = await db.afetchall(
        """SELECT pd.doc_id, pd.guild_id, pd.project_id, pd.task_id, pd.title, pd.slug, pd.doc_type,
                  pd.content_markdown, pd.author_id, pd.created_at, pd.updated_at
           FROM project_documents pd
           WHERE pd.project_id = $1
             AND (pd.guild_id = $2 OR pd.guild_id IS NULL)
             AND pd.doc_type IN ('onboarding', 'sop', 'requirement', 'design')
             AND (pd.task_id IS NULL OR EXISTS (
                 SELECT 1 FROM tasks t
                 WHERE t.task_id = pd.task_id
                   AND t.is_deleted = FALSE
                   AND COALESCE(t.is_private, FALSE) = FALSE
             ))
           ORDER BY CASE pd.doc_type
                        WHEN 'onboarding' THEN 0
                        WHEN 'sop' THEN 1
                        WHEN 'requirement' THEN 2
                        ELSE 3
                    END,
                    pd.updated_at DESC
           LIMIT 12""",
        (int(project_id), str(guild_id)),
    )
    onboarding_docs: list[ProjectDocument] = []
    essential_docs: list[ProjectDocument] = []
    for r in (rows or []):
        doc = ProjectDocument.from_row(r)
        if doc.doc_type == DocType.ONBOARDING.value:
            onboarding_docs.append(doc)
        else:
            essential_docs.append(doc)
    return {
        "onboarding_docs": onboarding_docs[:3],
        "essential_docs": essential_docs[:5],
    }

