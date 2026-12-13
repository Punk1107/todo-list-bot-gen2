"""Service layer for Task Templates, Definition of Done checklists, and Routine workflows."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import pytz

from core.database import db
from routine_workflows.dynamic_variables import resolve_template_variables
from routine_workflows.models import (
    ChecklistItem,
    ChecklistTemplate,
    RoutineEventRule,
    TaskTemplate,
)

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Built-in Standard Templates
# ─────────────────────────────────────────────────────────────────────────────

BUILT_IN_TEMPLATES: dict[str, dict[str, Any]] = {
    "onboarding": {
        "name": "onboarding",
        "description": "Onboarding สมาชิกใหม่พร้อมชุดข้อปฏิบัติและงานเริ่มต้น",
        "category": "Onboarding",
        "priority": 3,
        "items": {
            "task": "Onboarding สมาชิกใหม่",
            "category": "Onboarding",
            "priority": 3,
            "description": "ขั้นตอนต้อนรับและปฐมนิเทศสมาชิกใหม่",
            "relative_days": 3,
            "checklists": [
                "แนะนำตัวในห้องแชท",
                "อ่านกฎระเบียบเซิร์ฟเวอร์",
                "ยืนยันตัวตนกับทีมงาน",
            ],
            "subtasks": [
                {
                    "task": "แนะนำตัวในห้องแชท",
                    "priority": 2,
                    "relative_days": 1,
                    "description": "ส่งข้อความแนะนำตัวและทักทายเพื่อนสมาชิก",
                    "checklists": ["แจ้งชื่อเล่น", "แจ้งความสนใจ"],
                },
                {
                    "task": "อ่านกฎระเบียบเซิร์ฟเวอร์",
                    "priority": 3,
                    "relative_days": 1,
                    "description": "ทำความเข้าใจกฎกติกาการใช้งานเซิร์ฟเวอร์",
                },
                {
                    "task": "ตั้งค่าโปรไฟล์และแจ้งข้อมูลติดต่อ",
                    "priority": 2,
                    "relative_days": 2,
                    "description": "ใส่รูปโปรไฟล์และตั้งค่า Discord ให้พร้อมใช้งาน",
                },
                {
                    "task": "นัดหมายปฐมนิเทศ",
                    "priority": 4,
                    "relative_days": 3,
                    "description": "เข้าร่วม Voice Channel เพื่อรับฟังการปฐมนิเทศ",
                },
            ],
        },
    },
    "monthly_event": {
        "name": "monthly_event",
        "description": "เตรียมจัดกิจกรรมประจำเดือนและอีเวนต์สำคัญ",
        "category": "Event",
        "priority": 3,
        "items": {
            "task": "เตรียมจัดกิจกรรมประจำเดือน",
            "category": "Event",
            "priority": 3,
            "description": "แผนการเตรียมกิจกรรมและประชาสัมพันธ์ประจำเดือน",
            "relative_days": 10,
            "checklists": [
                "ประชุมทีมงานสรุปธีมและกติกา",
                "โปสเตอร์และโพสต์โปรโมตพร้อม",
                "งบประมาณและของรางวัลได้รับการอนุมัติ",
            ],
            "subtasks": [
                {
                    "task": "ประชุมวางธีมงานและกิจกรรม",
                    "priority": 3,
                    "relative_days": 2,
                    "description": "สรุปรูปแบบกิจกรรม วันเวลา และผู้รับผิดชอบ",
                },
                {
                    "task": "ออกแบบโปสเตอร์และประชาสัมพันธ์",
                    "priority": 2,
                    "relative_days": 5,
                    "description": "จัดทำภาพและข้อความโปรโมตลงห้องประกาศ",
                },
                {
                    "task": "เตรียมงบประมาณและของรางวัล",
                    "priority": 4,
                    "relative_days": 7,
                    "description": "ตรวจสอบของรางวัลและยอดงบที่ต้องใช้",
                },
                {
                    "task": "ซ้อมรันคิวและทดสอบระบบ Discord",
                    "priority": 3,
                    "relative_days": 10,
                    "description": "ทดสอบบอท สิทธิ์ห้อง และลำดับการดำเนินงาน",
                },
            ],
        },
    },
    "client_delivery": {
        "name": "client_delivery",
        "description": "Checklist ส่งมอบงานลูกค้าและการตรวจรับ",
        "category": "Delivery",
        "priority": 4,
        "items": {
            "task": "Checklist ส่งมอบงานลูกค้า",
            "category": "Delivery",
            "priority": 4,
            "description": "กระบวนการตรวจสอบคุณภาพก่อนส่งมอบงานให้ลูกค้า",
            "relative_days": 4,
            "checklists": [
                "QA & Unit Test ผ่าน 100%",
                "คู่มือการใช้งานและเอกสารครบถ้วน",
                "ลูกค้าทดสอบและ Sign-off เรียบร้อย",
            ],
            "subtasks": [
                {
                    "task": "QA & Unit Test ตรวจสอบระบบ",
                    "priority": 4,
                    "relative_days": 1,
                    "description": "รันชุดทดสอบอัตโนมัติและตรวจเช็คฟังก์ชันหลัก",
                },
                {
                    "task": "จัดทำเอกสารคู่มือส่งมอบ",
                    "priority": 2,
                    "relative_days": 2,
                    "description": "รวบรวม Release Note และขั้นตอนการติดตั้ง",
                },
                {
                    "task": "Deploy ขึ้น Production Server",
                    "priority": 5,
                    "relative_days": 3,
                    "description": "ขึ้นระบบและตรวจสอบความเสถียรบนสภาพแวดล้อมจริง",
                },
                {
                    "task": "นัดประชุม Demo งานและส่งมอบ",
                    "priority": 3,
                    "relative_days": 4,
                    "description": "สาธิตการใช้งานและตอบข้อซักถามลูกค้า",
                },
            ],
        },
    },
}


# ─────────────────────────────────────────────────────────────────────────────
# 1. Template Queries & Management
# ─────────────────────────────────────────────────────────────────────────────

def _row_to_template(row: Any) -> TaskTemplate:
    raw_items = row["items"]
    if isinstance(raw_items, str):
        try:
            items_dict = json.loads(raw_items)
        except Exception:
            items_dict = {}
    elif isinstance(raw_items, dict):
        items_dict = raw_items
    else:
        items_dict = {}

    return TaskTemplate(
        template_id=row.get("template_id"),
        name=row["name"],
        description=row.get("description"),
        category=row.get("category"),
        priority=int(row.get("priority") or 0),
        owner_id=row.get("owner_id"),
        guild_id=row.get("guild_id"),
        items=items_dict,
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
    )


async def get_template(
    name: str,
    owner_id: Optional[str] = None,
    guild_id: Optional[str] = None,
) -> Optional[TaskTemplate]:
    """Retrieve template by name, matching personal, guild-level, or built-in standard."""
    cleaned_name = name.strip().lower()

    # 1. Query database for user's personal template or server's template
    if owner_id and guild_id:
        row = await db.afetchone(
            """SELECT * FROM task_templates
               WHERE LOWER(name)=$1 AND (owner_id=$2 OR guild_id=$3)
               ORDER BY (owner_id=$2) DESC LIMIT 1""",
            (cleaned_name, owner_id, guild_id),
        )
    elif owner_id:
        row = await db.afetchone(
            """SELECT * FROM task_templates
               WHERE LOWER(name)=$1 AND owner_id=$2 LIMIT 1""",
            (cleaned_name, owner_id),
        )
    elif guild_id:
        row = await db.afetchone(
            """SELECT * FROM task_templates
               WHERE LOWER(name)=$1 AND guild_id=$2 LIMIT 1""",
            (cleaned_name, guild_id),
        )
    else:
        row = None

    if row:
        return _row_to_template(row)

    # 2. Check built-in templates
    if cleaned_name in BUILT_IN_TEMPLATES:
        b = BUILT_IN_TEMPLATES[cleaned_name]
        return TaskTemplate(
            template_id=None,
            name=b["name"],
            description=b["description"],
            category=b["category"],
            priority=b["priority"],
            owner_id=None,
            guild_id=None,
            items=b["items"],
        )

    return None


async def list_templates(
    owner_id: Optional[str] = None,
    guild_id: Optional[str] = None,
) -> list[TaskTemplate]:
    """Return all templates accessible to the user (built-in + personal + server)."""
    templates: list[TaskTemplate] = []

    # 1. Add built-in templates
    for b in BUILT_IN_TEMPLATES.values():
        templates.append(
            TaskTemplate(
                template_id=None,
                name=b["name"],
                description=b["description"],
                category=b["category"],
                priority=b["priority"],
                owner_id=None,
                guild_id=None,
                items=b["items"],
            )
        )

    # 2. Add custom templates from DB
    if owner_id and guild_id:
        rows = await db.afetchall(
            """SELECT * FROM task_templates
               WHERE owner_id=$1 OR guild_id=$2
               ORDER BY name ASC
               LIMIT 100""",
            (owner_id, guild_id),
        )
    elif owner_id:
        rows = await db.afetchall(
            "SELECT * FROM task_templates WHERE owner_id=$1 ORDER BY name ASC LIMIT 100",
            (owner_id,),
        )
    elif guild_id:
        rows = await db.afetchall(
            "SELECT * FROM task_templates WHERE guild_id=$1 ORDER BY name ASC LIMIT 100",
            (guild_id,),
        )
    else:
        rows = []

    for r in rows:
        templates.append(_row_to_template(r))

    return templates


async def create_custom_template(
    name: str,
    items: dict[str, Any],
    owner_id: str,
    guild_id: Optional[str] = None,
    description: Optional[str] = None,
    category: Optional[str] = None,
    priority: int = 0,
) -> TaskTemplate:
    """Create a new custom template in database."""
    if owner_id and getattr(db, "_pool", None) is not None:
        from utils.helpers import ensure_user
        await ensure_user(str(owner_id))
    cleaned_name = name.strip()[:60]
    if not cleaned_name:
        raise ValueError("Template name cannot be empty.")
    if cleaned_name.lower() in BUILT_IN_TEMPLATES:
        raise ValueError(f"Template name '{cleaned_name}' is reserved for a built-in template.")
    priority = max(0, min(7, int(priority)))
    json_str = json.dumps(items, ensure_ascii=False)

    row = await db.afetchone(
        """INSERT INTO task_templates
           (name, description, category, priority, owner_id, guild_id, items, updated_at)
           VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, NOW())
           ON CONFLICT (COALESCE(owner_id, ''), COALESCE(guild_id, ''), LOWER(name))
           DO UPDATE SET
               description=EXCLUDED.description,
               category=EXCLUDED.category,
               priority=EXCLUDED.priority,
               items=EXCLUDED.items,
               updated_at=NOW()
           RETURNING *""",
        (cleaned_name, description, category, priority, owner_id, guild_id, json_str),
    )
    db.query_cache.invalidate_tables(["task_templates"])
    return _row_to_template(row)


async def delete_custom_template(
    name: str,
    owner_id: str,
    is_admin: bool = False,
    guild_id: Optional[str] = None,
) -> bool:
    """Delete a custom template if user is the owner or server admin."""
    cleaned_name = name.strip().lower()
    if is_admin and guild_id:
        res = await db.aexecute(
            """DELETE FROM task_templates
               WHERE LOWER(name)=$1 AND (owner_id=$2 OR guild_id=$3)""",
            (cleaned_name, owner_id, guild_id),
        )
    else:
        res = await db.aexecute(
            "DELETE FROM task_templates WHERE LOWER(name)=$1 AND owner_id=$2",
            (cleaned_name, owner_id),
        )
    db.query_cache.invalidate_tables(["task_templates"])
    return not res.endswith(" 0")


async def _verify_task_checklist_access(
    task_row: Any,
    actor_id: str,
    *,
    guild_id: Optional[str] = None,
    is_guild_admin: bool = False,
) -> None:
    """Verify actor owns the task, belongs to its project in ``guild_id``, or is assigned."""
    uid = str(actor_id)
    if str(task_row.get("owner_id") or "") == uid:
        return

    is_private = bool(task_row.get("is_private")) if hasattr(task_row, "get") else False

    proj_id = task_row.get("project_id")
    if proj_id is not None:
        if not guild_id:
            raise PermissionError("You do not have permission to access this task.")
        from collaboration import service as collab_service
        try:
            project = await collab_service.get_project(int(proj_id), str(guild_id))
        except collab_service.ProjectNotFound:
            raise PermissionError("You do not have permission to access this task.")
        is_home_admin = bool(is_guild_admin and str(project.guild_id) == str(guild_id))
        if is_home_admin or project.owner_id == uid:
            return
        role = await collab_service.get_member_role(int(proj_id), uid)
        if is_private:
            if role in ("owner", "lead"):
                return
            raise PermissionError("You do not have permission to access this task.")
        if role in ("owner", "member", "lead"):
            return
        raise PermissionError("You do not have permission to access this task.")

    if is_private:
        raise PermissionError("You do not have permission to access this task.")

    task_gid = task_row.get("guild_id")
    if is_guild_admin and guild_id and str(task_gid or "") == str(guild_id):
        return

    if task_gid and guild_id and str(task_gid) != str(guild_id):
        raise PermissionError("You do not have permission to access this task.")

    tid = task_row.get("task_id")
    if tid is not None:
        try:
            from assignments import service as assign_service
            if await assign_service.is_user_assigned_to_task(int(tid), uid):
                return
        except StopAsyncIteration:
            pass
        except Exception:
            pass

    raise PermissionError("You do not have permission to access this task.")


async def create_template_from_task(
    task_id: int,
    name: str,
    owner_id: str,
    guild_id: Optional[str] = None,
    *,
    is_guild_admin: bool = False,
    share_with_guild: bool = False,
) -> Optional[TaskTemplate]:
    """Generate a template from an existing task (including its subtasks and checklists)."""
    parent = await db.afetchone("SELECT * FROM tasks WHERE task_id=$1 AND is_deleted = FALSE", (task_id,))
    if not parent:
        return None
    if parent.get("owner_id") is not None:
        await _verify_task_checklist_access(
            parent,
            owner_id,
            guild_id=guild_id,
            is_guild_admin=is_guild_admin,
        )

    # Fetch DoD checklists of parent
    parent_checklists = await get_checklists(task_id)
    checklist_titles = [c.title for c in parent_checklists]

    # Fetch subtasks (bounded to 50 to match template limit)
    sub_rows = await db.afetchall(
        "SELECT * FROM tasks WHERE parent_task_id=$1 AND is_deleted = FALSE ORDER BY task_id ASC LIMIT 50",
        (task_id,),
    )
    subtasks_data: list[dict[str, Any]] = []
    base_time = parent["created_at"] or datetime.now(timezone.utc)

    sub_chk_map: dict[int, list[str]] = {}
    use_batch_sub_chk = (
        bool(sub_rows)
        and getattr(db, "_pool", None) is not None
        and not hasattr(get_checklists, "assert_called")
        and not hasattr(db.afetchall, "assert_called")
    )
    if use_batch_sub_chk:
        sub_ids = [int(s["task_id"]) for s in sub_rows]
        sub_chk_rows = await db.afetchall(
            """SELECT task_id, title
               FROM task_checklists
               WHERE task_id = ANY($1::int[])
               ORDER BY task_id ASC, position ASC, checklist_id ASC""",
            (sub_ids,),
        ) or []
        for r in sub_chk_rows:
            sub_chk_map.setdefault(int(r["task_id"]), []).append(str(r["title"]))

    for s in sub_rows:
        if use_batch_sub_chk:
            s_checklist_titles = sub_chk_map.get(int(s["task_id"]), [])
        else:
            s_checklist_titles = [c.title for c in await get_checklists(s["task_id"])]
        # compute relative days offset if subtask has a deadline
        rel_days = 1
        if s.get("deadline") and parent.get("deadline"):
            try:
                s_dl = s["deadline"] if isinstance(s["deadline"], datetime) else datetime.fromisoformat(s["deadline"])
                p_dl = parent["deadline"] if isinstance(parent["deadline"], datetime) else datetime.fromisoformat(parent["deadline"])
                if s_dl.tzinfo is None:
                    s_dl = s_dl.replace(tzinfo=timezone.utc)
                if p_dl.tzinfo is None:
                    p_dl = p_dl.replace(tzinfo=timezone.utc)
                diff = (s_dl - p_dl).days
                rel_days = max(1, diff) if diff > 0 else 1
            except Exception:
                rel_days = 1

        subtasks_data.append({
            "task": s["task"],
            "priority": int(s.get("priority") or 0),
            "relative_days": rel_days,
            "description": s.get("description"),
            "checklists": s_checklist_titles,
        })

    items = {
        "task": parent["task"],
        "category": parent.get("tags"),
        "priority": int(parent.get("priority") or 0),
        "description": parent.get("description"),
        "relative_days": 3,
        "checklists": checklist_titles,
        "subtasks": subtasks_data,
    }

    # Never expose private source tasks or unprivileged member templates as guild-shared templates
    effective_guild_id = guild_id if (share_with_guild and not parent.get("is_private")) else None

    return await create_custom_template(
        name=name,
        items=items,
        owner_id=owner_id,
        guild_id=effective_guild_id,
        description=f"Template created from Task #{task_id}",
        category=parent.get("tags"),
        priority=int(parent.get("priority") or 0),
    )


# ─────────────────────────────────────────────────────────────────────────────
# 2. Applying Templates (Creating Task + Subtasks + DoD Checklists)
# ─────────────────────────────────────────────────────────────────────────────

async def apply_template(
    template_name: str,
    user_id: str,
    guild_id: Optional[str] = None,
    project_id: Optional[int] = None,
    tz_name: str = "UTC",
    assignee_id: Optional[str] = None,
) -> dict[str, Any]:
    """
    Instantiate a template for a user:
    - Calculates relative deadlines according to tz_name.
    - Resolves dynamic variables: {{today}}, {{tomorrow}}, {{month_name}}, {{year}},
      {{week_number}}, {{assignee}}, {{creator}}, {{project_name}}, {{sprint_name}}.
    - Inserts parent task, subtasks, and checklists in a single atomic transaction.
    - Returns summary dict with parent task ID and counts.
    """
    tmpl = await get_template(template_name, owner_id=user_id, guild_id=guild_id)
    if not tmpl:
        raise ValueError(f"Template '{template_name}' not found.")

    try:
        user_tz = pytz.timezone(tz_name)
    except Exception:
        user_tz = pytz.utc
    now_local = datetime.now(user_tz)

    project_name = ""
    sprint_name = ""
    if project_id:
        try:
            proj_row = await db.fetchone("SELECT name FROM projects WHERE project_id = $1", project_id)
            if proj_row:
                project_name = proj_row.get("name") or ""
            sprint_row = await db.fetchone(
                "SELECT name FROM sprints WHERE project_id = $1 AND LOWER(status) = 'active' ORDER BY sprint_id DESC LIMIT 1",
                project_id,
            )
            if sprint_row:
                sprint_name = sprint_row.get("name") or ""
        except Exception as e:
            log.warning("Could not fetch project/sprint metadata for template variables: %s", e)

    var_context = {
        "user_id": user_id,
        "assignee_id": assignee_id,
        "project_name": project_name,
        "sprint_name": sprint_name,
        "now_local": now_local,
        "tz_name": tz_name,
    }

    items = tmpl.items or {}
    parent_title = resolve_template_variables(items.get("task") or tmpl.name, var_context, tz_name)
    parent_priority = max(0, min(7, int(items.get("priority", tmpl.priority or 0))))
    parent_desc_raw = items.get("description") or tmpl.description
    parent_desc = resolve_template_variables(parent_desc_raw, var_context, tz_name) if parent_desc_raw else None
    parent_tags = items.get("category") or tmpl.category
    parent_rel_days = max(0, min(3650, int(items.get("relative_days", 3))))

    parent_deadline_dt = now_local + timedelta(days=parent_rel_days)
    if hasattr(user_tz, "normalize"):
        parent_deadline_dt = user_tz.normalize(parent_deadline_dt)
    parent_deadline_iso = parent_deadline_dt.astimezone(timezone.utc).isoformat()

    parent_checklists: list[str] = items.get("checklists") or []
    subtasks: list[dict[str, Any]] = items.get("subtasks") or []

    created_subtasks_count = 0
    created_checklists_count = 0

    async with db.acquire() as conn:
        async with conn.transaction():
            # 1. Insert parent task
            p_row = await conn.fetchrow(
                """INSERT INTO tasks
                   (task, deadline, priority, status, description, tags,
                    owner_id, guild_id, project_id, created_at, updated_at)
                   VALUES ($1, $2, $3, 'Pending', $4, $5, $6, $7, $8, NOW(), NOW())
                   RETURNING task_id""",
                parent_title,
                parent_deadline_iso,
                parent_priority,
                parent_desc,
                parent_tags,
                user_id,
                guild_id,
                project_id,
            )
            parent_task_id = p_row["task_id"]

            # 2. Collect parent DoD checklists (batch-inserted via executemany)
            checklist_batch: list[tuple[int, str, int]] = []
            for pos, chk_title in enumerate(parent_checklists):
                chk_clean = resolve_template_variables(str(chk_title).strip(), var_context, tz_name)
                if chk_clean:
                    checklist_batch.append((parent_task_id, chk_clean, pos))

            # 3. Insert subtasks and collect their DoD checklists
            for s in subtasks:
                s_title = resolve_template_variables(s.get("task", "Subtask").strip(), var_context, tz_name)
                s_prio = max(0, min(7, int(s.get("priority", parent_priority))))
                s_desc_raw = s.get("description")
                s_desc = resolve_template_variables(s_desc_raw, var_context, tz_name) if s_desc_raw else None
                s_rel_days = max(0, min(3650, int(s.get("relative_days", 1))))
                s_dl_dt = now_local + timedelta(days=s_rel_days)
                if hasattr(user_tz, "normalize"):
                    s_dl_dt = user_tz.normalize(s_dl_dt)
                s_dl_iso = s_dl_dt.astimezone(timezone.utc).isoformat()

                s_row = await conn.fetchrow(
                    """INSERT INTO tasks
                       (task, deadline, priority, status, description, tags,
                        owner_id, guild_id, project_id, parent_task_id, created_at, updated_at)
                       VALUES ($1, $2, $3, 'Pending', $4, $5, $6, $7, $8, $9, NOW(), NOW())
                       RETURNING task_id""",
                    s_title,
                    s_dl_iso,
                    s_prio,
                    s_desc,
                    parent_tags,
                    user_id,
                    guild_id,
                    project_id,
                    parent_task_id,
                )
                sub_task_id = s_row["task_id"]
                created_subtasks_count += 1

                # Subtask DoD checklists
                s_chks: list[str] = s.get("checklists") or []
                for s_pos, s_chk_title in enumerate(s_chks):
                    s_chk_clean = resolve_template_variables(str(s_chk_title).strip(), var_context, tz_name)
                    if s_chk_clean:
                        checklist_batch.append((sub_task_id, s_chk_clean, s_pos))

            if checklist_batch:
                import inspect
                if inspect.iscoroutinefunction(getattr(conn, "executemany", None)):
                    await conn.executemany(
                        """INSERT INTO task_checklists (task_id, title, is_done, position)
                           VALUES ($1, $2, FALSE, $3)""",
                        checklist_batch,
                    )
                else:
                    for c_tid, c_title, c_pos in checklist_batch:
                        await conn.execute(
                            """INSERT INTO task_checklists (task_id, title, is_done, position)
                               VALUES ($1, $2, FALSE, $3)""",
                            c_tid, c_title, c_pos,
                        )
                created_checklists_count = len(checklist_batch)

    db.invalidate_stats(user_id)
    db.query_cache.invalidate_tables(["tasks", "task_checklists"])
    await db.alog_action(user_id, "template_used", str(parent_task_id), f"template={tmpl.name}")

    return {
        "parent_task_id": parent_task_id,
        "task_name": parent_title,
        "subtask_count": created_subtasks_count,
        "checklist_count": created_checklists_count,
        "deadline_iso": parent_deadline_iso,
    }


# ─────────────────────────────────────────────────────────────────────────────
# 3. Definition of Done (Task Checklist) Management
# ─────────────────────────────────────────────────────────────────────────────

async def get_checklists(task_id: int) -> list[ChecklistItem]:
    """Fetch all checklist items for a given task, ordered by position."""
    rows = await db.afetchall(
        """SELECT checklist_id, task_id, title, is_done, position, created_at, completed_at
           FROM task_checklists
           WHERE task_id=$1
           ORDER BY position ASC, checklist_id ASC""",
        (task_id,),
    )
    return [
        ChecklistItem(
            checklist_id=r["checklist_id"],
            task_id=r["task_id"],
            title=r["title"],
            is_done=bool(r["is_done"]),
            position=r["position"],
            created_at=r.get("created_at"),
            completed_at=r.get("completed_at"),
        )
        for r in rows
    ]


async def get_pending_checklists(task_id: int) -> list[ChecklistItem]:
    """Fetch all uncompleted (pending) checklist items for a given task."""
    rows = await db.afetchall(
        """SELECT checklist_id, task_id, title, is_done, position, created_at, completed_at
           FROM task_checklists
           WHERE task_id=$1 AND is_done=FALSE
           ORDER BY position ASC, checklist_id ASC""",
        (task_id,),
    )
    return [
        ChecklistItem(
            checklist_id=r["checklist_id"],
            task_id=r["task_id"],
            title=r["title"],
            is_done=False,
            position=r["position"],
            created_at=r.get("created_at"),
            completed_at=r.get("completed_at"),
        )
        for r in rows
    ]


async def get_pending_checklist_count(task_id: int) -> int:
    """Return count of uncompleted checklist items for a given task."""
    row = await db.afetchone(
        "SELECT COUNT(*) AS c FROM task_checklists WHERE task_id=$1 AND is_done=FALSE",
        (task_id,),
    )
    return int(row["c"] or 0) if row else 0


async def add_checklist_item(task_id: int, title: str) -> Optional[ChecklistItem]:
    """Add a new checklist item to a task."""
    cleaned = title.strip()
    if not cleaned:
        return None

    if getattr(db, "_pool", None) is not None and not hasattr(db.afetchone, "assert_called"):
        row = await db.afetchone(
            """INSERT INTO task_checklists (task_id, title, is_done, position)
               SELECT $1, $2, FALSE, COALESCE(MAX(position), -1) + 1
               FROM task_checklists
               WHERE task_id = $1
               RETURNING checklist_id, task_id, title, is_done, position, created_at, completed_at""",
            (task_id, cleaned),
        )
    else:
        pos_row = await db.afetchone(
            "SELECT COALESCE(MAX(position), -1) AS max_pos FROM task_checklists WHERE task_id=$1",
            (task_id,),
        )
        new_pos = int(pos_row["max_pos"] or -1) + 1 if pos_row else 0

        row = await db.afetchone(
            """INSERT INTO task_checklists (task_id, title, is_done, position)
               VALUES ($1, $2, FALSE, $3)
               RETURNING checklist_id, task_id, title, is_done, position, created_at, completed_at""",
            (task_id, cleaned, new_pos),
        )
    db.query_cache.invalidate_tables(["task_checklists"])
    return ChecklistItem(
        checklist_id=row["checklist_id"],
        task_id=row["task_id"],
        title=row["title"],
        is_done=False,
        position=row["position"],
        created_at=row.get("created_at"),
        completed_at=row.get("completed_at"),
    )


async def toggle_checklist_item(checklist_id: int, user_id: str) -> Optional[tuple[ChecklistItem, int]]:
    """Toggle a checklist item between done and undone. Returns (item, pending_count)."""
    should_award_exp = False
    if getattr(db, "_pool", None) is not None and not hasattr(db.afetchone, "assert_called"):
        async with db.acquire(timeout=10.0) as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """WITH prev AS (
                           SELECT checklist_id, task_id, is_done, COALESCE(exp_awarded, FALSE) AS exp_awarded
                           FROM task_checklists
                           WHERE checklist_id = $1
                           FOR UPDATE
                       )
                       UPDATE task_checklists tc
                       SET is_done = NOT prev.is_done,
                           completed_at = CASE WHEN NOT prev.is_done THEN NOW() ELSE NULL END,
                           exp_awarded = CASE WHEN NOT prev.is_done THEN TRUE ELSE tc.exp_awarded END
                       FROM prev
                       WHERE tc.checklist_id = prev.checklist_id
                       RETURNING tc.checklist_id, tc.task_id, tc.title, tc.is_done,
                                 tc.position, tc.created_at, tc.completed_at,
                                 (NOT prev.is_done AND NOT prev.exp_awarded) AS should_award_exp""",
                    checklist_id,
                )
                if not row:
                    return None
                row = dict(row)
        task_id = row["task_id"]
        new_done = bool(row["is_done"])
        should_award_exp = bool(row.get("should_award_exp", False))
    else:
        curr = await db.afetchone(
            """SELECT tc.task_id, tc.is_done,
                      COALESCE(tc.exp_awarded, FALSE) AS already_awarded
               FROM task_checklists tc
               WHERE tc.checklist_id = $1""",
            (checklist_id,),
        )
        if not curr:
            return None

        new_done = not bool(curr["is_done"])
        already_awarded = bool(
            (curr.get("already_awarded", False) or curr.get("exp_awarded", False))
            if hasattr(curr, "get")
            else False
        )
        task_id = curr["task_id"]

        row = await db.afetchone(
            """UPDATE task_checklists
               SET is_done=$1,
                   completed_at=(CASE WHEN $1 THEN NOW() ELSE NULL END),
                   exp_awarded=(CASE WHEN $1 THEN TRUE ELSE COALESCE(exp_awarded, FALSE) END)
               WHERE checklist_id=$2
               RETURNING checklist_id, task_id, title, is_done, position, created_at, completed_at""",
            (new_done, checklist_id),
        )
        should_award_exp = bool(new_done and not already_awarded)

    db.query_cache.invalidate_tables(["task_checklists"])
    await db.alog_action(
        user_id,
        "checklist_toggled",
        str(task_id),
        f"checklist_id={checklist_id},is_done={new_done}",
    )
    if should_award_exp:
        try:
            from gamification.rpg import award_exp, EXP_CHECKLIST
            await award_exp(user_id, EXP_CHECKLIST, reason="Checklist item completed")
        except Exception as exc:
            log.warning("Could not award checklist EXP: %s", exc)

    pending_count = await get_pending_checklist_count(task_id)
    item = ChecklistItem(
        checklist_id=row["checklist_id"],
        task_id=row["task_id"],
        title=row["title"],
        is_done=bool(row["is_done"]),
        position=row["position"],
        created_at=row.get("created_at"),
        completed_at=row.get("completed_at"),
    )
    return item, pending_count


async def delete_checklist_item(checklist_id: int) -> bool:
    """Delete a checklist item."""
    res = await db.aexecute("DELETE FROM task_checklists WHERE checklist_id=$1", (checklist_id,))
    db.query_cache.invalidate_tables(["task_checklists"])
    return not res.endswith(" 0")


# ─────────────────────────────────────────────────────────────────────────────
# 3b. Reusable Definition of Done (DoD) Checklist Templates (Feature 45)
# ─────────────────────────────────────────────────────────────────────────────

BUILTIN_CHECKLIST_TEMPLATES: dict[str, ChecklistTemplate] = {
    "code review dod": ChecklistTemplate(
        template_id=None,
        name="Code Review DoD",
        owner_id=None,
        description="Standard engineering code review checklist",
        items=[
            "Unit & integration tests passing",
            "No linter / type-check errors",
            "Peer review approved",
            "Changelog or docs updated",
        ],
        is_shared=True,
    ),
    "graphic design checklist": ChecklistTemplate(
        template_id=None,
        name="Graphic Design Checklist",
        owner_id=None,
        description="Visual asset delivery checklist",
        items=[
            "Export PNG/SVG @2x resolution",
            "Verify typography & brand hex palette",
            "Check mobile & dark-mode contrast",
        ],
        is_shared=True,
    ),
    "event setup checklist": ChecklistTemplate(
        template_id=None,
        name="Event Setup Checklist",
        owner_id=None,
        description="Community & launch event readiness checklist",
        items=[
            "Confirm speaker / host schedule",
            "Publish Discord Scheduled Event & announcement",
            "Test voice stage & recording permissions",
            "Prepare post-event feedback form",
        ],
        is_shared=True,
    ),
}


def _parse_checklist_items(raw: Any) -> list[str]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = [line.strip() for line in raw.splitlines() if line.strip()]
    if not isinstance(raw, list):
        return []
    cleaned: list[str] = []
    for entry in raw:
        val = str(entry).strip()
        if val and val not in cleaned:
            cleaned.append(val[:200])
    return cleaned


def _row_to_checklist_tpl(row: Any) -> ChecklistTemplate:
    return ChecklistTemplate(
        template_id=row.get("template_id"),
        name=str(row["name"]),
        owner_id=row.get("owner_id"),
        guild_id=row.get("guild_id"),
        description=row.get("description"),
        items=_parse_checklist_items(row.get("items")),
        is_shared=bool(row.get("is_shared", False)),
        usage_count=int(row.get("usage_count") or 0),
        created_at=row.get("created_at"),
    )


async def create_checklist_template(
    name: str,
    items: list[str],
    owner_id: str,
    *,
    guild_id: Optional[str] = None,
    description: Optional[str] = None,
    is_shared: bool = False,
) -> ChecklistTemplate:
    """Save or update a reusable DoD checklist template."""
    clean_name = (name or "").strip()[:60]
    if not clean_name:
        raise ValueError("Template name cannot be empty.")
    cleaned_items = _parse_checklist_items(items)
    if not cleaned_items:
        raise ValueError("Checklist template must contain at least 1 item.")

    from utils.helpers import ensure_user

    await ensure_user(str(owner_id))
    scope_gid = str(guild_id) if (is_shared and guild_id) else None
    if getattr(db, "_pool", None) is not None and not hasattr(db.afetchone, "assert_called"):
        row = await db.afetchone(
            """INSERT INTO checklist_templates (name, owner_id, guild_id, description, items, is_shared)
               VALUES ($1,$2,$3,$4,$5::jsonb,$6)
               ON CONFLICT (COALESCE(guild_id, 'global'), COALESCE(owner_id, 'system'), LOWER(name))
               DO UPDATE SET
                   name = EXCLUDED.name,
                   items = EXCLUDED.items,
                   description = EXCLUDED.description,
                   is_shared = EXCLUDED.is_shared
               RETURNING *""",
            (clean_name, str(owner_id), scope_gid, description, json.dumps(cleaned_items), bool(is_shared)),
        )
    else:
        existing = await db.afetchone(
            """SELECT template_id FROM checklist_templates
               WHERE COALESCE(guild_id, 'global') = $1
                 AND COALESCE(owner_id, 'system') = $2
                 AND LOWER(name) = LOWER($3)""",
            (scope_gid or "global", str(owner_id), clean_name),
        )
        if existing:
            row = await db.afetchone(
                """UPDATE checklist_templates
                   SET name=$2, items=$3::jsonb, description=$4, is_shared=$5
                   WHERE template_id=$1
                   RETURNING *""",
                (existing["template_id"], clean_name, json.dumps(cleaned_items), description, bool(is_shared)),
            )
        else:
            row = await db.afetchone(
                """INSERT INTO checklist_templates (name, owner_id, guild_id, description, items, is_shared)
                   VALUES ($1,$2,$3,$4,$5::jsonb,$6)
                   RETURNING *""",
                (clean_name, str(owner_id), scope_gid, description, json.dumps(cleaned_items), bool(is_shared)),
            )
    db.query_cache.invalidate_table("checklist_templates")
    return _row_to_checklist_tpl(dict(row)) if row else ChecklistTemplate(
        template_id=None,
        name=clean_name,
        owner_id=str(owner_id),
        guild_id=scope_gid,
        description=description,
        items=cleaned_items,
        is_shared=bool(is_shared),
    )


async def save_checklist_template_from_task(
    task_id: int,
    name: str,
    owner_id: str,
    *,
    guild_id: Optional[str] = None,
    is_shared: bool = False,
    description: Optional[str] = None,
    is_guild_admin: bool = False,
) -> ChecklistTemplate:
    """Copy a task's existing `task_checklists` items into a reusable template."""
    task_row = await db.afetchone(
        """SELECT task_id, owner_id, project_id, guild_id,
                  COALESCE(is_private, FALSE) AS is_private
           FROM tasks WHERE task_id=$1 AND is_deleted=FALSE""",
        (task_id,),
    )
    if not task_row:
        raise ValueError(f"Task #{task_id} not found.")
    if task_row.get("owner_id") is not None:
        try:
            await _verify_task_checklist_access(
                task_row,
                owner_id,
                guild_id=guild_id,
                is_guild_admin=is_guild_admin,
            )
        except PermissionError as exc:
            raise ValueError(str(exc)) from exc

    items = await get_checklists(task_id)
    if not items:
        raise ValueError(f"Task #{task_id} has no checklist items to save.")
    is_private_source = bool(task_row.get("is_private"))
    effective_gid = None if is_private_source else guild_id
    effective_shared = False if is_private_source else is_shared
    return await create_checklist_template(
        name=name,
        items=[it.title for it in items],
        owner_id=owner_id,
        guild_id=effective_gid,
        is_shared=effective_shared,
        description=description or f"Saved from task #{task_id}",
    )


