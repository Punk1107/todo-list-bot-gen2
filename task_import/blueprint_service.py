"""
task_import/blueprint_service.py — Reusable Project Blueprint Exporter & Cloner
(Gen 6.0 Feature 60 — /blueprint Group).

Exports a project's architecture (Milestones structure, Custom Field definitions,
Role Permissions matrix, DoD Checklist Templates, SLA Policy, and sanitized ECA/Cron Rules)
with ZERO personal user IDs, private tasks, or cross-guild channel/role IDs, so it can be
cleanly deployed into any other Discord server.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
from typing import Any, Mapping, Optional

from core.database import db
from core.security import validator
from utils.helpers import ensure_user

log = logging.getLogger(__name__)

BLUEPRINT_VERSION = 1
MAX_BLUEPRINT_BYTES = 512 * 1024

_STRIPPED_ACTION_KEYS = {"channel_id", "role_id", "target_user_id", "sprint_id", "owner_id", "guild_id"}


class BlueprintError(ValueError):
    """Raised when a .blueprint.json payload is malformed, oversized, or invalid."""


def _sanitize_action_step(step: Any) -> Optional[dict[str, Any]]:
    """Strip guild/user-specific IDs from a single ECA/Cron action step for portable blueprints."""
    if not isinstance(step, dict):
        return None
    cleaned: dict[str, Any] = {}
    for act_name, act_body in step.items():
        if act_name == "assign_role":
            # Never carry Discord role assignments across guilds
            continue
        if isinstance(act_body, dict):
            sub = {k: v for k, v in act_body.items() if k not in _STRIPPED_ACTION_KEYS}
            if act_name in ("notify_channel", "send_digest", "create_thread"):
                # Keep template message / structure with portable placeholder
                sub["channel_id"] = "__TARGET_CHANNEL__"
            cleaned[act_name] = sub
        else:
            cleaned[act_name] = act_body
    return cleaned or None


def sanitize_automation_actions(action_json: Any) -> dict[str, Any] | list[dict[str, Any]]:
    """Sanitize either a single action dict or a multi-step list[dict] for blueprint export."""
    if isinstance(action_json, str):
        try:
            action_json = json.loads(action_json)
        except Exception:
            return {}
    if isinstance(action_json, list):
        steps = [s for s in (_sanitize_action_step(item) for item in action_json) if s]
        return steps
    if isinstance(action_json, dict):
        return _sanitize_action_step(action_json) or {}
    return {}


async def export_project_blueprint(
    project_id: int,
    guild_id: str,
    actor_id: str,
    *,
    is_guild_admin: bool = False,
) -> dict[str, Any]:
    """
    Export sanitized architecture of ``project_id`` as a portable ``.blueprint.json`` dict.
    Strictly excludes personal user IDs, tasks, comments, and guild-specific Discord IDs.
    """
    from collaboration import service as collab_service

    project = await collab_service.get_project(project_id, guild_id)
    await collab_service.require_role(project, actor_id, "lead", is_guild_admin, caller_guild_id=guild_id)

    wip_limit = (await collab_service.get_project_wip_limit(project_id, guild_id)) or 0

    ms_rows = await db.afetchall(
        """SELECT title, target_date, status
           FROM project_milestones
           WHERE project_id = $1
           ORDER BY target_date ASC
           LIMIT 50""",
        (project_id,),
    )
    cf_rows = await db.afetchall(
        """SELECT field_key, field_label, field_type, options_json, is_required
           FROM project_custom_fields
           WHERE project_id = $1
           ORDER BY field_id ASC
           LIMIT 50""",
        (project_id,),
    )
    rp_rows = await db.afetchall(
        """SELECT role, permission, is_allowed
           FROM project_role_permissions
           WHERE project_id = $1
           ORDER BY role ASC, permission ASC""",
        (project_id,),
    )
    dod_rows = await db.afetchall(
        """SELECT name, description, items
           FROM checklist_templates
           WHERE guild_id = $1 AND is_shared = TRUE
           ORDER BY name ASC
           LIMIT 30""",
        (guild_id,),
    )
    sla_row = await db.afetchone(
        """SELECT p7_hours, p6_hours, p5_hours, p4_hours, is_active
           FROM project_sla_policies
           WHERE project_id = $1""",
        (project_id,),
    )
    project_guild_id = str(getattr(project, "guild_id", None) or guild_id)
    allow_unscoped_rules = bool(is_guild_admin and project_guild_id == str(guild_id))
    rule_scope_clause = (
        "((condition_json->>'project_id') = $2 OR (condition_json->>'project_id') IS NULL)"
        if allow_unscoped_rules
        else "(condition_json->>'project_id') = $2"
    )
    rule_rows = await db.afetchall(
        f"""SELECT name, trigger_event, condition_json, action_json, cron_expr, cron_tz
           FROM automation_rules
           WHERE guild_id = $1 AND is_active = TRUE
             AND {rule_scope_clause}
           ORDER BY rule_id ASC
           LIMIT 30""",
        (project_guild_id, str(project_id)),
    )

    now = datetime.now(timezone.utc)
    base_dt = project.created_at if isinstance(getattr(project, "created_at", None), datetime) else now
    if base_dt.tzinfo is None:
        base_dt = base_dt.replace(tzinfo=timezone.utc)

    milestones = []
    for m in (ms_rows or []):
        td = m.get("target_date")
        if isinstance(td, str):
            try:
                td = datetime.fromisoformat(td.replace("Z", "+00:00"))
            except ValueError:
                td = now + timedelta(days=14)
        if isinstance(td, datetime):
            if td.tzinfo is None:
                td = td.replace(tzinfo=timezone.utc)
            offset_days = max(1, min(730, int(round((td - base_dt).total_seconds() / 86400.0))))
        else:
            offset_days = 14
        milestones.append({"title": str(m["title"])[:150], "relative_offset_days": offset_days})

    custom_fields = []
    for cf in (cf_rows or []):
        opts = cf.get("options_json") or []
        if isinstance(opts, str):
            try:
                opts = json.loads(opts)
            except Exception:
                opts = []
        custom_fields.append(
            {
                "field_key": str(cf["field_key"])[:64],
                "field_label": str(cf["field_label"])[:100],
                "field_type": str(cf["field_type"]),
                "options": opts if isinstance(opts, list) else [],
                "is_required": bool(cf.get("is_required", False)),
            }
        )

    role_permissions = [
        {"role": str(rp["role"]), "permission": str(rp["permission"]), "is_allowed": bool(rp["is_allowed"])}
        for rp in (rp_rows or [])
    ]

    dod_templates = []
    for dt_row in (dod_rows or []):
        items = dt_row.get("items") or []
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        dod_templates.append(
            {
                "name": str(dt_row["name"])[:100],
                "description": str(dt_row.get("description") or "")[:300],
                "items": [str(x)[:200] for x in items[:30]] if isinstance(items, list) else [],
            }
        )

    sla_policy = None
    if sla_row:
        sla_policy = {
            "p7_hours": float(sla_row.get("p7_hours", 2.0)),
            "p6_hours": float(sla_row.get("p6_hours", 8.0)),
            "p5_hours": float(sla_row.get("p5_hours", 24.0)),
            "p4_hours": float(sla_row.get("p4_hours", 48.0)),
            "is_active": bool(sla_row.get("is_active", True)),
        }

    automation_rules = []
    for rr in (rule_rows or []):
        cond = rr.get("condition_json") or {}
        if isinstance(cond, str):
            try:
                cond = json.loads(cond)
            except Exception:
                cond = {}
        # Strip project_id from exported condition so it binds cleanly to the deployed project
        if isinstance(cond, dict):
            cond = {k: v for k, v in cond.items() if k != "project_id"}
        else:
            cond = {}
        sanitized_act = sanitize_automation_actions(rr.get("action_json"))
        if not sanitized_act:
            continue
        automation_rules.append(
            {
                "name": str(rr["name"])[:120],
                "trigger_event": str(rr["trigger_event"]),
                "cron_expr": rr.get("cron_expr"),
                "cron_tz": str(rr.get("cron_tz") or "UTC"),
                "condition_json": cond,
                "action_json": sanitized_act,
            }
        )

    return {
        "blueprint_version": BLUEPRINT_VERSION,
        "exported_at": now.isoformat(),
        "project": {
            "name": str(project.name)[:100],
            "description": str(project.description or "")[:500],
            "color": str(project.color or "#5865F2"),
            "emoji": str(project.emoji or "📁"),
            "wip_limit": int(wip_limit),
        },
        "milestones": milestones,
        "custom_fields": custom_fields,
        "role_permissions": role_permissions,
        "dod_templates": dod_templates,
        "sla_policy": sla_policy,
        "automation_rules": automation_rules,
    }


def validate_blueprint_bytes(raw_bytes: bytes) -> dict[str, Any]:
    """Validate an uploaded `.blueprint.json` payload and return normalized dict."""
    if len(raw_bytes) > MAX_BLUEPRINT_BYTES:
        raise BlueprintError("Blueprint file exceeds the 512 KB limit.")
    try:
        data = json.loads(raw_bytes.decode("utf-8-sig"))
    except Exception as exc:
        raise BlueprintError(f"Invalid blueprint JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise BlueprintError("Blueprint root must be a JSON object.")
    raw_ver = data.get("blueprint_version")
    try:
        ver = int(raw_ver if raw_ver is not None else 0)
    except (ValueError, TypeError) as exc:
        raise BlueprintError(f"Invalid blueprint_version '{raw_ver}'.") from exc
    if ver != BLUEPRINT_VERSION:
        raise BlueprintError(f"Unsupported blueprint_version '{ver}' (expected {BLUEPRINT_VERSION}).")
    proj = data.get("project")
    if not isinstance(proj, dict) or not str(proj.get("name") or "").strip():
        raise BlueprintError("Blueprint missing valid 'project.name'.")
    if proj.get("wip_limit") is not None:
        try:
            int(proj["wip_limit"])
        except (ValueError, TypeError) as exc:
            raise BlueprintError("Blueprint 'project.wip_limit' must be an integer.") from exc
    for list_key in ("milestones", "custom_fields", "role_permissions", "dod_templates", "automation_rules"):
        val = data.get(list_key)
        if val is not None and not isinstance(val, list):
            raise BlueprintError(f"Blueprint '{list_key}' must be a JSON list.")
    sla_val = data.get("sla_policy")
    if sla_val is not None and not isinstance(sla_val, dict):
        raise BlueprintError("Blueprint 'sla_policy' must be a JSON object.")
    return data


async def deploy_project_blueprint(
    guild_id: str,
    owner_id: str,
    blueprint: Mapping[str, Any],
    *,
    project_name_override: Optional[str] = None,
) -> dict[str, Any]:
    """
    Instantiate a brand-new project from a validated blueprint payload inside ``guild_id``.
    Creates Project + Milestones + Custom Fields + Role Permissions + DoD Templates + SLA Policy
    + (paused) sanitized Automation Rules.
    """
    from collaboration import service as collab_service

    proj_meta = blueprint.get("project") or {}
    raw_name = (project_name_override or proj_meta.get("name") or "Cloned Project").strip()
    clean_name = validator.sanitize(raw_name, 100) or "Cloned Project"
    clean_desc = validator.sanitize(str(proj_meta.get("description") or ""), 500)
    color = str(proj_meta.get("color") or "#5865F2")[:16]
    emoji = str(proj_meta.get("emoji") or "📁")[:16]

    await ensure_user(owner_id)
    project = await collab_service.create_project(
        guild_id=guild_id,
        name=clean_name,
        owner_id=owner_id,
        description=clean_desc or None,
        color=color,
        emoji=emoji,
    )
    pid = project.project_id
    counts = {
        "milestones": 0,
        "custom_fields": 0,
        "role_permissions": 0,
        "dod_templates": 0,
        "sla_configured": False,
        "automation_rules": 0,
    }

    try:
        wip_limit = int(proj_meta.get("wip_limit") or 0)
    except (ValueError, TypeError) as exc:
        raise BlueprintError("Invalid 'project.wip_limit' value.") from exc
    if wip_limit > 0:
        try:
            await collab_service.set_project_wip_limit(pid, guild_id, wip_limit, owner_id, is_guild_admin=True)
        except Exception:
            pass

    now = datetime.now(timezone.utc)
    milestone_rows: list[tuple[Any, ...]] = []
    for m in list(blueprint.get("milestones") or [])[:50]:
        if not isinstance(m, dict) or not m.get("title"):
            continue
        title = validator.sanitize(str(m["title"]), 150)
        try:
            raw_offset = int(m.get("relative_offset_days") or 14)
        except (ValueError, TypeError) as exc:
            raise BlueprintError("Invalid milestone 'relative_offset_days' value.") from exc
        offset_days = max(1, min(730, raw_offset))
        if title:
            milestone_rows.append((pid, title, now + timedelta(days=offset_days)))

    valid_ftypes = {"select", "text", "number", "date"}
    cf_rows: list[tuple[Any, ...]] = []
    for cf in list(blueprint.get("custom_fields") or [])[:50]:
        if not isinstance(cf, dict):
            continue
        fkey = validator.sanitize(str(cf.get("field_key") or ""), 64).lower().replace(" ", "_")
        flabel = validator.sanitize(str(cf.get("field_label") or fkey), 100)
        ftype = str(cf.get("field_type") or "text").lower()
        if not fkey or ftype not in valid_ftypes:
            continue
        opts = cf.get("options") if isinstance(cf.get("options"), list) else []
        cf_rows.append((pid, guild_id, fkey, flabel, ftype, json.dumps(opts[:30]), bool(cf.get("is_required", False)), owner_id))

    rp_rows: list[tuple[Any, ...]] = []
    for rp in list(blueprint.get("role_permissions") or [])[:60]:
        if not isinstance(rp, dict):
            continue
        role = str(rp.get("role") or "")
        perm = str(rp.get("permission") or "")
        if role not in ("lead", "member", "viewer") or not perm:
            continue
        rp_rows.append((pid, role, perm[:64], bool(rp.get("is_allowed", False))))

    dod_rows: list[tuple[Any, ...]] = []
    for tpl in list(blueprint.get("dod_templates") or [])[:30]:
        if not isinstance(tpl, dict) or not tpl.get("name"):
            continue
        tname = validator.sanitize(str(tpl["name"]), 100)
        tdesc = validator.sanitize(str(tpl.get("description") or ""), 300)
        items = [validator.sanitize(str(x), 200) for x in list(tpl.get("items") or [])[:30] if str(x).strip()]
        if tname and items:
            dod_rows.append((tname, owner_id, guild_id, tdesc, json.dumps(items)))

    rule_rows: list[tuple[Any, ...]] = []
    for rr in list(blueprint.get("automation_rules") or [])[:20]:
        if not isinstance(rr, dict) or not rr.get("name") or not rr.get("trigger_event"):
            continue
        rname = validator.sanitize(str(rr["name"]), 120)
        trig = str(rr["trigger_event"])
        if trig not in ("task_created", "task_completed", "checklist_completed", "task_overdue", "cron"):
            continue
        cond = rr.get("condition_json") if isinstance(rr.get("condition_json"), dict) else {}
        cond = {**cond, "project_id": pid}
        act = sanitize_automation_actions(rr.get("action_json"))
        if not act:
            continue
        rule_rows.append((
            guild_id,
            rname,
            trig,
            json.dumps(cond),
            json.dumps(act),
            owner_id,
            rr.get("cron_expr"),
            str(rr.get("cron_tz") or "UTC"),
        ))

    milestone_sql = """INSERT INTO project_milestones (project_id, title, target_date, status)
               VALUES ($1, $2, $3, 'active')"""
    cf_sql = """INSERT INTO project_custom_fields
                   (project_id, guild_id, field_key, field_label, field_type, options_json, is_required, created_by)
               VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8)
               ON CONFLICT (project_id, field_key) DO NOTHING"""
    rp_sql = """INSERT INTO project_role_permissions (project_id, role, permission, is_allowed)
               VALUES ($1, $2, $3, $4)
               ON CONFLICT (project_id, role, permission) DO UPDATE SET is_allowed = EXCLUDED.is_allowed"""
    dod_sql = """INSERT INTO checklist_templates (name, owner_id, guild_id, description, items, is_shared)
               VALUES ($1, $2, $3, $4, $5::jsonb, TRUE)
               ON CONFLICT DO NOTHING"""
    # Deployed rules start paused (is_active=FALSE) so target server admin can bind channels safely
    rule_sql = """INSERT INTO automation_rules
                   (guild_id, name, trigger_event, condition_json, action_json,
                    is_active, created_by, cron_expr, cron_tz, created_at)
               VALUES ($1, $2, $3, $4::jsonb, $5::jsonb, FALSE, $6, $7, $8, NOW())"""

    if getattr(db, "_pool", None) is not None:
        async with db.acquire() as conn:
            async with conn.transaction():
                if milestone_rows:
                    await conn.executemany(milestone_sql, milestone_rows)
                if cf_rows:
                    await conn.executemany(cf_sql, cf_rows)
                if rp_rows:
                    await conn.executemany(rp_sql, rp_rows)
                if dod_rows:
                    await conn.executemany(dod_sql, dod_rows)
                if rule_rows:
                    await conn.executemany(rule_sql, rule_rows)
    else:
        for params in milestone_rows:
            await db.aexecute(milestone_sql, params)
        for params in cf_rows:
            await db.aexecute(cf_sql, params)
        for params in rp_rows:
            await db.aexecute(rp_sql, params)
        for params in dod_rows:
            await db.aexecute(dod_sql, params)
        for params in rule_rows:
            await db.aexecute(rule_sql, params)

    counts["milestones"] = len(milestone_rows)
    counts["custom_fields"] = len(cf_rows)
    counts["role_permissions"] = len(rp_rows)
    counts["dod_templates"] = len(dod_rows)
    counts["automation_rules"] = len(rule_rows)

    sla = blueprint.get("sla_policy")
    if isinstance(sla, dict):
        from automation import engine as auto_engine
        try:
            await auto_engine.upsert_project_sla_policy(
                project_id=pid,
                guild_id=guild_id,
                p7_hours=float(sla.get("p7_hours", 2.0)),
                p6_hours=float(sla.get("p6_hours", 8.0)),
                p5_hours=float(sla.get("p5_hours", 24.0)),
                p4_hours=float(sla.get("p4_hours", 48.0)),
                is_active=bool(sla.get("is_active", True)),
            )
            counts["sla_configured"] = True
        except Exception:
            pass

    db.query_cache.invalidate_tables(
        [
            "projects",
            "project_milestones",
            "project_custom_fields",
            "project_role_permissions",
            "checklist_templates",
            "project_sla_policies",
            "automation_rules",
        ]
    )
    await db.alog_action(owner_id, "blueprint_deployed", str(pid), clean_name)
    return {"project": project, "counts": counts}
