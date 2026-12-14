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
import ipaddress
import json
import logging
import re
import time
from typing import Any, Optional
from urllib.parse import urlparse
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


def _is_safe_attachment_url(url: str) -> bool:
    """Validate that an attachment URL is HTTPS and does not target internal/private networks (SSRF guard)."""
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return False
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower().strip(".")
    if host in ("localhost", "metadata.google.internal") or host.endswith(".local") or host.endswith(".internal"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            return False
    except ValueError:
        pass
    # When Supabase Storage URL is configured, restrict public_url downloads to its host
    supa_url = getattr(config.storage, "url", "") or getattr(config.storage, "supabase_url", "") or ""
    if supa_url:
        supa_host = (urlparse(supa_url).hostname or "").lower().strip(".")
        if supa_host and host != supa_host:
            return False
    return True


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
            if signed_url and _is_safe_attachment_url(signed_url):
                candidate_urls.append(signed_url)
        except Exception as exc:
            log.debug("Signed URL fallback for %s: %s", storage_path, exc)
    if public_url and public_url not in candidate_urls and _is_safe_attachment_url(public_url):
        candidate_urls.append(public_url)
    if not candidate_urls:
        return None

    for target_url in candidate_urls:
        try:
            async with session.get(
                target_url,
                timeout=aiohttp.ClientTimeout(total=15, sock_connect=5, sock_read=10),
                allow_redirects=False,
            ) as resp:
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
        tasks_rows, cats_rows, docs_rows = await asyncio.gather(
            db.afetchall(
                """SELECT * FROM tasks
                   WHERE ((project_id IS NULL AND guild_id = $1)
                          OR EXISTS (SELECT 1 FROM projects p WHERE p.project_id = tasks.project_id AND p.guild_id = $1))
                     AND is_deleted=FALSE
                     AND (COALESCE(is_private, FALSE)=FALSE OR owner_id=$2)
                   ORDER BY created_at DESC
                   LIMIT 5000""",
                (str(guild_id), str(user_id)),
            ),
            db.afetchall(
                "SELECT * FROM categories WHERE owner_id='system' OR owner_id=$1 ORDER BY name LIMIT 500",
                (str(user_id),),
            ),
            db.afetchall(
                """SELECT pd.* FROM project_documents pd
                   LEFT JOIN tasks t ON t.task_id = pd.task_id
                   WHERE ((pd.project_id IS NULL AND pd.guild_id = $1)
                          OR EXISTS (SELECT 1 FROM projects p WHERE p.project_id = pd.project_id AND p.guild_id = $1))
                     AND (pd.task_id IS NULL OR (t.is_deleted=FALSE AND (COALESCE(t.is_private, FALSE)=FALSE OR t.owner_id=$2)))
                   ORDER BY pd.updated_at DESC
                   LIMIT 500""",
                (str(guild_id), str(user_id)),
            ),
        )
    else:
        tasks_rows, cats_rows, docs_rows = await asyncio.gather(
            db.afetchall(
                """SELECT * FROM tasks
                   WHERE owner_id=$1 AND is_deleted=FALSE
                   ORDER BY created_at DESC
                   LIMIT 5000""",
                (str(user_id),),
            ),
            db.afetchall(
                "SELECT * FROM categories WHERE owner_id IN ($1, 'system') ORDER BY name LIMIT 500",
                (str(user_id),),
            ),
            db.afetchall(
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
            ),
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
        cl_rows, cm_rows, as_rows, att_rows = await asyncio.gather(
            db.afetchall(
                "SELECT * FROM task_checklists WHERE task_id = ANY($1::int[]) ORDER BY position ASC LIMIT 25000",
                (task_ids,),
            ),
            db.afetchall(
                "SELECT * FROM task_comments WHERE task_id = ANY($1::int[]) ORDER BY created_at ASC LIMIT 25000",
                (task_ids,),
            ),
            db.afetchall(
                """SELECT task_id, user_id FROM task_assignees WHERE task_id = ANY($1::int[])
                   UNION
                   SELECT task_id, user_id FROM task_assignments WHERE task_id = ANY($1::int[])
                   LIMIT 25000""",
                (task_ids,),
            ),
            db.afetchall(
                "SELECT * FROM task_attachments WHERE task_id = ANY($1::int[]) ORDER BY created_at ASC LIMIT 500",
                (task_ids,),
            ),
        )
        for cr in (cl_rows or []):
            checklists_map.setdefault(int(cr["task_id"]), []).append(dict(cr))
        for mr in (cm_rows or []):
            comments_map.setdefault(int(mr["task_id"]), []).append(dict(mr))
        for ar in (as_rows or []):
            assignees_map.setdefault(int(ar["task_id"]), []).append(str(ar["user_id"]))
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

    # Download attachments with bounded concurrency under a hard RAM/ZIP and total time budget.
    if attachments_list:
        used_att_paths: set[str] = set()
        att_plan: list[tuple[str, dict[str, Any]]] = []
        for att in attachments_list:
            tid = att.get("task_id", 0)
            fname = _safe_filename(str(att.get("file_name") or "attachment.bin"))
            arc_name = f"attachments/{tid}_{fname}"
            if arc_name in used_att_paths:
                att_id = att.get("attachment_id") or len(used_att_paths)
                arc_name = f"attachments/{tid}_{att_id}_{fname}"
            used_att_paths.add(arc_name)
            att_plan.append((arc_name, att))

        dl_sem = asyncio.Semaphore(5)
        dl_deadline = time.monotonic() + 60.0

        async with aiohttp.ClientSession() as session:
            # Pack concurrent waves up to 5 items while respecting known_size so we never over-fetch past budget
            idx = 0
            while idx < len(att_plan):
                if remaining_budget <= 0 or time.monotonic() >= dl_deadline:
                    for arc_name, att in att_plan[idx:]:
                        att_manifest_only += 1
                        reason = "time limit" if remaining_budget > 0 else "size limit"
                        url = att.get("public_url") or att.get("storage_path") or "N/A"
                        manifest_lines.append(f"[LINK ONLY - {reason}] {arc_name} -> {url}")
                    break

                wave: list[tuple[str, dict[str, Any]]] = []
                wave_reserved = 0
                while idx < len(att_plan) and len(wave) < 5:
                    arc_name, att = att_plan[idx]
                    known_size = att.get("file_size")
                    if isinstance(known_size, int) and known_size > remaining_budget:
                        att_manifest_only += 1
                        url = att.get("public_url") or att.get("storage_path") or "N/A"
                        manifest_lines.append(f"[LINK ONLY - size limit] {arc_name} -> {url}")
                        idx += 1
                        continue
                    if wave and isinstance(known_size, int) and (wave_reserved + known_size) > remaining_budget:
                        break
                    wave.append((arc_name, att))
                    if isinstance(known_size, int) and known_size > 0:
                        wave_reserved += known_size
                    idx += 1

                if not wave:
                    continue

                async def _dl_one(
                    arc_name: str, att: dict[str, Any], max_b: int
                ) -> tuple[str, dict[str, Any], Optional[bytes], Optional[str]]:
                    async with dl_sem:
                        if time.monotonic() >= dl_deadline:
                            return (arc_name, att, None, "time limit")
                        data = await _fetch_attachment_bytes(
                            str(att.get("storage_path") or ""),
                            att.get("public_url"),
                            session,
                            max_bytes=max_b,
                        )
                        return (arc_name, att, data, None)

                wave_results = await asyncio.gather(
                    *(_dl_one(arc_name, att, remaining_budget) for arc_name, att in wave),
                    return_exceptions=False,
                )
                for arc_name, att, content, pre_reason in wave_results:
                    if content is not None and len(content) <= remaining_budget:
                        att_entries.append((arc_name, content))
                        remaining_budget -= len(content)
                        att_included += 1
                        manifest_lines.append(f"[INCLUDED] {arc_name} ({len(content)} bytes)")
                    else:
                        att_manifest_only += 1
                        reason = pre_reason or ("size limit" if content is not None else "storage unavailable")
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


# ─────────────────────────────────────────────────────────────────────────────
# Gen 6.0 Feature 64: Full .zip Backup Bundle Dry-Run & Idempotent Restore
# ─────────────────────────────────────────────────────────────────────────────

MAX_RESTORE_ZIP_BYTES = 25 * 1024 * 1024
MAX_RESTORE_JSON_BYTES = 64 * 1024 * 1024


class BundleRestoreError(ValueError):
    """Raised when an uploaded backup .zip bundle is corrupt, oversized, or invalid."""


@dataclass
class BundleRestoreReport:
    """Dry-run preview or live execution report for `/admin restore-bundle`."""
    dry_run: bool
    scope: str
    tasks_new: int = 0
    tasks_duplicate: int = 0
    checklists_new: int = 0
    docs_new: int = 0
    docs_duplicate: int = 0
    categories_new: int = 0
    categories_duplicate: int = 0
    warnings: list[str] = field(default_factory=list)


def parse_backup_bundle_zip(raw_bytes: bytes) -> dict[str, Any]:
    """Safely validate & parse `tasks.json` from a `/export format:backup` `.zip` archive."""
    if len(raw_bytes) > MAX_RESTORE_ZIP_BYTES:
        raise BundleRestoreError("Backup archive exceeds the 25 MB upload limit.")
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes), mode="r")
    except zipfile.BadZipFile as exc:
        raise BundleRestoreError("Invalid or corrupted .zip archive.") from exc

    with zf:
        # Guard against zip-slip path traversal
        for info in zf.infolist():
            norm = info.filename.replace("\\", "/")
            if norm.startswith("/") or ".." in norm.split("/"):
                raise BundleRestoreError(f"Unsafe archive member path '{info.filename}'.")

        if "tasks.json" not in zf.namelist():
            raise BundleRestoreError("Backup bundle is missing required 'tasks.json' manifest.")

        t_info = zf.getinfo("tasks.json")
        if t_info.file_size > MAX_RESTORE_JSON_BYTES:
            raise BundleRestoreError("Backup 'tasks.json' exceeds the 64 MB uncompressed limit.")

        try:
            raw_json = zf.read("tasks.json")
            if len(raw_json) > MAX_RESTORE_JSON_BYTES:
                raise BundleRestoreError("Backup 'tasks.json' exceeds the 64 MB uncompressed limit.")
            data = json.loads(raw_json.decode("utf-8-sig"))
        except BundleRestoreError:
            raise
        except Exception as exc:
            raise BundleRestoreError(f"Could not parse 'tasks.json': {exc}") from exc

    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        raise BundleRestoreError("Invalid backup schema: expected JSON object with 'tasks' array.")
    return data