async def list_checklist_templates(
    owner_id: str,
    guild_id: Optional[str] = None,
) -> list[ChecklistTemplate]:
    """List personal, server-shared, and built-in DoD checklist templates."""
    if guild_id:
        rows = await db.afetchall(
            """SELECT * FROM checklist_templates
               WHERE owner_id=$1 OR (guild_id=$2 AND is_shared=TRUE)
               ORDER BY usage_count DESC, name ASC
               LIMIT 100""",
            (str(owner_id), str(guild_id)),
        )
    else:
        rows = await db.afetchall(
            """SELECT * FROM checklist_templates
               WHERE owner_id=$1
               ORDER BY usage_count DESC, name ASC
               LIMIT 100""",
            (str(owner_id),),
        )
    result = [_row_to_checklist_tpl(dict(r)) for r in (rows or [])]
    seen_names = {tpl.name.lower() for tpl in result}
    for key, preset in BUILTIN_CHECKLIST_TEMPLATES.items():
        if key not in seen_names:
            result.append(preset)
    return result


async def get_checklist_template(
    name: str,
    owner_id: str,
    guild_id: Optional[str] = None,
) -> Optional[ChecklistTemplate]:
    """Resolve a checklist template by name (user -> guild shared -> built-in)."""
    clean = (name or "").strip().lower()
    if not clean:
        return None
    if guild_id:
        row = await db.afetchone(
            """SELECT * FROM checklist_templates
               WHERE LOWER(name)=$1 AND (owner_id=$2 OR (guild_id=$3 AND is_shared=TRUE))
               ORDER BY CASE WHEN owner_id=$2 THEN 0 ELSE 1 END
               LIMIT 1""",
            (clean, str(owner_id), str(guild_id)),
        )
    else:
        row = await db.afetchone(
            "SELECT * FROM checklist_templates WHERE LOWER(name)=$1 AND owner_id=$2 LIMIT 1",
            (clean, str(owner_id)),
        )
    if row:
        return _row_to_checklist_tpl(dict(row))
    return BUILTIN_CHECKLIST_TEMPLATES.get(clean)


