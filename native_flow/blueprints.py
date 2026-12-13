"""
native_flow/blueprints.py — Built-In Workflow Blueprint Library (12 Templates),
Portable .flow.json Import/Export & Deterministic NL-to-DAG Synthesizer (0% LLM)
(Gen 6.0 Features 87, 98 & 24/7 Autopilot Packs).
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any, Optional

from native_flow.models import CapabilityManifest, EdgeDef, NodeDef, WorkflowDef
from native_flow.validator import validate_workflow


@dataclass(frozen=True)
class FlowBlueprint:
    key: str
    emoji: str
    name: str
    category: str           # autopilot | triage | agile | ops | governance
    description_en: str
    description_th: str
    is_autopilot: bool
    priority_tier: int
    business_hours_only: bool
    nodes: tuple[dict[str, Any], ...]
    edges: tuple[dict[str, Any], ...]


# ── 12 Built-In Zero-Third-Party Workflow Blueprints (including 5 Autopilot Packs) ──

BUILT_IN_BLUEPRINTS: tuple[FlowBlueprint, ...] = (
    # 1. Autopilot Pack: SLA Guardian
    FlowBlueprint(
        key="autopilot_sla_guardian",
        emoji="🛡️",
        name="SLA Guardian & Hungarian Auto-Reassign",
        category="autopilot",
        description_en="24/7 SLA Breach -> Lead Approval Gate -> Hungarian Optimal Reassignment & Alert.",
        description_th="เฝ้า SLA 24/7 -> หากละเมิด SLA ส่งขออนุมัติ Lead -> กระจายงานอัตโนมัติด้วย Hungarian Solver",
        is_autopilot=True,
        priority_tier=0,
        business_hours_only=False,
        nodes=(
            {"id": "trig", "kind": "trigger_event", "name": "SLA Breach", "config": {"event": "sla.breach"}},
            {"id": "chk", "kind": "if", "name": "High Priority?", "config": {"field": "priority", "op": "gte", "value": 5}},
            {"id": "gate", "kind": "approval", "name": "Lead Approval", "config": {"prompt": "SLA Breach on Task #{{ $json.task_id }} — approve auto-reassign?", "timeout_hours": 4}},
            {"id": "hung", "kind": "math_hungarian", "name": "Hungarian Assign", "config": {}},
            {"id": "notify", "kind": "action_discord", "name": "Notify Owner", "config": {"op": "send_dm", "title": "SLA Escalated", "message": "Task #{{ $json.task_id }} reassigned."}},
        ),
        edges=(
            {"source": "trig", "target": "chk", "source_port": "main"},
            {"source": "chk", "target": "gate", "source_port": "true"},
            {"source": "gate", "target": "hung", "source_port": "approved"},
            {"source": "hung", "target": "notify", "source_port": "main"},
        ),
    ),
    # 2. Autopilot Pack: Stale Task Self-Cleaner
    FlowBlueprint(
        key="autopilot_stale_harvester",
        emoji="🧹",
        name="Stale Task Harvester (14d -> Ping -> 48h Triage)",
        category="autopilot",
        description_en="Daily Cron -> Ping owners of stale >14d tasks -> Wait 48h -> Flag for Inbox triage.",
        description_th="Cron รายวัน -> เตือนเจ้าของงานที่นิ่งเกิน 14 วัน -> รอ 48 ชม. -> ติดแท็กคัดแยกใน Inbox",
        is_autopilot=True,
        priority_tier=2,
        business_hours_only=True,
        nodes=(
            {"id": "cron", "kind": "trigger_cron", "name": "Daily 09:00", "config": {"cron": "0 9 * * 1-5"}},
            {"id": "flt", "kind": "filter", "name": "Stale > 14d", "config": {"field": "stale_days", "op": "gte", "value": 14}},
            {"id": "ping", "kind": "action_discord", "name": "Ping Owner DM", "config": {"op": "send_dm", "title": "Stale Task Check", "message": "Task #{{ $json.task_id }} has had no updates for 14+ days."}},
            {"id": "wait48", "kind": "wait", "name": "Wait 48h", "config": {"hours": 48}},
            {"id": "flag", "kind": "action_task", "name": "Mark Priority Review", "config": {"op": "update", "priority": 0}},
        ),
        edges=(
            {"source": "cron", "target": "flt", "source_port": "main"},
            {"source": "flt", "target": "ping", "source_port": "main"},
            {"source": "ping", "target": "wait48", "source_port": "main"},
            {"source": "wait48", "target": "flag", "source_port": "main"},
        ),
    ),
    # 3. Autopilot Pack: Sprint Auto-Rollover & Digest
    FlowBlueprint(
        key="autopilot_sprint_rollover",
        emoji="🏃",
        name="Sprint Close -> Rollover -> Changelog & Velocity",
        category="autopilot",
        description_en="On Sprint Closed -> Aggregate incomplete tasks -> Emit release signal -> Render Velocity Chart.",
        description_th="เมื่อปิด Sprint -> สรุปงานค้างโอนรอบถัดไป -> ยิงสัญญาณ Release -> เรนเดอร์กราฟ Velocity",
        is_autopilot=True,
        priority_tier=1,
        business_hours_only=False,
        nodes=(
            {"id": "trig", "kind": "trigger_event", "name": "Sprint Closed", "config": {"event": "sprint.closed"}},
            {"id": "agg", "kind": "aggregate", "name": "Count Rollover", "config": {"op": "count", "field": "task_id"}},
            {"id": "chart", "kind": "action_chart", "name": "Velocity PNG", "config": {"chart_type": "velocity"}},
            {"id": "sig", "kind": "emit_signal", "name": "Emit Release Ready", "config": {"topic": "release.ready"}},
        ),
        edges=(
            {"source": "trig", "target": "agg", "source_port": "main"},
            {"source": "agg", "target": "chart", "source_port": "main"},
            {"source": "chart", "target": "sig", "source_port": "main"},
        ),
    ),
    # 4. Autopilot Pack: New Member Zero-Touch Onboarding
    FlowBlueprint(
        key="autopilot_onboarding",
        emoji="👋",
        name="New Member Onboarding -> Starter Tasks -> 3d Check-In",
        category="autopilot",
        description_en="Member Joins -> Onboarding DM -> Create Starter Task -> Wait 3 days -> Check-In DM.",
        description_th="สมาชิกใหม่เข้าเซิร์ฟเวอร์ -> ส่งคู่มือ DM -> สร้างงานเริ่มต้น -> รอ 3 วัน -> ทักเช็กอินอัตโนมัติ",
        is_autopilot=True,
        priority_tier=1,
        business_hours_only=False,
        nodes=(
            {"id": "join", "kind": "trigger_discord", "name": "Member Join", "config": {"event": "member_join"}},
            {"id": "welcome", "kind": "action_discord", "name": "Onboarding DM", "config": {"op": "send_dm", "title": "Welcome aboard!", "message": "Check /doc list for your onboarding handbook."}},
            {"id": "starter", "kind": "action_task", "name": "Starter Task", "config": {"op": "create", "title": "Complete Onboarding Checklist", "priority": 3, "tags": "onboarding"}},
            {"id": "wait3d", "kind": "wait", "name": "Wait 3 Days", "config": {"days": 3}},
            {"id": "checkin", "kind": "action_discord", "name": "3-Day Check-In", "config": {"op": "send_dm", "title": "How is week 1 going?", "message": "Need help with anything? Use /my to view your tasks."}},
        ),
        edges=(
            {"source": "join", "target": "welcome", "source_port": "main"},
            {"source": "welcome", "target": "starter", "source_port": "main"},
            {"source": "starter", "target": "wait3d", "source_port": "main"},
            {"source": "wait3d", "target": "checkin", "source_port": "main"},
        ),
    ),
    # 5. Autopilot Pack: 24/7 Ops Health Watchdog
    FlowBlueprint(
        key="autopilot_ops_watchdog",
        emoji="🩺",
        name="24/7 Ops Self-Health & Telemetry Watchdog",
        category="autopilot",
        description_en="Every 6 hours -> Record static health heartbeat -> Emit ops.health signal.",
        description_th="ตรวจสุขภาพระบบอัตโนมัติทุก 6 ชม. -> อัปเดต Heartbeat -> ยิงสัญญาณ ops.health",
        is_autopilot=True,
        priority_tier=2,
        business_hours_only=False,
        nodes=(
            {"id": "cron", "kind": "trigger_cron", "name": "Every 6 Hours", "config": {"cron": "0 */6 * * *"}},
            {"id": "beat", "kind": "static_data", "name": "Increment Heartbeat", "config": {"op": "increment", "key": "watchdog_ticks", "delta": 1}},
            {"id": "sig", "kind": "emit_signal", "name": "Emit Health Signal", "config": {"topic": "ops.health"}},
        ),
        edges=(
            {"source": "cron", "target": "beat", "source_port": "main"},
            {"source": "beat", "target": "sig", "source_port": "main"},
        ),
    ),
    # 6. Auto-Bug Triage & Hungarian Assignment
    FlowBlueprint(
        key="auto_bug_triage",
        emoji="🐛",
        name="Auto-Bug Triage & Hungarian Load-Balanced Assign",
        category="triage",
        description_en="Task Created -> Filter #bug -> WSJF Score -> Hungarian Assign -> Apply BugFix DoD.",
        description_th="เมื่อสร้างงาน -> กรองแท็ก #bug -> คำนวณ WSJF -> จัดสรรคนด้วย Hungarian -> ใส่เช็กลิสต์ BugFix",
        is_autopilot=False,
        priority_tier=1,
        business_hours_only=False,
        nodes=(
            {"id": "trig", "kind": "trigger_event", "name": "Task Created", "config": {"event": "task.created"}},
            {"id": "flt", "kind": "filter", "name": "Is Bug?", "config": {"field": "tags", "op": "contains", "value": "bug"}},
            {"id": "wsjf", "kind": "math_wsjf", "name": "Score WSJF", "config": {}},
            {"id": "hung", "kind": "math_hungarian", "name": "Balanced Assign", "config": {}},
            {"id": "dod", "kind": "action_task", "name": "Apply BugFix DoD", "config": {"op": "apply_dod", "template": "BugFix"}},
        ),
        edges=(
            {"source": "trig", "target": "flt", "source_port": "main"},
            {"source": "flt", "target": "wsjf", "source_port": "main"},
            {"source": "wsjf", "target": "hung", "source_port": "main"},
            {"source": "hung", "target": "dod", "source_port": "main"},
        ),
    ),
    # 7. Critical Incident P7 Escalation Pipeline
    FlowBlueprint(
        key="critical_incident_escalation",
        emoji="🚨",
        name="Critical P7 Incident Debounced Escalation",
        category="ops",
        description_en="Task Created -> Priority == 7 -> Debounce 30s -> Notify DM -> Emit incident.p7 signal.",
        description_th="งานระดับ P7 -> Debounce 30 วิ -> แจ้งเตือนด่วน DM -> กระจายสัญญาณ incident.p7",
        is_autopilot=False,
        priority_tier=0,
        business_hours_only=False,
        nodes=(
            {"id": "trig", "kind": "trigger_event", "name": "Task Created", "config": {"event": "task.created"}},
            {"id": "chk", "kind": "if", "name": "Priority == 7", "config": {"field": "priority", "op": "gte", "value": 7}},
            {"id": "deb", "kind": "debounce", "name": "Debounce 30s", "config": {"window_sec": 30}},
            {"id": "dm", "kind": "action_discord", "name": "Alert Lead DM", "config": {"op": "send_dm", "title": "P7 Incident!", "message": "Urgent task: {{ $json.task }}"}},
            {"id": "sig", "kind": "emit_signal", "name": "Emit P7 Signal", "config": {"topic": "incident.p7"}},
        ),
        edges=(
            {"source": "trig", "target": "chk", "source_port": "main"},
            {"source": "chk", "target": "deb", "source_port": "true"},
            {"source": "deb", "target": "dm", "source_port": "main"},
            {"source": "dm", "target": "sig", "source_port": "main"},
        ),
    ),
    # 8. Quorum 2-of-3 Release Approval Gate
    FlowBlueprint(
        key="quorum_release_gate",
        emoji="🔐",
        name="Quorum 2-of-3 Release Approval Gate",
        category="governance",
        description_en="Signal release.ready -> Require 2-of-3 Lead Approvals -> Update Wiki & Emit release.shipped.",
        description_th="รับสัญญาณ release.ready -> ขอเสียงอนุมัติ Lead 2 ใน 3 คน -> อัปเดต Wiki & ยิงสัญญาณ release.shipped",
        is_autopilot=False,
        priority_tier=0,
        business_hours_only=False,
        nodes=(
            {"id": "sig_in", "kind": "trigger_signal", "name": "Listen release.ready", "config": {"topic": "release.ready"}},
            {"id": "quorum", "kind": "approval", "name": "2-of-3 Lead Gate", "config": {"prompt": "Approve production release?", "quorum_n": 2, "timeout_hours": 12}},
            {"id": "wiki", "kind": "action_knowledge", "name": "Log Release Doc", "config": {"op": "append_doc"}},
            {"id": "sig_out", "kind": "emit_signal", "name": "Emit release.shipped", "config": {"topic": "release.shipped"}},
        ),
        edges=(
            {"source": "sig_in", "target": "quorum", "source_port": "main"},
            {"source": "quorum", "target": "wiki", "source_port": "approved"},
            {"source": "wiki", "target": "sig_out", "source_port": "main"},
        ),
    ),
    # 9. Regex Chat-to-Task Harvester
    FlowBlueprint(
        key="regex_chat_harvester",
        emoji="💬",
        name="Regex Chat-to-Task Harvester",
        category="triage",
        description_en="Discord message matching 'TODO:' -> Extract title via Regex -> Create Task automatically.",
        description_th="จับข้อความแชทที่มีคำว่า 'TODO:' -> สกัดหัวข้องานด้วย Regex -> สร้าง Task อัตโนมัติ",
        is_autopilot=False,
        priority_tier=1,
        business_hours_only=False,
        nodes=(
            {"id": "msg", "kind": "trigger_discord", "name": "Message Regex", "config": {"event": "message_create", "regex": "(?i)^TODO:\\s*(.+)"}},
            {"id": "rx", "kind": "utility", "name": "Extract Title", "config": {"op": "regex_extract", "field": "content", "pattern": "(?i)^TODO:\\s*(?P<title>.+)", "out_field": "parsed"}},
            {"id": "create", "kind": "action_task", "name": "Create Task", "config": {"op": "create", "title": "{{ $json.parsed.title }}", "priority": 3, "tags": "chat-capture"}},
        ),
        edges=(
            {"source": "msg", "target": "rx", "source_port": "main"},
            {"source": "rx", "target": "create", "source_port": "main"},
        ),
    ),
    # 10. Saga Safe Task Provisioning
    FlowBlueprint(
        key="saga_safe_provision",
        emoji="♻️",
        name="Saga Safe Provisioning with Compensating Rollback",
        category="governance",
        description_en="FSM state transition -> Create Task -> Apply DoD (rolls back cleanly if downstream fails).",
        description_th="เปลี่ยนสถานะ FSM -> สร้างงาน -> ใส่ DoD (ย้อนกลับอัตโนมัติแบบ Saga หากขั้นตอนปลายทางล้มเหลว)",
        is_autopilot=False,
        priority_tier=1,
        business_hours_only=False,
        nodes=(
            {"id": "trig", "kind": "trigger_manual", "name": "Manual / Panel", "config": {}},
            {"id": "fsm", "kind": "fsm_transition", "name": "FSM Provisioning", "config": {"state_key": "deploy_state", "initial": "idle", "to": "provisioning", "transitions": {"idle": ["provisioning"], "provisioning": ["live"]}}},
            {"id": "mk", "kind": "action_task", "name": "Create Deploy Task", "config": {"op": "create", "title": "Deploy {{ $json.service }}", "priority": 5}},
            {"id": "done", "kind": "fsm_transition", "name": "FSM Live", "config": {"state_key": "deploy_state", "to": "live", "transitions": {"provisioning": ["live"]}}},
        ),
        edges=(
            {"source": "trig", "target": "fsm", "source_port": "main"},
            {"source": "fsm", "target": "mk", "source_port": "main"},
            {"source": "mk", "target": "done", "source_port": "main"},
        ),
    ),
    # 11. Habit & Kudos Reward Booster
    FlowBlueprint(
        key="kudos_coin_booster",
        emoji="🪙",
        name="Peer Kudos -> Bonus Focus Coins & OKR Telemetry",
        category="agile",
        description_en="On Kudos Sent -> Rate-limit 5/min -> Award bonus Focus Coins -> Update Team OKR.",
        description_th="เมื่อส่ง Kudos ให้เพื่อน -> คุม Rate Limit -> แจก Focus Coins โบนัส -> อัปเดต OKR ทีม",
        is_autopilot=False,
        priority_tier=1,
        business_hours_only=False,
        nodes=(
            {"id": "trig", "kind": "trigger_event", "name": "Kudos Sent", "config": {"event": "kudos.sent"}},
            {"id": "rl", "kind": "rate_limit", "name": "Throttle 5/min", "config": {"capacity": 5, "refill_per_sec": 0.1}},
            {"id": "coin", "kind": "action_engagement", "name": "Award 20 Coins", "config": {"op": "award_coins", "amount": 20}},
            {"id": "okr", "kind": "action_okr", "name": "Sync Team OKR", "config": {"op": "update_kr"}},
        ),
        edges=(
            {"source": "trig", "target": "rl", "source_port": "main"},
            {"source": "rl", "target": "coin", "source_port": "main"},
            {"source": "coin", "target": "okr", "source_port": "main"},
        ),
    ),
    # 12. Weekly Markdown + CSV Executive Report
    FlowBlueprint(
        key="weekly_report_serializer",
        emoji="📑",
        name="Weekly Top-10 Priority Markdown Report",
        category="ops",
        description_en="Monday 08:30 Cron -> Sort by Priority -> Top 10 -> Serialize Markdown Table -> DM Summary.",
        description_th="ทุกเช้าวันจันทร์ 08:30 -> เรียงงานตาม Priority -> คัด Top 10 -> สร้างตาราง Markdown -> ส่งสรุป DM",
        is_autopilot=False,
        priority_tier=2,
        business_hours_only=True,
        nodes=(
            {"id": "cron", "kind": "trigger_cron", "name": "Mon 08:30", "config": {"cron": "30 8 * * 1"}},
            {"id": "top", "kind": "utility", "name": "Top 10 Priority", "config": {"op": "top_k", "by": "priority", "k": 10, "desc": True}},
            {"id": "md", "kind": "utility", "name": "Markdown Table", "config": {"op": "serialize_markdown", "columns": ["task_id", "task", "priority", "status"]}},
            {"id": "dm", "kind": "action_discord", "name": "Send Report DM", "config": {"op": "send_dm", "title": "Weekly Top-10 Tasks", "message": "{{ $json.markdown }}"}},
        ),
        edges=(
            {"source": "cron", "target": "top", "source_port": "main"},
            {"source": "top", "target": "md", "source_port": "main"},
            {"source": "md", "target": "dm", "source_port": "main"},
        ),
    ),
)

BLUEPRINT_BY_KEY: dict[str, FlowBlueprint] = {bp.key: bp for bp in BUILT_IN_BLUEPRINTS}


# ── Feature 87: Portable .flow.json Sanitized Export & Safe Remap Import ──────

def export_workflow_json(wf: WorkflowDef) -> str:
    """Export workflow as portable ``.flow.json``, stripping guild-specific channel/role/project IDs."""
    sanitized_nodes: list[dict[str, Any]] = []
    for n in wf.nodes:
        nd = n.to_dict()
        cfg = dict(nd.get("config") or {})
        for guild_key in ("channel_id", "role_id", "project_id", "guild_id"):
            if guild_key in cfg and cfg[guild_key]:
                cfg[guild_key] = f"__REMAP_{guild_key.upper()}__"
        nd["config"] = cfg
        sanitized_nodes.append(nd)

    payload = {
        "schema": "todobot.native_flow.v1",
        "name": wf.name,
        "description": wf.description,
        "priority_tier": wf.priority_tier,
        "business_hours_only": wf.business_hours_only,
        "nodes": sanitized_nodes,
        "edges": [e.to_dict() for e in wf.edges],
        "manifest": {
            "allow_dm": wf.manifest.allow_dm,
            "allow_role_mutations": wf.manifest.allow_role_mutations,
            "allow_sub_workflows": wf.manifest.allow_sub_workflows,
            "allow_economy_rewards": wf.manifest.allow_economy_rewards,
            "allowed_tables": wf.manifest.allowed_tables,
        },
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def parse_imported_flow_json(
    raw_json: str,
    *,
    guild_id: Optional[str],
    owner_id: str,
    channel_remap: Optional[str] = None,
    project_remap: Optional[int] = None,
    role_remap: Optional[str] = None,
    allow_role_mutations: bool = True,
) -> WorkflowDef:
    """Parse & remap a ``.flow.json`` export and validate it with Kahn + Tarjan before saving."""
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid .flow.json syntax: {exc}") from exc

    if not isinstance(data, dict) or not isinstance(data.get("nodes"), list):
        raise ValueError("Invalid .flow.json structure: missing 'nodes' list.")

    remaps = {
        "__REMAP_CHANNEL_ID__": str(channel_remap or ""),
        "__REMAP_ROLE_ID__": str(role_remap or ""),
        "__REMAP_PROJECT_ID__": project_remap,
        "__REMAP_GUILD_ID__": str(guild_id or ""),
    }
    nodes: list[NodeDef] = []
    for raw_n in data["nodes"]:
        nd = dict(raw_n)
        cfg = dict(nd.get("config") or {})
        for k, v in list(cfg.items()):
            if isinstance(v, str) and v in remaps:
                cfg[k] = remaps[v]
        nd["config"] = cfg
        nodes.append(NodeDef.from_dict(nd))

    edges = [EdgeDef.from_dict(e) for e in (data.get("edges") or [])]
    manifest = CapabilityManifest.from_dict(data.get("manifest"))
    if not allow_role_mutations:
        manifest.allow_role_mutations = False
        manifest.allowed_roles = []
        manifest.allow_economy_rewards = False
    wf = WorkflowDef(
        workflow_id=0,
        guild_id=guild_id,
        owner_id=owner_id,
        name=str(data.get("name") or "Imported Workflow")[:100],
        description=str(data.get("description") or "")[:300],
        status="draft",
        priority_tier=int(data.get("priority_tier") if data.get("priority_tier") is not None else 1),
        business_hours_only=bool(data.get("business_hours_only", False)),
        nodes=nodes,
        edges=edges,
        manifest=manifest,
    )
    report = validate_workflow(wf)
    if not report.valid:
        raise ValueError("Imported workflow failed DAG validation: " + "; ".join(report.errors))
    return wf


# ── Feature 98: Deterministic Natural-Language-to-DAG Synthesizer (0% LLM) ────

_ARROW_SPLIT_RE = re.compile(r"\s*(?:->|➔|=>|→)\s*")
_CHANNEL_REF_RE = re.compile(r"(?:<#(\d+)>|#([a-zA-Z0-9_-]+))")
_ROLE_REF_RE = re.compile(r"(?:<@&(\d+)>|@([a-zA-Z0-9_-]+))")
_PRIO_REF_RE = re.compile(r"\bp([0-7])\b", re.IGNORECASE)
_DURATION_RE = re.compile(r"(\d+)\s*(m|min|mins|นาที|h|hr|hrs|ชม\.?|ชั่วโมง|d|day|days|วัน)", re.IGNORECASE)
_CRON_INLINE_RE = re.compile(r"([0-9*/,-]+\s+[0-9*/,-]+\s+[0-9*/,-]+\s+[0-9*/,-]+\s+[0-9*/a-zA-Z,-]+)")


def synthesize_dag_from_text(
    text: str,
    *,
    guild_id: Optional[str] = None,
    owner_id: str = "system",
    name: Optional[str] = None,
) -> WorkflowDef:
    """
    Feature 98: Deterministic Thai + English NL-to-DAG Workflow Synthesizer (0% External LLM).

    Example:
      ``เมื่อ task:p7 -> ถ้า overdue > 2h -> แจ้ง #ops + รอ approve @Lead -> assign hungarian``
      ``when sprint closed -> if priority >= 5 -> wait 2h -> dm owner``
    """
    raw = (text or "").strip()
    if not raw:
        raise ValueError("Please describe your workflow stages separated by '->'.")

    stages = [s.strip() for s in _ARROW_SPLIT_RE.split(raw) if s.strip()]
    if len(stages) < 2:
        raise ValueError("Use '->' between trigger, conditions, and actions (e.g. 'when task:p7 -> notify #ops').")

    nodes: list[NodeDef] = []
    edges: list[EdgeDef] = []
    prev_ids: list[tuple[str, str]] = []  # (node_id, source_port)

    for idx, stage in enumerate(stages):
        sub_clauses = [c.strip() for c in re.split(r"\s*\+\s*", stage) if c.strip()]
        stage_out_ports: list[tuple[str, str]] = []

        for s_idx, clause in enumerate(sub_clauses):
            cl = clause.lower()
            nid = f"n{idx + 1}_{s_idx + 1}" if len(sub_clauses) > 1 else f"n{idx + 1}"

            if idx == 0 and s_idx == 0:
                # Trigger stage
                cron_m = _CRON_INLINE_RE.search(clause)
                if cron_m or "cron" in cl or "ทุกวัน" in cl or "daily" in cl:
                    cron_expr = cron_m.group(1) if cron_m else "0 9 * * *"
                    node = NodeDef(id=nid, kind="trigger_cron", name=f"Cron ({cron_expr})", config={"cron": cron_expr})
                elif "sprint" in cl and ("close" in cl or "ปิด" in cl):
                    node = NodeDef(id=nid, kind="trigger_event", name="Sprint Closed", config={"event": "sprint.closed"})
                elif "sla" in cl:
                    ev = "sla.breach" if ("breach" in cl or "100" in cl or "หลุด" in cl) else "sla.warning"
                    node = NodeDef(id=nid, kind="trigger_event", name=f"Trigger {ev}", config={"event": ev})
                elif "join" in cl or "เข้าเซิร์ฟ" in cl or "สมาชิกใหม่" in cl:
                    node = NodeDef(id=nid, kind="trigger_discord", name="Member Join", config={"event": "member_join"})
                elif "signal" in cl or "สัญญาณ" in cl:
                    topic = clause.split(":")[-1].strip() if ":" in clause else "custom.signal"
                    node = NodeDef(id=nid, kind="trigger_signal", name=f"Signal {topic}", config={"topic": topic})
                else:
                    ev = "task.completed" if ("done" in cl or "complete" in cl or "เสร็จ" in cl) else "task.created"
                    cfg: dict[str, Any] = {"event": ev}
                    pm = _PRIO_REF_RE.search(clause)
                    if pm:
                        cfg["min_priority"] = int(pm.group(1))
                    node = NodeDef(id=nid, kind="trigger_event", name=f"Trigger {ev}", config=cfg)
                nodes.append(node)
                stage_out_ports.append((nid, "main"))
                # Auto-insert priority filter if trigger specified task:p6 / p7
                pm_trig = _PRIO_REF_RE.search(clause)
                if pm_trig and node.kind == "trigger_event":
                    flt_id = f"{nid}_p"
                    nodes.append(NodeDef(
                        id=flt_id, kind="filter", name=f"Priority >= P{pm_trig.group(1)}",
                        config={"field": "priority", "op": "gte", "value": int(pm_trig.group(1))},
                    ))
                    edges.append(EdgeDef(source=nid, target=flt_id, source_port="main"))
                    stage_out_ports = [(flt_id, "main")]
                continue

            # Condition / Branch stage
            if cl.startswith(("if ", "ถ้า", "เมื่อ ")) or "overdue" in cl or "priority" in cl:
                cond: dict[str, Any]
                if "overdue" in cl or "เลยกำหนด" in cl:
                    dm = _DURATION_RE.search(clause)
                    hrs = int(dm.group(1)) if dm else 1
                    cond = {"field": "overdue_hours", "op": "gt", "value": hrs}
                elif _PRIO_REF_RE.search(clause):
                    p_val = int(_PRIO_REF_RE.search(clause).group(1))  # type: ignore[union-attr]
                    cond = {"field": "priority", "op": "gte", "value": p_val}
                else:
                    cond = {"field": "status", "op": "not_empty", "value": True}
                node = NodeDef(id=nid, kind="if", name=clause[:40], config={"condition": cond})
                nodes.append(node)
                for src_id, src_p in prev_ids:
                    edges.append(EdgeDef(source=src_id, target=nid, source_port=src_p))
                stage_out_ports.append((nid, "true"))
                continue

            # Approval Gate
            if "approve" in cl or "อนุมัติ" in cl:
                rm = _ROLE_REF_RE.search(clause)
                role_id = rm.group(1) if (rm and rm.group(1)) else ""
                node = NodeDef(
                    id=nid, kind="approval", name=f"Approve ({rm.group(2) if (rm and rm.group(2)) else 'Lead'})",
                    config={"role_id": role_id, "prompt": f"Approval required: {clause[:100]}", "timeout_hours": 12},
                )
                nodes.append(node)
                for src_id, src_p in prev_ids:
                    edges.append(EdgeDef(source=src_id, target=nid, source_port=src_p))
                stage_out_ports.append((nid, "approved"))
                continue

            # Wait / Delay
            if cl.startswith(("wait", "delay", "รอ")) and _DURATION_RE.search(clause):
                dm = _DURATION_RE.search(clause)
                assert dm is not None
                qty = int(dm.group(1))
                unit = dm.group(2).lower()
                w_cfg = {"days": qty} if unit.startswith(("d", "วั")) else (
                    {"hours": qty} if unit.startswith(("h", "ช")) else {"minutes": qty}
                )
                node = NodeDef(id=nid, kind="wait", name=f"Wait {qty}{unit[:1]}", config=w_cfg)
                nodes.append(node)
                for src_id, src_p in prev_ids:
                    edges.append(EdgeDef(source=src_id, target=nid, source_port=src_p))
                stage_out_ports.append((nid, "main"))
                continue

            # Hungarian / WSJF Math Nodes
            if "hungarian" in cl or "load-balance" in cl or "เกลี่ยงาน" in cl:
                node = NodeDef(id=nid, kind="math_hungarian", name="Hungarian Assign", config={})
            elif "wsjf" in cl:
                node = NodeDef(id=nid, kind="math_wsjf", name="WSJF Score", config={})
            elif "debounce" in cl:
                node = NodeDef(id=nid, kind="debounce", name="Debounce 20s", config={"window_sec": 20})
            elif "signal" in cl or "สัญญาณ" in cl:
                topic = clause.split()[-1]
                node = NodeDef(id=nid, kind="emit_signal", name=f"Emit {topic}", config={"topic": topic})
            elif "notify" in cl or "alert" in cl or "แจ้ง" in cl or "dm" in cl:
                cm = _CHANNEL_REF_RE.search(clause)
                if cm and cm.group(1):
                    node = NodeDef(id=nid, kind="action_discord", name=f"Notify <#{cm.group(1)}>", config={"op": "send_embed", "channel_id": cm.group(1), "message": "{{ $json.task }}"})
                elif "dm" in cl:
                    node = NodeDef(id=nid, kind="action_discord", name="Notify DM", config={"op": "send_dm", "message": "{{ $json.task }}"})
                else:
                    ch_label = cm.group(2) if (cm and cm.group(2)) else "ops"
                    node = NodeDef(id=nid, kind="action_discord", name=f"Notify #{ch_label}", config={"op": "send_embed", "message": "{{ $json.task }}"})
            elif "dod" in cl or "checklist" in cl:
                node = NodeDef(id=nid, kind="action_task", name="Apply DoD", config={"op": "apply_dod", "template": "Default"})
            elif "coin" in cl or "exp" in cl:
                node = NodeDef(id=nid, kind="action_engagement", name="Award Coins", config={"op": "award_coins", "amount": 25})
            else:
                node = NodeDef(id=nid, kind="action_task", name=clause[:40], config={"op": "create", "title": clause[:100], "priority": 4})

            nodes.append(node)
            for src_id, src_p in prev_ids:
                edges.append(EdgeDef(source=src_id, target=nid, source_port=src_p))
            stage_out_ports.append((nid, "main"))

        if stage_out_ports:
            prev_ids = stage_out_ports

    wf = WorkflowDef(
        workflow_id=0,
        guild_id=guild_id,
        owner_id=owner_id,
        name=(name or f"QuickFlow: {raw[:48]}")[:100],
        description=f"Synthesized from: {raw[:240]}",
        status="draft",
        nodes=nodes,
        edges=edges,
        manifest=CapabilityManifest(),
    )
    report = validate_workflow(wf)
    if not report.valid:
        raise ValueError("Synthesized workflow failed validation: " + "; ".join(report.errors))
    return wf