def _task_signature(title: str, deadline: Any) -> tuple[str, str]:
    return (str(title or "").strip().lower(), str(deadline or "").strip()[:19])


async def restore_backup_bundle(
    bundle_data: dict[str, Any],
    actor_id: str,
    *,
    guild_id: Optional[str] = None,
    dry_run: bool = True,
) -> BundleRestoreReport:
    """
    Preview (`dry_run=True`) or execute (`dry_run=False`) an idempotent restore of a
    `/export format:backup` `.zip` payload using Safe Remapping & `ON CONFLICT DO NOTHING`.
    """
    from core.security import validator
    from knowledge_base.models import slugify_title
    from utils.helpers import ensure_user

    uid = str(actor_id)
    raw_scope = str(bundle_data.get("scope") or "me")
    eff_scope = "server" if (raw_scope == "server" and guild_id) else "me"
    eff_gid = str(guild_id) if (eff_scope == "server" and guild_id) else None

    tasks_in = [t for t in list(bundle_data.get("tasks") or [])[:5000] if isinstance(t, dict)]
    cats_in = [c for c in list(bundle_data.get("categories") or [])[:500] if isinstance(c, dict)]
    docs_in = [d for d in list(bundle_data.get("wiki_docs") or [])[:500] if isinstance(d, dict)]

    # 1. Load existing signatures to distinguish New vs Duplicate safely
    if eff_scope == "server" and eff_gid:
        existing_task_rows = await db.afetchall(
            "SELECT task, deadline FROM tasks WHERE guild_id = $1 AND is_deleted = FALSE LIMIT 10000",
            (eff_gid,),
        )
    else:
        existing_task_rows = await db.afetchall(
            "SELECT task, deadline FROM tasks WHERE owner_id = $1 AND is_deleted = FALSE LIMIT 10000",
            (uid,),
        )
    existing_task_sigs = {
        _task_signature(r.get("task") or "", r.get("deadline")) for r in (existing_task_rows or [])
    }

    existing_cat_rows = await db.afetchall(
        "SELECT category_id, LOWER(name) AS lname FROM categories WHERE owner_id IN ($1, 'system')",
        (uid,),
    )
    existing_cat_map = {str(r["lname"]): int(r["category_id"]) for r in (existing_cat_rows or [])}

    existing_doc_slugs: set[str] = set()
    if eff_scope == "server" and eff_gid:
        doc_rows = await db.afetchall(
            "SELECT LOWER(slug) AS lslug FROM project_documents WHERE guild_id = $1 AND slug IS NOT NULL",
            (eff_gid,),
        )
        existing_doc_slugs = {str(r["lslug"]) for r in (doc_rows or []) if r.get("lslug")}

    report = BundleRestoreReport(dry_run=dry_run, scope=eff_scope)

    # 2. Categories (skip 'system' built-ins, remap old category_id -> new category_id)
    cat_remap: dict[int, int] = {}
    if not dry_run:
        await ensure_user(uid)

    async def _apply_restore(conn: Any) -> None:
        if conn is not None:
            # Live transaction path: set-based UNNEST / executemany batching
            cat_names: list[str] = []
            cat_colors: list[str] = []
            cat_emojis: list[str] = []
            pending_cat_names: set[str] = set()
            pending_old_cids: dict[str, list[int]] = {}

            for c in cats_in:
                cname = validator.sanitize(str(c.get("name") or ""), 80)
                if not cname:
                    continue
                lname = cname.lower()
                old_cid = c.get("category_id")
                old_cid_int: Optional[int] = None
                if old_cid is not None:
                    try:
                        old_cid_int = int(old_cid)
                    except (TypeError, ValueError):
                        old_cid_int = None
                if lname in existing_cat_map:
                    report.categories_duplicate += 1
                    if old_cid_int is not None:
                        cat_remap[old_cid_int] = existing_cat_map[lname]
                    continue
                if lname in pending_cat_names:
                    report.categories_duplicate += 1
                    if old_cid_int is not None:
                        pending_old_cids.setdefault(lname, []).append(old_cid_int)
                    continue

                report.categories_new += 1
                pending_cat_names.add(lname)
                cat_names.append(cname)
                cat_colors.append(str(c.get("color") or "#5865F2")[:16])
                cat_emojis.append(str(c.get("emoji") or "📁")[:16])
                if old_cid_int is not None:
                    pending_old_cids.setdefault(lname, []).append(old_cid_int)

            if cat_names:
                cat_rows = await conn.fetch(
                    """INSERT INTO categories (name, color, emoji, owner_id)
                       SELECT c_name, c_color, c_emoji, $4
                       FROM UNNEST($1::text[], $2::text[], $3::text[]) AS t(c_name, c_color, c_emoji)
                       ON CONFLICT DO NOTHING
                       RETURNING category_id, LOWER(name) AS lname""",
                    cat_names,
                    cat_colors,
                    cat_emojis,
                    uid,
                )
                for crow in (cat_rows or []):
                    new_cid = int(crow["category_id"])
                    clname = str(crow["lname"])
                    existing_cat_map[clname] = new_cid
                    for ocid in pending_old_cids.get(clname, ()):
                        cat_remap[ocid] = new_cid

            # 3. Tasks + Checklists (chunked 500/batch via UNNEST WITH ORDINALITY)
            valid_statuses = {"Pending", "In_Progress", "In_Review", "Blocked", "Completed", "Cancelled"}
            pending_tasks: list[tuple[Any, ...]] = []
            for t_item in tasks_in:
                title = validator.sanitize(str(t_item.get("task") or ""), 200)
                if not title:
                    continue
                dl = t_item.get("deadline")
                sig = _task_signature(title, dl)
                if sig in existing_task_sigs:
                    report.tasks_duplicate += 1
                    continue
                existing_task_sigs.add(sig)
                report.tasks_new += 1

                checklists = [ck for ck in list(t_item.get("checklists") or [])[:50] if isinstance(ck, dict)]
                report.checklists_new += len(checklists)

                st = str(t_item.get("status") or "Pending")
                if st not in valid_statuses:
                    st = "Pending"
                try:
                    prio = max(0, min(7, int(t_item.get("priority") or 0)))
                except (TypeError, ValueError):
                    prio = 0
                tags = validator.sanitize(str(t_item.get("tags") or ""), 200) or None
                desc = validator.sanitize(str(t_item.get("description") or ""), 2000) or None
                rec = str(t_item.get("recurring") or "").strip().lower() or None
                if rec not in ("daily", "weekly", "monthly"):
                    rec = None
                old_cat = t_item.get("category_id")
                try:
                    old_cat_int = int(old_cat) if old_cat is not None else None
                except (TypeError, ValueError):
                    old_cat_int = None
                mapped_cat = cat_remap.get(old_cat_int) if old_cat_int is not None else None
                cf = t_item.get("custom_fields")
                cf_json = json.dumps(cf) if isinstance(cf, dict) else "{}"

                pending_tasks.append((
                    title,
                    str(dl) if dl else None,
                    prio,
                    st,
                    rec,
                    tags,
                    desc,
                    1 if t_item.get("is_pinned") else 0,
                    bool(t_item.get("is_private", False)),
                    mapped_cat,
                    cf_json,
                    checklists,
                ))

            task_batch_sql = """WITH inp AS (
                SELECT *
                FROM UNNEST(
                    $1::text[], $2::text[], $3::int[], $4::text[], $5::text[],
                    $6::text[], $7::text[], $8::int[], $9::boolean[], $10::int[], $11::text[]
                ) WITH ORDINALITY AS t(
                    task, deadline, priority, status, recurring,
                    tags, description, is_pinned, is_private, category_id, cf_json, ord
                )
            )
            INSERT INTO tasks
                (task, deadline, priority, status, recurring, tags, description,
                 is_pinned, is_private, owner_id, guild_id, category_id, custom_fields, completed_at)
            SELECT
                inp.task, inp.deadline, inp.priority, inp.status, inp.recurring,
                inp.tags, inp.description, inp.is_pinned, inp.is_private,
                $12, $13, inp.category_id, inp.cf_json::jsonb,
                CASE WHEN inp.status = 'Completed' THEN NOW() ELSE NULL END
            FROM inp
            ORDER BY inp.ord
            RETURNING task_id"""
            ck_sql = """INSERT INTO task_checklists (task_id, title, is_done, position)
               VALUES ($1, $2, $3, $4)"""

            for idx in range(0, len(pending_tasks), 500):
                chunk = pending_tasks[idx:idx + 500]
                ins_rows = await conn.fetch(
                    task_batch_sql,
                    [x[0] for x in chunk],
                    [x[1] for x in chunk],
                    [x[2] for x in chunk],
                    [x[3] for x in chunk],
                    [x[4] for x in chunk],
                    [x[5] for x in chunk],
                    [x[6] for x in chunk],
                    [x[7] for x in chunk],
                    [x[8] for x in chunk],
                    [x[9] for x in chunk],
                    [x[10] for x in chunk],
                    uid,
                    eff_gid,
                )
                ck_params: list[tuple[Any, ...]] = []
                for ins_row, item_tuple in zip(ins_rows or [], chunk):
                    tid_val = (ins_row.get("task_id") if hasattr(ins_row, "get") else ins_row["task_id"]) if ins_row else None
                    checklists = item_tuple[11]
                    if tid_val and checklists:
                        new_tid = int(tid_val)
                        for pos, ck in enumerate(checklists, start=1):
                            ck_title = validator.sanitize(str(ck.get("title") or ck.get("item_text") or ""), 200)
                            if ck_title:
                                ck_params.append((new_tid, ck_title, bool(ck.get("is_done", False)), pos))
                if ck_params:
                    await conn.executemany(ck_sql, ck_params)

            # 4. Wiki Documents (guild-scoped; safe skip on duplicate slug)
            valid_dtypes = {"requirement", "design", "sop", "onboarding", "general"}
            if eff_scope == "server" and eff_gid:
                doc_batch: list[tuple[Any, ...]] = []
                for d in docs_in:
                    d_title = validator.sanitize(str(d.get("title") or ""), 150)
                    d_body = validator.sanitize(str(d.get("content_markdown") or ""), 12000)
                    if not d_title or not d_body:
                        continue
                    slug = slugify_title(str(d.get("slug") or d_title))
                    if slug.lower() in existing_doc_slugs:
                        report.docs_duplicate += 1
                        continue
                    existing_doc_slugs.add(slug.lower())
                    report.docs_new += 1

                    dtype = str(d.get("doc_type") or "general").lower()
                    if dtype not in valid_dtypes:
                        dtype = "general"
                    doc_batch.append((eff_gid, d_title, slug, dtype, d_body, uid))
                if doc_batch:
                    await conn.executemany(
                        """INSERT INTO project_documents
                               (guild_id, project_id, task_id, title, slug, doc_type, content_markdown, author_id)
                           VALUES ($1, NULL, NULL, $2, $3, $4, $5, $6)
                           ON CONFLICT DO NOTHING""",
                        doc_batch,
                    )
            elif docs_in:
                report.warnings.append(f"Skipped {len(docs_in)} guild wiki docs (server-scoped admin restore required).")
            return

        for c in cats_in:
            cname = validator.sanitize(str(c.get("name") or ""), 80)
            if not cname:
                continue
            lname = cname.lower()
            old_cid = c.get("category_id")
            old_cid_int: Optional[int] = None
            if old_cid is not None:
                try:
                    old_cid_int = int(old_cid)
                except (TypeError, ValueError):
                    old_cid_int = None
            if lname in existing_cat_map:
                report.categories_duplicate += 1
                if old_cid_int is not None:
                    cat_remap[old_cid_int] = existing_cat_map[lname]
                continue

            report.categories_new += 1
            if not dry_run:
                cat_sql = """INSERT INTO categories (name, color, emoji, owner_id)
                   VALUES ($1, $2, $3, $4)
                   ON CONFLICT DO NOTHING
                   RETURNING category_id"""
                cat_params = (
                    cname,
                    str(c.get("color") or "#5865F2")[:16],
                    str(c.get("emoji") or "📁")[:16],
                    uid,
                )
                row = await db.afetchone(cat_sql, cat_params)
                cid_val = (row.get("category_id") if hasattr(row, "get") else row["category_id"]) if row else None
                if cid_val:
                    new_cid = int(cid_val)
                    existing_cat_map[lname] = new_cid
                    if old_cid_int is not None:
                        cat_remap[old_cid_int] = new_cid

        # 3. Tasks + Checklists
        valid_statuses = {"Pending", "In_Progress", "In_Review", "Blocked", "Completed", "Cancelled"}
        for t_item in tasks_in:
            title = validator.sanitize(str(t_item.get("task") or ""), 200)
            if not title:
                continue
            dl = t_item.get("deadline")
            sig = _task_signature(title, dl)
            if sig in existing_task_sigs:
                report.tasks_duplicate += 1
                continue
            existing_task_sigs.add(sig)
            report.tasks_new += 1

            checklists = [ck for ck in list(t_item.get("checklists") or [])[:50] if isinstance(ck, dict)]
            report.checklists_new += len(checklists)

            if not dry_run:
                st = str(t_item.get("status") or "Pending")
                if st not in valid_statuses:
                    st = "Pending"
                try:
                    prio = max(0, min(7, int(t_item.get("priority") or 0)))
                except (TypeError, ValueError):
                    prio = 0
                tags = validator.sanitize(str(t_item.get("tags") or ""), 200) or None
                desc = validator.sanitize(str(t_item.get("description") or ""), 2000) or None
                rec = str(t_item.get("recurring") or "").strip().lower() or None
                if rec not in ("daily", "weekly", "monthly"):
                    rec = None
                old_cat = t_item.get("category_id")
                try:
                    old_cat_int = int(old_cat) if old_cat is not None else None
                except (TypeError, ValueError):
                    old_cat_int = None
                mapped_cat = cat_remap.get(old_cat_int) if old_cat_int is not None else None
                cf = t_item.get("custom_fields")
                cf_json = json.dumps(cf) if isinstance(cf, dict) else "{}"

                task_sql = """INSERT INTO tasks
                       (task, deadline, priority, status, recurring, tags, description,
                        is_pinned, is_private, owner_id, guild_id, category_id, custom_fields, completed_at)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13::jsonb,
                           CASE WHEN $4 = 'Completed' THEN NOW() ELSE NULL END)
                   RETURNING task_id"""
                task_params = (
                    title,
                    str(dl) if dl else None,
                    prio,
                    st,
                    rec,
                    tags,
                    desc,
                    1 if t_item.get("is_pinned") else 0,
                    bool(t_item.get("is_private", False)),
                    uid,
                    eff_gid,
                    mapped_cat,
                    cf_json,
                )
                ins_row = await db.afetchone(task_sql, task_params)
                tid_val = (ins_row.get("task_id") if hasattr(ins_row, "get") else ins_row["task_id"]) if ins_row else None
                if tid_val and checklists:
                    new_tid = int(tid_val)
                    ck_params = []
                    for pos, ck in enumerate(checklists, start=1):
                        ck_title = validator.sanitize(str(ck.get("title") or ck.get("item_text") or ""), 200)
                        if ck_title:
                            ck_params.append((new_tid, ck_title, bool(ck.get("is_done", False)), pos))
                    if ck_params:
                        ck_sql = """INSERT INTO task_checklists (task_id, title, is_done, position)
                           VALUES ($1, $2, $3, $4)"""
                        await db.aexecutemany(ck_sql, ck_params)

        # 4. Wiki Documents (guild-scoped; safe skip on duplicate slug)
        valid_dtypes = {"requirement", "design", "sop", "onboarding", "general"}
        if eff_scope == "server" and eff_gid:
            for d in docs_in:
                d_title = validator.sanitize(str(d.get("title") or ""), 150)
                d_body = validator.sanitize(str(d.get("content_markdown") or ""), 12000)
                if not d_title or not d_body:
                    continue
                slug = slugify_title(str(d.get("slug") or d_title))
                if slug.lower() in existing_doc_slugs:
                    report.docs_duplicate += 1
                    continue
                existing_doc_slugs.add(slug.lower())
                report.docs_new += 1

                if not dry_run:
                    dtype = str(d.get("doc_type") or "general").lower()
                    if dtype not in valid_dtypes:
                        dtype = "general"
                    doc_sql = """INSERT INTO project_documents
                           (guild_id, project_id, task_id, title, slug, doc_type, content_markdown, author_id)
                       VALUES ($1, NULL, NULL, $2, $3, $4, $5, $6)
                       ON CONFLICT DO NOTHING"""
                    doc_params = (eff_gid, d_title, slug, dtype, d_body, uid)
                    await db.aexecute(doc_sql, doc_params)
        elif docs_in:
            report.warnings.append(f"Skipped {len(docs_in)} guild wiki docs (server-scoped admin restore required).")

    if not dry_run and getattr(db, "_pool", None) is not None:
        async with db.acquire() as conn:
            async with conn.transaction():
                await _apply_restore(conn)
    else:
        await _apply_restore(None)

    if not dry_run:
        db.query_cache.invalidate_tables(["tasks", "task_checklists", "categories", "project_documents"])
        db.invalidate_stats(uid)
        await db.alog_action(
            uid,
            "bundle_restored",
            eff_gid or uid,
            f"tasks={report.tasks_new} checklists={report.checklists_new} docs={report.docs_new}",
        )

    return report