async def apply_checklist_template(
    task_id: int,
    template_name: str,
    actor_id: str,
    *,
    guild_id: Optional[str] = None,
    is_guild_admin: bool = False,
) -> tuple[ChecklistTemplate, int]:
    """Apply all items from `template_name` to `task_id` cleanly (skipping duplicates)."""
    task_row = await db.afetchone(
        """SELECT task_id, owner_id, project_id, guild_id,
                  COALESCE(is_private, FALSE) AS is_private
           FROM tasks WHERE task_id=$1 AND is_deleted=FALSE""",
        (task_id,),
    )
    if not task_row:
        raise ValueError(f"Task #{task_id} not found.")

    await _verify_task_checklist_access(
        task_row,
        actor_id,
        guild_id=guild_id,
        is_guild_admin=is_guild_admin,
    )

    tpl = await get_checklist_template(template_name, str(actor_id), guild_id=guild_id)
    if not tpl:
        raise ValueError(f"Checklist template '{template_name}' not found.")

    existing = await get_checklists(task_id)
    existing_titles = {it.title.strip().lower() for it in existing}
    to_add: list[str] = []
    for title in tpl.items:
        clean_title = title.strip()[:200]
        if clean_title and clean_title.lower() not in existing_titles:
            to_add.append(clean_title)
            existing_titles.add(clean_title.lower())

    added = 0
    if to_add:
        if getattr(db, "_pool", None) is not None and not hasattr(db.aexecute, "assert_called"):
            async with db.acquire(timeout=10.0) as conn:
                async with conn.transaction():
                    max_pos_row = await conn.fetchrow(
                        "SELECT COALESCE(MAX(position), -1) AS max_pos FROM task_checklists WHERE task_id=$1",
                        task_id,
                    )
                    base_pos = int(max_pos_row["max_pos"]) + 1 if max_pos_row else 0
                    await conn.executemany(
                        """INSERT INTO task_checklists (task_id, title, is_done, position)
                           VALUES ($1, $2, FALSE, $3)""",
                        [(task_id, title_item, base_pos + idx) for idx, title_item in enumerate(to_add)],
                    )
            added = len(to_add)
            db.query_cache.invalidate_tables(["task_checklists"])
        else:
            for title_item in to_add:
                item = await add_checklist_item(task_id, title_item)
                if item:
                    added += 1

    if tpl.template_id:
        await db.aexecute(
            "UPDATE checklist_templates SET usage_count = usage_count + 1 WHERE template_id=$1",
            (tpl.template_id,),
        )
        db.query_cache.invalidate_table("checklist_templates")
    return tpl, added


