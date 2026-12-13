"""
discord_native/macro_service.py — Personal & Guild Command Macros Engine
(Gen 6.0 Feature 68 — /macro Group).

Allows users and server admins to bundle multi-step workflows into reusable
one-line shortcuts, e.g.:
  /macro run hotfix args:'title:"DB Lock" due:tomorrow'
  -> Create P6 task + add #hotfix tag + attach to Active Sprint
     + apply DoD checklist template + assign Discord role @Backend.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import re
import shlex
from typing import Any, Optional

import pytz

from core.database import db
from core.security import validator

log = logging.getLogger(__name__)

_MACRO_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_VAR_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")
_ROLE_MENTION_RE = re.compile(r"<@&(\d+)>")


@dataclass
class CommandMacro:
    macro_id: int
    name: str
    scope: str          # 'personal' | 'guild'
    owner_id: str
    guild_id: Optional[str]
    description: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    usage_count: int = 0
    created_at: Optional[datetime] = None


@dataclass
class MacroExecutionResult:
    macro: CommandMacro
    created_task_id: Optional[int] = None
    task_title: str = ""
    step_logs: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def normalize_macro_name(raw: str) -> str:
    slug = re.sub(r"\s+", "-", (raw or "").strip().lower())
    if not _MACRO_SLUG_RE.match(slug):
        raise ValueError(
            "Macro name must be 1–40 chars of lowercase letters, digits, '-' or '_' (starting with letter/digit)."
        )
    return slug


def parse_macro_args(raw_args: Optional[str]) -> dict[str, str]:
    """
    Parse shorthand key:value arguments supporting quoted values, e.g.:
      title:"DB Lock" due:tomorrow priority:6 #urgent
    Unkeyed positional text is collected into ``title`` if ``title`` was not explicitly given.
    """
    text = (raw_args or "").strip()
    if not text:
        return {}

    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = text.split()

    parsed: dict[str, str] = {}
    positional: list[str] = []
    extra_tags: list[str] = []

    for tok in tokens:
        if tok.startswith("#") and len(tok) > 1:
            extra_tags.append(tok.lstrip("#").strip())
            continue
        sep_idx = -1
        for sep in (":", "="):
            idx = tok.find(sep)
            if idx > 0:
                sep_idx = idx
                break
        if sep_idx > 0:
            key = tok[:sep_idx].strip().lower()
            val = tok[sep_idx + 1 :].strip()
            if re.match(r"^[a-z][a-z0-9_]*$", key):
                parsed[key] = val
                continue
        positional.append(tok)

    if positional and "title" not in parsed:
        parsed["title"] = " ".join(positional).strip()
    if extra_tags:
        existing = parsed.get("tags", "")
        combined = [t_i for t_i in [existing, ",".join(extra_tags)] if t_i]
        parsed["tags"] = ",".join(combined)
    return parsed


def render_template_str(template: str, variables: dict[str, str]) -> str:
    """Safely expand ``{{var}}`` placeholders without ``str.format`` injection."""
    if not template:
        return ""

    def _repl(match: re.Match[str]) -> str:
        k = match.group(1).lower()
        return str(variables.get(k, match.group(0)))

    return _VAR_PLACEHOLDER_RE.sub(_repl, template)


def build_macro_steps(
    *,
    title_template: str = "{{title}}",
    priority: int = 3,
    tags: Optional[str] = None,
    deadline_expr: Optional[str] = None,
    project_id: Optional[int] = None,
    category_id: Optional[int] = None,
    attach_active_sprint: bool = False,
    dod_template: Optional[str] = None,
    assign_role_id: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Construct the ordered JSON-serializable step list for a macro."""
    clean_prio = max(0, min(7, int(priority)))
    clean_tags = _normalize_tags_csv(tags or "")
    steps: list[dict[str, Any]] = [
        {
            "action": "create_task",
            "title": (title_template or "{{title}}").strip()[:200],
            "priority": clean_prio,
            "tags": clean_tags,
            "deadline_expr": (deadline_expr or "").strip()[:60] or None,
            "project_id": int(project_id) if project_id is not None else None,
            "category_id": int(category_id) if category_id is not None else None,
        }
    ]
    if attach_active_sprint:
        steps.append({"action": "attach_active_sprint"})
    if dod_template and dod_template.strip():
        steps.append({"action": "apply_dod_template", "template": dod_template.strip()[:60]})
    if assign_role_id is not None and int(assign_role_id) > 0:
        steps.append({"action": "assign_role", "role_id": int(assign_role_id)})
    return steps


