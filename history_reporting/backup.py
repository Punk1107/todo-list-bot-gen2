"""
history_reporting/backup.py — Complete Data Portability & Archive Bundle (Feature 40)

Assembles an in-memory `.zip` archive containing:
  - tasks.json      Full task records + subtasks, checklists, assignees, comments, revisions
  - tasks.csv       Spreadsheet-compatible UTF-8 BOM CSV
  - wiki_docs/*.md  Markdown wiki documents with YAML frontmatter
  - attachments/*   Binary file attachments fetched via Supabase Storage (size-guarded)
  - dashboard.html  Standalone offline Interactive HTML dashboard
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
import io
import json
import logging
import re
from typing import Any, Optional
import zipfile

import aiohttp

from core.config import config
from core.database import db
from history_reporting import service as history_service
from utils.helpers import build_csv_export

log = logging.getLogger(__name__)

_SAFE_NAME_RE = re.compile(r"[^\w.\-]+")


def _safe_filename(name: str, fallback: str = "file") -> str:
    cleaned = _SAFE_NAME_RE.sub("_", (name or "").strip()).strip("._")
    return (cleaned or fallback)[:100]


def _json_default(obj: Any) -> Any:
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, (set, tuple)):
        return list(obj)
    return str(obj)


@dataclass
class BackupBundleResult:
    """Result metadata and `.zip` byte stream for `/export format:backup`."""
    filename: str
    zip_bytes: io.BytesIO
    task_count: int = 0
    doc_count: int = 0
    attachment_files_included: int = 0
    attachment_manifest_only: int = 0
    scope: str = "me"
    warnings: list[str] = field(default_factory=list)


async def _fetch_attachment_bytes(
    storage_path: str,
    public_url: Optional[str],
    session: aiohttp.ClientSession,
    *,
    max_bytes: Optional[int] = None,
) -> Optional[bytes]:
    """Download one attachment from Supabase Storage (signed URL first, public fallback)."""
    candidate_urls: list[str] = []
    if config.storage.enabled and storage_path:
        try:
            from storage import service as storage_service
            signed_url = await storage_service._get_client().get_signed_url(storage_path, expires_in=300)
            if signed_url:
                candidate_urls.append(signed_url)
        except Exception as exc:
            log.debug("Signed URL fallback for %s: %s", storage_path, exc)
    if public_url and public_url not in candidate_urls:
        candidate_urls.append(public_url)
    if not candidate_urls:
        return None

    for target_url in candidate_urls:
        try:
            async with session.get(target_url, timeout=aiohttp.ClientTimeout(total=15, sock_connect=5, sock_read=10)) as resp:
                if resp.status == 200:
                    if max_bytes is not None:
                        cl_header = resp.headers.get("Content-Length") if hasattr(resp, "headers") else None
                        if cl_header and str(cl_header).isdigit() and int(cl_header) > max_bytes:
                            return None
                        content_stream = getattr(resp, "content", None)
                        if content_stream is not None and hasattr(content_stream, "iter_chunked"):
                            chunks: list[bytes] = []
                            total = 0
                            async for chunk in content_stream.iter_chunked(65536):
                                total += len(chunk)
                                if total > max_bytes:
                                    return None
                                chunks.append(chunk)
                            return b"".join(chunks)
                    raw = await resp.read()
                    if max_bytes is not None and len(raw) > max_bytes:
                        return None
                    return raw
        except Exception as exc:
            log.warning("Could not download attachment %s: %s", storage_path, exc)
    return None


async def build_backup_bundle(
    user_id: str,
    *,
    guild_id: Optional[str] = None,
    scope: str = "me",
    tz_name: str = "UTC",
    lang: str = "en",
    max_zip_bytes: int = 23 * 1024 * 1024,
) -> BackupBundleResult:
    """Build a complete portable `.zip` archive for either a user (`me`) or a guild (`server`)."""
    clean_scope = "server" if (scope == "server" and guild_id) else "me"

    if clean_scope == "server":
        tasks_rows = await db.afetchall(
            """SELECT * FROM tasks
               WHERE guild_id=$1
                 AND is_deleted=FALSE
                 AND (COALESCE(is_private, FALSE)=FALSE OR owner_id=$2)
               ORDER BY created_at DESC
               LIMIT 5000""",
            (str(guild_id), str(user_id)),
        )
        cats_rows = await db.afetchall(
            "SELECT * FROM categories WHERE owner_id='system' OR owner_id=$1 ORDER BY name LIMIT 500",
            (str(user_id),),
        )
        docs_rows = await db.afetchall(
            """SELECT pd.* FROM project_documents pd
               LEFT JOIN tasks t ON t.task_id = pd.task_id
               WHERE pd.guild_id=$1
                 AND (pd.task_id IS NULL OR (t.is_deleted=FALSE AND (COALESCE(t.is_private, FALSE)=FALSE OR t.owner_id=$2)))
               ORDER BY pd.updated_at DESC
               LIMIT 500""",
            (str(guild_id), str(user_id)),
        )
    else:
        tasks_rows = await db.afetchall(
            """SELECT * FROM tasks
               WHERE owner_id=$1 AND is_deleted=FALSE
               ORDER BY created_at DESC
               LIMIT 5000""",
            (str(user_id),),
        )
        cats_rows = await db.afetchall(
            "SELECT * FROM categories WHERE owner_id IN ($1, 'system') ORDER BY name LIMIT 500",
            (str(user_id),),
        )
        docs_rows = await db.afetchall(
            """SELECT pd.* FROM project_documents pd
               LEFT JOIN tasks t ON t.task_id = pd.task_id
               WHERE (
                   (pd.author_id=$1 AND pd.project_id IS NULL)
                   OR pd.project_id IN (
                       SELECT project_id FROM project_members WHERE user_id=$1
                       UNION
                       SELECT project_id FROM projects WHERE owner_id=$1
                   )
               )
                 AND (pd.task_id IS NULL OR (t.is_deleted=FALSE AND (COALESCE(t.is_private, FALSE)=FALSE OR t.owner_id=$1)))
               ORDER BY pd.updated_at DESC
               LIMIT 500""",
            (str(user_id),),
        )

    tasks_list = [dict(r) for r in (tasks_rows or [])]
    cats_list = [dict(r) for r in (cats_rows or [])]
    docs_list = [dict(r) for r in (docs_rows or [])]
    task_ids = [int(t_row["task_id"]) for t_row in tasks_list if t_row.get("task_id")]

    checklists_map: dict[int, list[dict[str, Any]]] = {}
    comments_map: dict[int, list[dict[str, Any]]] = {}
    assignees_map: dict[int, list[str]] = {}
    attachments_list: list[dict[str, Any]] = []

    if task_ids:
        cl_rows = await db.afetchall(
            "SELECT * FROM task_checklists WHERE task_id = ANY($1::int[]) ORDER BY position ASC",
            (task_ids,),
        )
        for cr in (cl_rows or []):
            checklists_map.setdefault(int(cr["task_id"]), []).append(dict(cr))

        cm_rows = await db.afetchall(
            "SELECT * FROM task_comments WHERE task_id = ANY($1::int[]) ORDER BY created_at ASC",
            (task_ids,),
        )
        for mr in (cm_rows or []):
            comments_map.setdefault(int(mr["task_id"]), []).append(dict(mr))

        as_rows = await db.afetchall(
            """SELECT task_id, user_id FROM task_assignees WHERE task_id = ANY($1::int[])
               UNION
               SELECT task_id, user_id FROM task_assignments WHERE task_id = ANY($1::int[])""",
            (task_ids,),
        )
        for ar in (as_rows or []):
            assignees_map.setdefault(int(ar["task_id"]), []).append(str(ar["user_id"]))

        att_rows = await db.afetchall(
            "SELECT * FROM task_attachments WHERE task_id = ANY($1::int[]) ORDER BY created_at ASC LIMIT 500",
            (task_ids,),
        )
        attachments_list = [dict(a) for a in (att_rows or [])]

    for tr in tasks_list:
        tid = int(tr["task_id"])
        tr["checklists"] = checklists_map.get(tid, [])
        tr["comments"] = comments_map.get(tid, [])
        tr["assignees"] = sorted(set(assignees_map.get(tid, [])))

    def _build_base_exports() -> tuple[bytes, bytes, bytes]:
        p_json = json.dumps(
            {
                "exported_at": datetime.now(timezone.utc).isoformat(),
                "scope": clean_scope,
                "scope_id": str(guild_id if clean_scope == "server" else user_id),
                "timezone": tz_name,
                "task_count": len(tasks_list),
                "doc_count": len(docs_list),
                "categories": cats_list,
                "tasks": tasks_list,
                "wiki_docs": docs_list,
            },
            ensure_ascii=False,
            indent=2,
            default=_json_default,
        ).encode("utf-8")
        c_bytes = build_csv_export(tasks_list, tz_name).getvalue()
        h_bytes = history_service.build_html_export_bytes(
            tasks=tasks_list,
            categories=cats_list,
            user_id=str(user_id),
            tz_name=tz_name,
            lang=lang,
        ).getvalue()
        return p_json, c_bytes, h_bytes

    payload_json, csv_raw, html_raw = await asyncio.to_thread(_build_base_exports)

    # Pre-build wiki markdown entries
    doc_entries: list[tuple[str, bytes]] = []
    used_doc_paths: set[str] = set()
    for doc in docs_list:
        did = doc.get("doc_id", "0")
        title = str(doc.get("title") or f"doc_{did}")
        slug = _safe_filename(doc.get("slug") or title, fallback=f"doc_{did}")
        rel_path = f"wiki_docs/{did}_{slug}.md"
        while rel_path in used_doc_paths:
            rel_path = f"wiki_docs/{did}_{slug}_{len(used_doc_paths)}.md"
        used_doc_paths.add(rel_path)

        md_text = (
            f"---\n"
            f"doc_id: {did}\n"
            f"title: {title}\n"
            f"doc_type: {doc.get('doc_type', 'general')}\n"
            f"project_id: {doc.get('project_id', '')}\n"
            f"updated_at: {doc.get('updated_at', '')}\n"
            f"---\n\n"
            f"{doc.get('content_markdown') or ''}\n"
        )
        doc_entries.append((rel_path, md_text.encode("utf-8")))

    # Estimate base compressed size conservatively (~50% + safety margin) for attachment budget
    base_raw_bytes = (
        len(payload_json) + len(csv_raw) + len(html_raw) + sum(len(b) for _, b in doc_entries)
    )
    remaining_budget = max(0, max_zip_bytes - min(base_raw_bytes, max_zip_bytes) - 512 * 1024)
    # If uncompressed base is small or compresses well, still keep positive headroom up to max_zip_bytes
    if remaining_budget == 0 and base_raw_bytes > 0:
        remaining_budget = max(0, max_zip_bytes - (base_raw_bytes // 2) - 512 * 1024)

    att_entries: list[tuple[str, bytes]] = []
    att_included = 0
    att_manifest_only = 0
    warnings: list[str] = []
    manifest_lines: list[str] = [
        "# Attachments Export Manifest",
        f"# Exported at {datetime.now(timezone.utc).isoformat()}",
        "",
    ]

    # Download attachments incrementally with a hard cumulative RAM/ZIP budget so we never
    # hold hundreds of MB of oversized blobs in RAM concurrently.
    if attachments_list:
        used_att_paths: set[str] = set()
        async with aiohttp.ClientSession() as session:
            for att in attachments_list:
                tid = att.get("task_id", 0)
                fname = _safe_filename(str(att.get("file_name") or "attachment.bin"))
                arc_name = f"attachments/{tid}_{fname}"
                if arc_name in used_att_paths:
                    att_id = att.get("attachment_id") or len(used_att_paths)
                    arc_name = f"attachments/{tid}_{att_id}_{fname}"
                used_att_paths.add(arc_name)

                known_size = att.get("file_size")
                if remaining_budget <= 0 or (isinstance(known_size, int) and known_size > remaining_budget):
                    att_manifest_only += 1
                    url = att.get("public_url") or att.get("storage_path") or "N/A"
                    manifest_lines.append(f"[LINK ONLY - size limit] {arc_name} -> {url}")
                    continue

                content = await _fetch_attachment_bytes(
                    str(att.get("storage_path") or ""),
                    att.get("public_url"),
                    session,
                    max_bytes=remaining_budget,
                )
                if content is not None and len(content) <= remaining_budget:
                    att_entries.append((arc_name, content))
                    remaining_budget -= len(content)
                    att_included += 1
                    manifest_lines.append(f"[INCLUDED] {arc_name} ({len(content)} bytes)")
                else:
                    att_manifest_only += 1
                    reason = "size limit" if content is not None else "storage unavailable"
                    url = att.get("public_url") or att.get("storage_path") or "N/A"
                    manifest_lines.append(f"[LINK ONLY - {reason}] {arc_name} -> {url}")

        if att_manifest_only > 0:
            warnings.append(f"{att_manifest_only} attachment(s) referenced in attachments/MANIFEST.txt")

    manifest_bytes = "\n".join(manifest_lines).encode("utf-8")
    readme_bytes = (
        f"Gen 5.0 Portable Archive Bundle\n"
        f"Scope: {clean_scope}\n"
        f"Tasks: {len(tasks_list)}\n"
        f"Wiki Docs: {len(docs_list)}\n"
        f"Attachments Embedded: {att_included} | Manifest Links: {att_manifest_only}\n"
        f"Open dashboard.html in any browser for interactive offline viewing.\n"
    ).encode("utf-8")

    def _assemble_zip() -> io.BytesIO:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("tasks.json", payload_json)
            zf.writestr("tasks.csv", csv_raw)
            zf.writestr("dashboard.html", html_raw)
            for rel_path, md_bytes in doc_entries:
                zf.writestr(rel_path, md_bytes)
            for arc_name, raw_bytes in att_entries:
                zf.writestr(arc_name, raw_bytes)
            zf.writestr("attachments/MANIFEST.txt", manifest_bytes)
            zf.writestr("README.txt", readme_bytes)
        buf.seek(0)
        return buf

    zip_buf = await asyncio.to_thread(_assemble_zip)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    scope_tag = f"guild_{guild_id}" if clean_scope == "server" else f"user_{user_id}"
    return BackupBundleResult(
        filename=f"backup_{scope_tag}_{stamp}.zip",
        zip_bytes=zip_buf,
        task_count=len(tasks_list),
        doc_count=len(docs_list),
        attachment_files_included=att_included,
        attachment_manifest_only=att_manifest_only,
        scope=clean_scope,
        warnings=warnings,
    )