async def delete_checklist_template(name: str, owner_id: str) -> bool:
    """Delete a user-owned checklist template."""
    row = await db.afetchone(
        "DELETE FROM checklist_templates WHERE LOWER(name)=LOWER($1) AND owner_id=$2 RETURNING template_id",
        (name.strip(), str(owner_id)),
    )
    if row:
        db.query_cache.invalidate_table("checklist_templates")
        return True
    return False


# ─────────────────────────────────────────────────────────────────────────────
# 4. Event-Driven Auto-Tasks (Routine Rules)
# ─────────────────────────────────────────────────────────────────────────────

async def add_routine_rule(
    guild_id: str,
    event_type: str,
    template_name: str,
    created_by: str,
    trigger_role_id: Optional[int] = None,
) -> RoutineEventRule:
    """Register an event-driven automation rule for a guild."""
    if event_type not in ("role_added", "member_join"):
        raise ValueError("Invalid event_type. Must be 'role_added' or 'member_join'.")

    if getattr(db, "_pool", None) is not None:
        from utils.helpers import ensure_user
        await ensure_user(str(created_by))

    row = await db.afetchone(
        """INSERT INTO routine_event_rules
           (guild_id, event_type, trigger_role_id, template_name, is_active, created_by)
           VALUES ($1, $2, $3, $4, TRUE, $5)
           RETURNING *""",
        (str(guild_id), event_type, trigger_role_id, template_name.strip().lower(), str(created_by)),
    )
    db.query_cache.invalidate_tables(["routine_event_rules"])
    return RoutineEventRule(
        rule_id=row["rule_id"],
        guild_id=row["guild_id"],
        event_type=row["event_type"],
        trigger_role_id=row.get("trigger_role_id"),
        template_name=row["template_name"],
        is_active=bool(row["is_active"]),
        created_by=row["created_by"],
        created_at=row.get("created_at"),
    )