def _normalize_tags_csv(raw: str) -> str:
    parts: list[str] = []
    seen: set[str] = set()
    for token in re.split(r"[\s,]+", raw or ""):
        cleaned = token.strip().lstrip("#").lower()[:30]
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            parts.append(cleaned)
    return ",".join(parts)


def _row_to_macro(row: Any) -> CommandMacro:
    raw_steps = row["steps_json"]
    if isinstance(raw_steps, str):
        try:
            steps = json.loads(raw_steps)
        except Exception:
            steps = []
    elif isinstance(raw_steps, list):
        steps = raw_steps
    else:
        steps = []
    return CommandMacro(
        macro_id=int(row["macro_id"]),
        name=str(row["name"]),
        scope=str(row["scope"]),
        owner_id=str(row["owner_id"]),
        guild_id=str(row["guild_id"]) if row.get("guild_id") else None,
        description=str(row.get("description") or ""),
        steps=steps,
        usage_count=int(row.get("usage_count") or 0),
        created_at=row.get("created_at"),
    )


async def save_macro(
    *,
    name: str,
    scope: str,
    owner_id: str,
    guild_id: Optional[str],
    description: str,
    steps: list[dict[str, Any]],
) -> CommandMacro:
    """Create or update a personal or guild command macro."""
    slug = normalize_macro_name(name)
    norm_scope = "guild" if (scope or "").strip().lower() == "guild" else "personal"
    if norm_scope == "guild" and not guild_id:
        raise ValueError("Guild macros can only be created inside a server.")

    safe_desc = validator.sanitize(description or "", 200)
    steps_payload = json.dumps(steps)
    gid_val = str(guild_id) if norm_scope == "guild" else None

    if norm_scope == "personal":
        existing = await db.afetchone(
            """SELECT macro_id FROM command_macros
               WHERE scope='personal' AND owner_id=$1 AND LOWER(name)=$2""",
            (str(owner_id), slug),
        )
    else:
        existing = await db.afetchone(
            """SELECT macro_id FROM command_macros
               WHERE scope='guild' AND guild_id=$1 AND LOWER(name)=$2""",
            (gid_val, slug),
        )

    if existing:
        row = await db.afetchone(
            """UPDATE command_macros
               SET description=$2, steps_json=$3::jsonb, updated_at=NOW()
               WHERE macro_id=$1
               RETURNING *""",
            (int(existing["macro_id"]), safe_desc, steps_payload),
        )
    else:
        row = await db.afetchone(
            """INSERT INTO command_macros (name, scope, owner_id, guild_id, description, steps_json)
               VALUES ($1, $2, $3, $4, $5, $6::jsonb)
               RETURNING *""",
            (slug, norm_scope, str(owner_id), gid_val, safe_desc, steps_payload),
        )

    db.query_cache.invalidate_table("command_macros")
    await db.alog_action(str(owner_id), "macro_saved", slug, f"scope={norm_scope}")
    if not row:
        raise RuntimeError("Failed to save command macro.")
    return _row_to_macro(row)