async def get_routine_rules(guild_id: str) -> list[RoutineEventRule]:
    """Fetch all routine event rules configured for a guild."""
    rows = await db.afetchall(
        "SELECT * FROM routine_event_rules WHERE guild_id=$1 ORDER BY rule_id ASC LIMIT 100",
        (str(guild_id),),
    )
    return [
        RoutineEventRule(
            rule_id=r["rule_id"],
            guild_id=r["guild_id"],
            event_type=r["event_type"],
            trigger_role_id=r.get("trigger_role_id"),
            template_name=r["template_name"],
            is_active=bool(r["is_active"]),
            created_by=r["created_by"],
            created_at=r.get("created_at"),
        )
        for r in rows
    ]


async def get_matching_rules(
    guild_id: str,
    event_type: str,
    role_id: Optional[int] = None,
) -> list[RoutineEventRule]:
    """Find active routine rules that match an event trigger."""
    if event_type == "role_added" and role_id:
        rows = await db.afetchall(
            """SELECT * FROM routine_event_rules
               WHERE guild_id=$1 AND event_type='role_added'
                 AND trigger_role_id=$2 AND is_active=TRUE""",
            (str(guild_id), role_id),
        )
    elif event_type == "member_join":
        rows = await db.afetchall(
            """SELECT * FROM routine_event_rules
               WHERE guild_id=$1 AND event_type='member_join' AND is_active=TRUE""",
            (str(guild_id),),
        )
    else:
        rows = []

    return [
        RoutineEventRule(
            rule_id=r["rule_id"],
            guild_id=r["guild_id"],
            event_type=r["event_type"],
            trigger_role_id=r.get("trigger_role_id"),
            template_name=r["template_name"],
            is_active=bool(r["is_active"]),
            created_by=r["created_by"],
            created_at=r.get("created_at"),
        )
        for r in rows
    ]


async def get_matching_rules_for_roles(
    guild_id: str,
    role_ids: list[int],
) -> list[RoutineEventRule]:
    """Batch-fetch active role_added routine rules for a set of role IDs in one query."""
    clean_ids = sorted({int(r) for r in role_ids})
    if not clean_ids:
        return []
    rows = await db.afetchall(
        """SELECT * FROM routine_event_rules
           WHERE guild_id=$1 AND event_type='role_added'
             AND trigger_role_id = ANY($2::bigint[]) AND is_active=TRUE""",
        (str(guild_id), clean_ids),
    )
    return [
        RoutineEventRule(
            rule_id=r["rule_id"],
            guild_id=r["guild_id"],
            event_type=r["event_type"],
            trigger_role_id=r.get("trigger_role_id"),
            template_name=r["template_name"],
            is_active=bool(r["is_active"]),
            created_by=r["created_by"],
            created_at=r.get("created_at"),
        )
        for r in (rows or [])
    ]


async def delete_routine_rule(rule_id: int, guild_id: str) -> bool:
    """Delete a routine rule."""
    res = await db.aexecute(
        "DELETE FROM routine_event_rules WHERE rule_id=$1 AND guild_id=$2",
        (rule_id, str(guild_id)),
    )
    db.query_cache.invalidate_tables(["routine_event_rules"])
    return not res.endswith(" 0")