async def resolve_macro(
    name: str,
    user_id: str,
    guild_id: Optional[str] = None,
    *,
    scope: Optional[str] = None,
) -> Optional[CommandMacro]:
    """Resolve a macro by name (personal overrides guild unless scope is specified)."""
    slug = (name or "").strip().lower()
    if not slug:
        return None

    if scope == "personal":
        row = await db.afetchone(
            "SELECT * FROM command_macros WHERE scope='personal' AND owner_id=$1 AND LOWER(name)=$2",
            (str(user_id), slug),
        )
        return _row_to_macro(row) if row else None

    if scope == "guild":
        if not guild_id:
            return None
        row = await db.afetchone(
            "SELECT * FROM command_macros WHERE scope='guild' AND guild_id=$1 AND LOWER(name)=$2",
            (str(guild_id), slug),
        )
        return _row_to_macro(row) if row else None

    # Default resolution order: personal first, then current guild
    row = await db.afetchone(
        "SELECT * FROM command_macros WHERE scope='personal' AND owner_id=$1 AND LOWER(name)=$2",
        (str(user_id), slug),
    )
    if row:
        return _row_to_macro(row)
    if guild_id:
        row = await db.afetchone(
            "SELECT * FROM command_macros WHERE scope='guild' AND guild_id=$1 AND LOWER(name)=$2",
            (str(guild_id), slug),
        )
        if row:
            return _row_to_macro(row)
    return None


async def list_macros(
    user_id: str,
    guild_id: Optional[str] = None,
    *,
    limit: int = 50,
) -> list[CommandMacro]:
    """List personal macros for user plus guild macros for current server."""
    if guild_id:
        rows = await db.afetchall(
            """SELECT * FROM command_macros
               WHERE (scope='personal' AND owner_id=$1)
                  OR (scope='guild' AND guild_id=$2)
               ORDER BY scope ASC, usage_count DESC, name ASC
               LIMIT $3""",
            (str(user_id), str(guild_id), int(limit)),
        )
    else:
        rows = await db.afetchall(
            """SELECT * FROM command_macros
               WHERE scope='personal' AND owner_id=$1
               ORDER BY usage_count DESC, name ASC
               LIMIT $2""",
            (str(user_id), int(limit)),
        )
    return [_row_to_macro(r) for r in (rows or [])]


async def delete_macro(
    name: str,
    user_id: str,
    guild_id: Optional[str] = None,
    *,
    scope: Optional[str] = None,
    is_guild_admin: bool = False,
) -> bool:
    """Delete a macro after checking ownership / guild admin permissions."""
    macro = await resolve_macro(name, user_id, guild_id, scope=scope)
    if not macro:
        return False
    if macro.scope == "personal" and macro.owner_id != str(user_id):
        raise PermissionError("You can only delete your own personal macros.")
    if macro.scope == "guild" and macro.owner_id != str(user_id) and not is_guild_admin:
        raise PermissionError("Only the macro creator or a server administrator can delete a guild macro.")

    row = await db.afetchone(
        "DELETE FROM command_macros WHERE macro_id=$1 RETURNING macro_id",
        (macro.macro_id,),
    )
    if row:
        db.query_cache.invalidate_table("command_macros")
        await db.alog_action(str(user_id), "macro_deleted", macro.name, f"scope={macro.scope}")
        return True
    return False


async def execute_macro(
    macro: CommandMacro,
    *,
    actor_id: str,
    actor_name: str,
    guild_id: Optional[str],
    tz_name: str = "Asia/Bangkok",
    raw_args: Optional[str] = None,
    is_guild_admin: bool = False,
) -> MacroExecutionResult:
    """Execute every step of ``macro`` in sequence and return structured step logs."""
    from utils.helpers import parse_deadline

    if macro.scope == "guild" and macro.guild_id and str(guild_id or "") != macro.guild_id:
        raise PermissionError("This guild macro belongs to a different server.")
    if macro.scope == "personal" and macro.owner_id != str(actor_id):
        raise PermissionError("This personal macro belongs to another user.")

    args = parse_macro_args(raw_args)
    try:
        tz = pytz.timezone(tz_name)
    except Exception:
        tz = pytz.utc
    now_local = datetime.now(tz)

    variables: dict[str, str] = {
        "title": args.get("title", "").strip(),
        "user": actor_name or f"<@{actor_id}>",
        "today": now_local.strftime("%Y-%m-%d"),
        "tomorrow": (now_local + timedelta(days=1)).strftime("%Y-%m-%d"),
    }
    for k, v in args.items():
        if k not in variables:
            variables[k] = v

    result = MacroExecutionResult(macro=macro)
    created_task_id: Optional[int] = None
    active_project_id: Optional[int] = None

    for step in macro.steps:
        action = str(step.get("action") or "").strip().lower()

        if action == "create_task":
            raw_title = render_template_str(str(step.get("title") or "{{title}}"), variables).strip()
            if not raw_title or raw_title == "{{title}}":
                raw_title = f"[{macro.name}] Task ({variables['today']})"
            safe_title = validator.sanitize(raw_title, 200)
            if not safe_title or validator.is_suspicious(safe_title):
                raise ValueError("Invalid task title after macro expansion.")

            # Allow runtime overrides: priority / prio, due / deadline, project, tags
            prio = int(step.get("priority") or 0)
            for pk in ("priority", "prio", "p"):
                if pk in args and str(args[pk]).lstrip("pP").isdigit():
                    prio = int(str(args[pk]).lstrip("pP"))
                    break
            prio = max(0, min(7, prio))

            merged_tags = _normalize_tags_csv(
                ",".join(x for x in (str(step.get("tags") or ""), args.get("tags", "")) if x)
            )

            proj_id = step.get("project_id")
            if "project" in args and str(args["project"]).isdigit():
                proj_id = int(args["project"])
            elif "project_id" in args and str(args["project_id"]).isdigit():
                proj_id = int(args["project_id"])
            proj_id = int(proj_id) if proj_id is not None else None

            cat_id = step.get("category_id")
            cat_id = int(cat_id) if cat_id is not None else None
            if cat_id is not None:
                cat_row = await db.afetchone(
                    "SELECT category_id FROM categories WHERE category_id=$1 AND owner_id=$2",
                    (cat_id, str(actor_id)),
                )
                if not cat_row:
                    result.warnings.append(f"Category #{cat_id} not owned by actor; cleared category.")
                    cat_id = None

            # Verify project access if targeting a shared project
            if proj_id is not None:
                if not guild_id:
                    result.warnings.append(f"Skipped project #{proj_id}: run inside a server.")
                    proj_id = None
                else:
                    try:
                        from collaboration import service as collab_service
                        proj = await collab_service.get_project(proj_id, str(guild_id))
                        role = await collab_service.get_member_role(proj_id, str(actor_id))
                        is_home_admin = bool(is_guild_admin and str(proj.guild_id) == str(guild_id))
                        if not (is_home_admin or proj.owner_id == str(actor_id) or role in ("owner", "lead", "member")):
                            result.warnings.append(f"No membership in project #{proj_id}; created as personal task.")
                            proj_id = None
                    except Exception:
                        result.warnings.append(f"Project #{proj_id} not accessible; created as personal task.")
                        proj_id = None

            dl_expr = args.get("due") or args.get("deadline") or step.get("deadline_expr")
            deadline_iso: Optional[str] = None
            if dl_expr:
                dl_rendered = render_template_str(str(dl_expr), variables)
                parsed_dt = parse_deadline(dl_rendered, tz_name)
                if parsed_dt is not None:
                    if parsed_dt.tzinfo is None:
                        parsed_dt = parsed_dt.replace(tzinfo=timezone.utc)
                    deadline_iso = parsed_dt.astimezone(timezone.utc).isoformat()
                else:
                    result.warnings.append(f"Could not parse deadline '{dl_rendered}'.")

            row = await db.afetchone(
                """INSERT INTO tasks
                   (task, deadline, priority, status, category_id, tags, owner_id, project_id, guild_id)
                   VALUES ($1, $2, $3, 'Pending', $4, $5, $6, $7, $8)
                   RETURNING task_id""",
                (
                    safe_title,
                    deadline_iso,
                    prio,
                    cat_id,
                    merged_tags or None,
                    str(actor_id),
                    proj_id,
                    str(guild_id) if guild_id else None,
                ),
            )
            if not row:
                raise RuntimeError("Failed to create task during macro execution.")
            created_task_id = int(row["task_id"])
            active_project_id = proj_id
            result.created_task_id = created_task_id
            result.task_title = safe_title
            db.invalidate_stats(str(actor_id))
            tag_disp = f" · tags: `{merged_tags}`" if merged_tags else ""
            dl_disp = f" · due: `{deadline_iso[:16]}`" if deadline_iso else ""
            result.step_logs.append(f"✅ Created task `#{created_task_id}` **P{prio}**{tag_disp}{dl_disp}")

        elif action == "attach_active_sprint":
            if created_task_id is None:
                continue
            if active_project_id is None:
                result.warnings.append("Active sprint step skipped (no project linked).")
                continue
            try:
                from agile import service as agile_service
                sprint = await agile_service.get_active_sprint(active_project_id)
                if sprint:
                    ok = await agile_service.add_task_to_sprint(
                        created_task_id, sprint.sprint_id, active_project_id
                    )
                    if ok:
                        result.step_logs.append(f"🏃 Attached to active sprint **{sprint.name}** (`#{sprint.sprint_id}`)")
                    else:
                        result.warnings.append(f"Could not attach task to sprint #{sprint.sprint_id}.")
                else:
                    result.warnings.append(f"No active sprint found for project #{active_project_id}.")
            except Exception as exc:
                result.warnings.append(f"Active sprint step error: {exc}")

        elif action == "apply_dod_template":
            if created_task_id is None:
                continue
            tpl_name = render_template_str(str(step.get("template") or ""), variables).strip()
            if not tpl_name:
                continue
            try:
                from routine_workflows import service as rw_service
                tpl, added = await rw_service.apply_checklist_template(
                    created_task_id,
                    tpl_name,
                    str(actor_id),
                    guild_id=str(guild_id) if guild_id else None,
                    is_guild_admin=is_guild_admin,
                )
                result.step_logs.append(f"☑️ Applied DoD template **{tpl.name}** (+{added} items)")
            except Exception as exc:
                result.warnings.append(f"DoD template '{tpl_name}' skipped: {exc}")

        elif action == "assign_role":
            if created_task_id is None:
                continue
            raw_role = args.get("role") or step.get("role_id")
            role_id: Optional[int] = None
            if isinstance(raw_role, int):
                role_id = raw_role
            elif isinstance(raw_role, str):
                m = _ROLE_MENTION_RE.search(raw_role)
                if m:
                    role_id = int(m.group(1))
                elif raw_role.strip().isdigit():
                    role_id = int(raw_role.strip())
            if not role_id or not guild_id:
                result.warnings.append("Role assignment step skipped (missing server or role ID).")
                continue
            try:
                from assignments import service as assign_service
                await assign_service.assign_role(
                    created_task_id,
                    role_id,
                    str(actor_id),
                    str(guild_id),
                    is_guild_admin=is_guild_admin,
                )
                result.step_logs.append(f"👥 Assigned role <@&{role_id}>")
            except Exception as exc:
                result.warnings.append(f"Role assign skipped: {exc}")

    await db.aexecute(
        "UPDATE command_macros SET usage_count = usage_count + 1, updated_at = NOW() WHERE macro_id=$1",
        (macro.macro_id,),
    )
    db.query_cache.invalidate_table("command_macros")
    await db.alog_action(
        str(actor_id),
        "macro_executed",
        str(created_task_id or macro.macro_id),
        f"macro={macro.name}",
    )
    return result
