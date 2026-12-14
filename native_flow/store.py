"""
native_flow/store.py — PostgreSQL Persistence Layer for NativeFlow Studio
(Gen 6.0 Features 73, 78, 81, 83, 86, 88, 89, 95, 96).
"""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timedelta, timezone
import json
import logging
import time
from typing import Any, Optional, Sequence

from core.database import db
from core.security import validator
from native_flow.math_nodes import flow_telemetry
from native_flow.models import (
    CIRCUIT_BREAKER_THRESHOLD,
    CIRCUIT_HALF_OPEN_COOLDOWN_SEC,
    CapabilityManifest,
    EdgeDef,
    NodeDef,
    WorkflowDef,
)

log = logging.getLogger(__name__)

# Lightweight in-memory per-guild active-trigger cache (TTL 60s, cap 2048).
# Invalidated ONLY on DAG/status/delete mutations (NOT on run_count updates).
_TRIGGER_CACHE_TTL_SEC = 60.0
_TRIGGER_CACHE_MAX_KEYS = 2048
_TRIGGER_CACHE: OrderedDict[str, tuple[float, list[WorkflowDef]]] = OrderedDict()


def _trigger_cache_key(guild_id: Optional[str], owner_id: Optional[str] = None) -> str:
    return str(guild_id) if guild_id is not None else f"user:{owner_id or ''}"


def invalidate_trigger_cache(scope_key: Optional[str] = None) -> None:
    if scope_key is None:
        _TRIGGER_CACHE.clear()
    else:
        _TRIGGER_CACHE.pop(str(scope_key), None)


async def list_active_workflows_cached(
    guild_id: Optional[str],
    owner_id: Optional[str] = None,
) -> list[WorkflowDef]:
    """Return active workflows for a guild/user from a 60s in-memory LRU cache."""
    if getattr(db, "_pool", None) is None:
        if guild_id is None:
            return await list_workflows(None, owner_id=owner_id, status="active", limit=100)
        return await list_workflows(guild_id, status="active", limit=100)

    key = _trigger_cache_key(guild_id, owner_id)
    now_m = time.monotonic()
    cached = _TRIGGER_CACHE.get(key)
    if cached is not None and (now_m - cached[0]) < _TRIGGER_CACHE_TTL_SEC:
        _TRIGGER_CACHE.move_to_end(key)
        return cached[1]

    if guild_id is None:
        wfs = await list_workflows(None, owner_id=owner_id, status="active", limit=100)
    else:
        wfs = await list_workflows(guild_id, status="active", limit=100)

    if len(_TRIGGER_CACHE) >= _TRIGGER_CACHE_MAX_KEYS:
        _TRIGGER_CACHE.popitem(last=False)
    _TRIGGER_CACHE[key] = (now_m, wfs)
    return wfs


def _parse_json(val: Any, default: Any) -> Any:
    if val is None:
        return default
    if isinstance(val, (dict, list)):
        return val
    if isinstance(val, str):
        try:
            return json.loads(val)
        except Exception:
            return default
    return default


def row_to_workflow(row: Any) -> WorkflowDef:
    dag = _parse_json(row.get("dag_json"), {"nodes": [], "edges": []})
    manifest = CapabilityManifest.from_dict(_parse_json(row.get("manifest_json"), {}))
    nodes = [NodeDef.from_dict(n) for n in (dag.get("nodes") or [])]
    edges = [EdgeDef.from_dict(e) for e in (dag.get("edges") or [])]
    return WorkflowDef(
        workflow_id=int(row["workflow_id"]),
        guild_id=str(row["guild_id"]) if row.get("guild_id") else None,
        owner_id=str(row["owner_id"]),
        name=str(row["name"]),
        description=str(row.get("description") or ""),
        status=str(row.get("status") or "draft"),
        version=int(row.get("version") or 1),
        priority_tier=int(row.get("priority_tier") if row.get("priority_tier") is not None else 1),
        business_hours_only=bool(row.get("business_hours_only")),
        nodes=nodes,
        edges=edges,
        manifest=manifest,
        error_workflow_id=int(row["error_workflow_id"]) if row.get("error_workflow_id") else None,
        consecutive_failures=int(row.get("consecutive_failures") or 0),
        circuit_opened_at=row.get("circuit_opened_at"),
        is_autopilot=bool(row.get("is_autopilot")),
        autopilot_key=str(row["autopilot_key"]) if row.get("autopilot_key") else None,
        run_count=int(row.get("run_count") or 0),
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
    )


# ── Workflow CRUD & Version Snapshots (F73, F86) ──────────────────────────────

async def create_workflow(
    *,
    guild_id: Optional[str],
    owner_id: str,
    name: str,
    description: str = "",
    nodes: Optional[list[NodeDef]] = None,
    edges: Optional[list[EdgeDef]] = None,
    manifest: Optional[CapabilityManifest] = None,
    status: str = "draft",
    priority_tier: int = 1,
    business_hours_only: bool = False,
    is_autopilot: bool = False,
    autopilot_key: Optional[str] = None,
) -> WorkflowDef:
    safe_name = validator.sanitize(name, 100)
    if not safe_name:
        raise ValueError("Workflow name cannot be empty.")
    safe_desc = validator.sanitize(description or "", 300)
    dag = {
        "nodes": [n.to_dict() for n in (nodes or [])],
        "edges": [e.to_dict() for e in (edges or [])],
    }
    man = (manifest or CapabilityManifest()).to_dict()

    row = await db.afetchone(
        """INSERT INTO native_workflows
           (guild_id, owner_id, name, description, status, version, priority_tier,
            business_hours_only, dag_json, manifest_json, is_autopilot, autopilot_key)
           VALUES ($1, $2, $3, $4, $5, 1, $6, $7, $8::jsonb, $9::jsonb, $10, $11)
           RETURNING *""",
        (
            str(guild_id) if guild_id else None,
            str(owner_id),
            safe_name,
            safe_desc,
            status,
            max(0, min(2, int(priority_tier))),
            bool(business_hours_only),
            json.dumps(dag),
            json.dumps(man),
            bool(is_autopilot),
            autopilot_key,
        ),
    )
    if not row:
        raise RuntimeError("Failed to create workflow.")
    wf = row_to_workflow(row)
    await db.aexecute(
        """INSERT INTO workflow_versions
           (workflow_id, version_num, dag_json, manifest_json, change_summary, created_by)
           VALUES ($1, 1, $2::jsonb, $3::jsonb, 'Initial version', $4)
           ON CONFLICT (workflow_id, version_num) DO NOTHING""",
        (wf.workflow_id, json.dumps(dag), json.dumps(man), str(owner_id)),
    )
    db.query_cache.invalidate_tables(["native_workflows", "workflow_versions"])
    invalidate_trigger_cache(_trigger_cache_key(wf.guild_id, wf.owner_id))
    return wf


async def save_workflow_dag(
    wf: WorkflowDef,
    *,
    actor_id: str,
    change_summary: str = "Updated DAG",
) -> WorkflowDef:
    """Save DAG mutations and automatically create a new immutable snapshot in ``workflow_versions``."""
    new_ver = wf.version + 1
    dag_str = json.dumps(wf.dag_dict())
    man_str = json.dumps(wf.manifest.to_dict())
    row = await db.afetchone(
        """UPDATE native_workflows
           SET version=$2, dag_json=$3::jsonb, manifest_json=$4::jsonb, updated_at=NOW()
           WHERE workflow_id=$1
           RETURNING *""",
        (wf.workflow_id, new_ver, dag_str, man_str),
    )
    await db.aexecute(
        """INSERT INTO workflow_versions
           (workflow_id, version_num, dag_json, manifest_json, change_summary, created_by)
           VALUES ($1, $2, $3::jsonb, $4::jsonb, $5, $6)
           ON CONFLICT (workflow_id, version_num) DO UPDATE
           SET dag_json=EXCLUDED.dag_json, manifest_json=EXCLUDED.manifest_json""",
        (wf.workflow_id, new_ver, dag_str, man_str, change_summary[:200], str(actor_id)),
    )
    db.query_cache.invalidate_tables(["native_workflows", "workflow_versions"])
    res = row_to_workflow(row) if row else wf
    invalidate_trigger_cache(_trigger_cache_key(res.guild_id, res.owner_id))
    return res


async def get_workflow(workflow_id: int) -> Optional[WorkflowDef]:
    row = await db.afetchone(
        "SELECT * FROM native_workflows WHERE workflow_id=$1",
        (int(workflow_id),),
    )
    return row_to_workflow(row) if row else None


async def get_workflows_by_ids(workflow_ids: Sequence[int]) -> dict[int, WorkflowDef]:
    """Batch-fetch workflows by ID in a single query, returning ``{workflow_id: WorkflowDef}``."""
    ids = sorted({int(wid) for wid in workflow_ids if int(wid) > 0})
    if not ids:
        return {}
    rows = await db.afetchall(
        "SELECT * FROM native_workflows WHERE workflow_id = ANY($1::int[])",
        (ids,),
    )
    out: dict[int, WorkflowDef] = {}
    for row in rows or []:
        wf = row_to_workflow(row)
        out[wf.workflow_id] = wf
    return out


async def list_workflows(
    guild_id: Optional[str],
    owner_id: Optional[str] = None,
    *,
    status: Optional[str] = None,
    limit: int = 30,
    all_guilds: bool = False,
) -> list[WorkflowDef]:
    conds: list[str] = []
    params: list[Any] = []
    idx = 1
    if not all_guilds:
        if guild_id:
            conds.append(f"guild_id = ${idx}")
            params.append(str(guild_id))
            idx += 1
        else:
            conds.append("guild_id IS NULL")
            if owner_id:
                conds.append(f"owner_id = ${idx}")
                params.append(str(owner_id))
                idx += 1
    if status:
        conds.append(f"status = ${idx}")
        params.append(status)
        idx += 1
    where = f"WHERE {' AND '.join(conds)}" if conds else ""
    params.append(int(limit))
    rows = await db.afetchall(
        f"""SELECT * FROM native_workflows
            {where}
            ORDER BY (status = 'active') DESC, updated_at DESC
            LIMIT ${idx}""",
        tuple(params),
    )
    return [row_to_workflow(r) for r in (rows or [])]


async def set_workflow_status(workflow_id: int, status: str) -> Optional[WorkflowDef]:
    reset_cb = ", consecutive_failures=0, circuit_opened_at=NULL" if status == "active" else ""
    row = await db.afetchone(
        f"""UPDATE native_workflows
            SET status=$2{reset_cb}, updated_at=NOW()
            WHERE workflow_id=$1
            RETURNING *""",
        (int(workflow_id), status),
    )
    db.query_cache.invalidate_table("native_workflows")
    if row:
        res = row_to_workflow(row)
        invalidate_trigger_cache(_trigger_cache_key(res.guild_id, res.owner_id))
        return res
    invalidate_trigger_cache(None)
    return None


async def delete_workflow(workflow_id: int) -> bool:
    row = await db.afetchone(
        "DELETE FROM native_workflows WHERE workflow_id=$1 RETURNING workflow_id, guild_id, owner_id",
        (int(workflow_id),),
    )
    if row:
        db.query_cache.invalidate_table("native_workflows")
        if "guild_id" in row or "owner_id" in row:
            invalidate_trigger_cache(_trigger_cache_key(row.get("guild_id"), row.get("owner_id")))
        else:
            invalidate_trigger_cache(None)
        flow_telemetry.purge(int(workflow_id))
        return True
    return False


# ── Version Diff & Rollback (Feature 86) ──────────────────────────────────────

def compute_dag_diff(old_dag: dict[str, Any], new_dag: dict[str, Any]) -> dict[str, Any]:
    """Compute structural diff between two workflow DAG JSON snapshots."""
    old_nodes = {n["id"]: n for n in (old_dag.get("nodes") or [])}
    new_nodes = {n["id"]: n for n in (new_dag.get("nodes") or [])}
    old_edges = {(e["source"], e.get("source_port", "main"), e["target"]) for e in (old_dag.get("edges") or [])}
    new_edges = {(e["source"], e.get("source_port", "main"), e["target"]) for e in (new_dag.get("edges") or [])}

    added_nodes = sorted(set(new_nodes) - set(old_nodes))
    removed_nodes = sorted(set(old_nodes) - set(new_nodes))
    modified_nodes = sorted(
        nid for nid in (set(old_nodes) & set(new_nodes))
        if old_nodes[nid] != new_nodes[nid]
    )
    return {
        "added_nodes": added_nodes,
        "removed_nodes": removed_nodes,
        "modified_nodes": modified_nodes,
        "added_edges": [f"{s}:{p}->{t}" for s, p, t in sorted(new_edges - old_edges)],
        "removed_edges": [f"{s}:{p}->{t}" for s, p, t in sorted(old_edges - new_edges)],
    }


async def list_versions(workflow_id: int, limit: int = 10) -> list[dict[str, Any]]:
    rows = await db.afetchall(
        """SELECT version_num, change_summary, created_by, created_at, dag_json
           FROM workflow_versions
           WHERE workflow_id=$1
           ORDER BY version_num DESC
           LIMIT $2""",
        (int(workflow_id), int(limit)),
    )
    return [dict(r) for r in (rows or [])]


async def rollback_workflow_version(workflow_id: int, target_version: int, actor_id: str) -> WorkflowDef:
    ver_row = await db.afetchone(
        """SELECT dag_json, manifest_json FROM workflow_versions
           WHERE workflow_id=$1 AND version_num=$2""",
        (int(workflow_id), int(target_version)),
    )
    if not ver_row:
        raise ValueError(f"Version v{target_version} not found for workflow #{workflow_id}.")
    wf = await get_workflow(workflow_id)
    if not wf:
        raise ValueError(f"Workflow #{workflow_id} not found.")
    dag = _parse_json(ver_row["dag_json"], {"nodes": [], "edges": []})
    wf.nodes = [NodeDef.from_dict(n) for n in (dag.get("nodes") or [])]
    wf.edges = [EdgeDef.from_dict(e) for e in (dag.get("edges") or [])]
    wf.manifest = CapabilityManifest.from_dict(_parse_json(ver_row.get("manifest_json"), {}))
    return await save_workflow_dag(wf, actor_id=actor_id, change_summary=f"Rollback to v{target_version}")


# ── Runs, Telemetry & Circuit Breaker (F82, F88, F90) ─────────────────────────

async def create_run_record(
    *,
    workflow_id: int,
    guild_id: Optional[str],
    trigger_type: str,
    correlation_id: str,
    hop_count: int,
    is_dry_run: bool,
    input_items: list[dict[str, Any]],
) -> int:
    row = await db.afetchone(
        """INSERT INTO workflow_runs
           (workflow_id, guild_id, trigger_type, correlation_id, hop_count, status, is_dry_run, input_json)
           VALUES ($1, $2, $3, $4, $5, 'running', $6, $7::jsonb)
           RETURNING run_id""",
        (
            int(workflow_id),
            str(guild_id) if guild_id else None,
            trigger_type[:40],
            correlation_id[:40],
            int(hop_count),
            bool(is_dry_run),
            json.dumps(input_items[:20], default=str),
        ),
    )
    return int(row["run_id"]) if row else 0


async def finish_run_record(
    *,
    run_id: int,
    status: str,
    output_items: list[dict[str, Any]],
    trace_steps: list[dict[str, Any]],
    error_message: Optional[str],
) -> None:
    await db.aexecute(
        """UPDATE workflow_runs
           SET status=$2, output_json=$3::jsonb, trace_json=$4::jsonb,
               error_message=$5, finished_at=NOW()
           WHERE run_id=$1""",
        (
            int(run_id),
            status,
            json.dumps(output_items[:20], default=str),
            json.dumps(trace_steps[:50], default=str),
            (error_message or "")[:600] or None,
        ),
    )


async def list_recent_runs(workflow_id: int, limit: int = 10) -> list[dict[str, Any]]:
    rows = await db.afetchall(
        """SELECT run_id, trigger_type, status, is_dry_run, trace_json, error_message, started_at, finished_at
           FROM workflow_runs
           WHERE workflow_id=$1
           ORDER BY started_at DESC
           LIMIT $2""",
        (int(workflow_id), int(limit)),
    )
    return [dict(r) for r in (rows or [])]


async def get_run_record(run_id: int) -> Optional[dict[str, Any]]:
    row = await db.afetchone("SELECT * FROM workflow_runs WHERE run_id=$1", (int(run_id),))
    return dict(row) if row else None


async def record_workflow_success(workflow_id: int) -> None:
    await db.aexecute(
        """UPDATE native_workflows
           SET run_count = run_count + 1,
               consecutive_failures = 0,
               status = CASE WHEN status = 'circuit_open' THEN 'active' ELSE status END,
               circuit_opened_at = CASE WHEN status = 'circuit_open' THEN NULL ELSE circuit_opened_at END,
               updated_at = NOW()
           WHERE workflow_id=$1""",
        (int(workflow_id),),
    )
    db.query_cache.invalidate_table("native_workflows")


async def record_workflow_failure(workflow_id: int, *, threshold: int = CIRCUIT_BREAKER_THRESHOLD) -> bool:
    """Increment failure streak; returns True if Circuit Breaker tripped to ``circuit_open``."""
    row = await db.afetchone(
        """UPDATE native_workflows
           SET consecutive_failures = consecutive_failures + 1,
               status = CASE WHEN consecutive_failures + 1 >= $2 THEN 'circuit_open' ELSE status END,
               circuit_opened_at = CASE WHEN consecutive_failures + 1 >= $2 THEN NOW() ELSE circuit_opened_at END,
               updated_at = NOW()
           WHERE workflow_id=$1
           RETURNING status, consecutive_failures, guild_id, owner_id""",
        (int(workflow_id), int(threshold)),
    )
    db.query_cache.invalidate_table("native_workflows")
    tripped = bool(row and row.get("status") == "circuit_open")
    if tripped:
        if "guild_id" in row or "owner_id" in row:
            invalidate_trigger_cache(_trigger_cache_key(row.get("guild_id"), row.get("owner_id")))
        else:
            invalidate_trigger_cache(None)
    return tripped


async def list_half_open_candidates(cooldown_sec: int = CIRCUIT_HALF_OPEN_COOLDOWN_SEC) -> list[WorkflowDef]:
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=cooldown_sec)
    rows = await db.afetchall(
        """SELECT * FROM native_workflows
           WHERE status = 'circuit_open'
             AND (circuit_opened_at IS NULL OR circuit_opened_at <= $1)
           LIMIT 20""",
        (cutoff,),
    )
    return [row_to_workflow(r) for r in (rows or [])]


# ── Static Data Store (Feature 83) ────────────────────────────────────────────

async def load_all_static_data(workflow_id: int) -> dict[str, Any]:
    rows = await db.afetchall(
        "SELECT data_key, value_json FROM workflow_static_data WHERE workflow_id=$1",
        (int(workflow_id),),
    )
    return {str(r["data_key"]): _parse_json(r["value_json"], None) for r in (rows or [])}


async def set_static_data(workflow_id: int, key: str, value: Any) -> None:
    await db.aexecute(
        """INSERT INTO workflow_static_data (workflow_id, data_key, value_json, updated_at)
           VALUES ($1, $2, $3::jsonb, NOW())
           ON CONFLICT (workflow_id, data_key)
           DO UPDATE SET value_json=$3::jsonb, updated_at=NOW()""",
        (int(workflow_id), str(key)[:100], json.dumps(value, default=str)),
    )
    db.query_cache.invalidate_table("workflow_static_data")


# ── Durable Suspended Runs (Feature 78) ───────────────────────────────────────

async def create_suspended_run(
    *,
    run_id: int,
    workflow_id: int,
    guild_id: Optional[str],
    node_id: str,
    suspend_type: str,
    resume_at: Optional[datetime],
    context_data: dict[str, Any],
    approval_state: dict[str, Any],
) -> int:
    row = await db.afetchone(
        """INSERT INTO workflow_suspended_runs
           (run_id, workflow_id, guild_id, node_id, suspend_type, resume_at, context_json, approval_state_json, status)
           VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8::jsonb, 'waiting')
           RETURNING suspend_id""",
        (
            int(run_id),
            int(workflow_id),
            str(guild_id) if guild_id else None,
            node_id,
            suspend_type,
            resume_at,
            json.dumps(context_data, default=str),
            json.dumps(approval_state, default=str),
        ),
    )
    return int(row["suspend_id"]) if row else 0


async def get_suspended_run(suspend_id: int) -> Optional[dict[str, Any]]:
    row = await db.afetchone("SELECT * FROM workflow_suspended_runs WHERE suspend_id=$1", (int(suspend_id),))
    return dict(row) if row else None


async def update_approval_state(suspend_id: int, approval_state: dict[str, Any]) -> None:
    await db.aexecute(
        "UPDATE workflow_suspended_runs SET approval_state_json=$2::jsonb, updated_at=NOW() WHERE suspend_id=$1",
        (int(suspend_id), json.dumps(approval_state, default=str)),
    )


async def mark_suspended_resolved(suspend_id: int, new_status: str = "resumed") -> bool:
    row = await db.afetchone(
        """UPDATE workflow_suspended_runs
           SET status=$2, updated_at=NOW()
           WHERE suspend_id=$1 AND status='waiting'
           RETURNING suspend_id""",
        (int(suspend_id), new_status),
    )
    return row is not None


async def list_due_suspended_runs(now_utc: Optional[datetime] = None, limit: int = 50) -> list[dict[str, Any]]:
    now = now_utc or datetime.now(timezone.utc)
    rows = await db.afetchall(
        """SELECT * FROM workflow_suspended_runs
           WHERE status='waiting' AND resume_at IS NOT NULL AND resume_at <= $1
           ORDER BY resume_at ASC
           LIMIT $2""",
        (now, int(limit)),
    )
    return [dict(r) for r in (rows or [])]


# ── DLQ, Priority Queue, Trigger Panels & Pin Fixtures (F81, F89, F95, F96) ───

async def enqueue_dlq(
    *,
    workflow_id: int,
    run_id: Optional[int],
    guild_id: Optional[str],
    failed_node_id: str,
    payload_items: list[dict[str, Any]],
    error_message: str,
) -> int:
    row = await db.afetchone(
        """INSERT INTO workflow_dlq
           (workflow_id, run_id, guild_id, failed_node_id, payload_json, error_message, status)
           VALUES ($1, $2, $3, $4, $5::jsonb, $6, 'pending')
           RETURNING dlq_id""",
        (
            int(workflow_id),
            int(run_id) if run_id else None,
            str(guild_id) if guild_id else None,
            failed_node_id,
            json.dumps(payload_items[:20], default=str),
            error_message[:600],
        ),
    )
    return int(row["dlq_id"]) if row else 0


async def get_dlq_entry(dlq_id: int) -> Optional[dict[str, Any]]:
    row = await db.afetchone("SELECT * FROM workflow_dlq WHERE dlq_id=$1", (int(dlq_id),))
    return dict(row) if row else None


async def list_pending_dlq(
    guild_id: Optional[str] = None,
    limit: int = 20,
    *,
    owner_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    if guild_id and owner_id:
        rows = await db.afetchall(
            """SELECT d.* FROM workflow_dlq d
               JOIN native_workflows w ON w.workflow_id = d.workflow_id
               WHERE d.guild_id=$1 AND w.owner_id=$2 AND d.status='pending'
               ORDER BY d.created_at DESC LIMIT $3""",
            (str(guild_id), str(owner_id), int(limit)),
        )
    elif guild_id:
        rows = await db.afetchall(
            "SELECT * FROM workflow_dlq WHERE guild_id=$1 AND status='pending' ORDER BY created_at DESC LIMIT $2",
            (str(guild_id), int(limit)),
        )
    elif owner_id:
        rows = await db.afetchall(
            """SELECT d.* FROM workflow_dlq d
               JOIN native_workflows w ON w.workflow_id = d.workflow_id
               WHERE d.guild_id IS NULL AND w.owner_id=$1 AND d.status='pending'
               ORDER BY d.created_at DESC LIMIT $2""",
            (str(owner_id), int(limit)),
        )
    else:
        rows = await db.afetchall(
            "SELECT * FROM workflow_dlq WHERE status='pending' ORDER BY created_at ASC LIMIT $1",
            (int(limit),),
        )
    return [dict(r) for r in (rows or [])]


async def mark_dlq_replayed(dlq_id: int, *, auto_retry_inc: bool = False) -> None:
    if auto_retry_inc:
        await db.aexecute(
            "UPDATE workflow_dlq SET auto_retry_count = auto_retry_count + 1 WHERE dlq_id=$1",
            (int(dlq_id),),
        )
    else:
        await db.aexecute(
            "UPDATE workflow_dlq SET status='replayed', replayed_at=NOW() WHERE dlq_id=$1",
            (int(dlq_id),),
        )


async def mark_dlq_exhausted(dlq_id: int) -> None:
    await db.aexecute(
        "UPDATE workflow_dlq SET status='exhausted' WHERE dlq_id=$1",
        (int(dlq_id),),
    )


async def enqueue_priority_job(
    *,
    workflow_id: int,
    guild_id: Optional[str],
    priority_tier: int,
    trigger_type: str,
    payload_items: list[dict[str, Any]],
    correlation_id: str,
    hop_count: int = 0,
    not_before: Optional[datetime] = None,
) -> int:
    row = await db.afetchone(
        """INSERT INTO workflow_exec_queue
           (workflow_id, guild_id, priority_tier, trigger_type, payload_json, correlation_id, hop_count, not_before, status)
           VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7, $8, 'queued')
           RETURNING queue_id""",
        (
            int(workflow_id),
            str(guild_id) if guild_id else None,
            max(0, min(2, int(priority_tier))),
            trigger_type[:40],
            json.dumps(payload_items[:20], default=str),
            correlation_id[:40],
            int(hop_count),
            not_before or datetime.now(timezone.utc),
        ),
    )
    return int(row["queue_id"]) if row else 0


async def save_trigger_panel(
    *,
    workflow_id: int,
    guild_id: Optional[str],
    channel_id: str,
    message_id: str,
    panel_type: str,
    title: str,
    button_label: str,
    fields: list[dict[str, Any]],
    created_by: str,
) -> int:
    row = await db.afetchone(
        """INSERT INTO workflow_trigger_panels
           (workflow_id, guild_id, channel_id, message_id, panel_type, title, button_label, fields_json, created_by)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9)
           RETURNING panel_id""",
        (
            int(workflow_id),
            str(guild_id) if guild_id else None,
            str(channel_id),
            str(message_id),
            panel_type,
            title[:120],
            button_label[:80],
            json.dumps(fields),
            str(created_by),
        ),
    )
    return int(row["panel_id"]) if row else 0


async def list_trigger_panels(limit: int = 200) -> list[dict[str, Any]]:
    rows = await db.afetchall("SELECT * FROM workflow_trigger_panels ORDER BY panel_id DESC LIMIT $1", (int(limit),))
    return [dict(r) for r in (rows or [])]


async def upsert_pin_fixture(
    *,
    workflow_id: int,
    name: str,
    payload_items: list[dict[str, Any]],
    assertions: Optional[list[dict[str, Any]]] = None,
    actor_id: str,
) -> dict[str, Any]:
    existing = await db.afetchone(
        "SELECT assertions_json FROM workflow_pin_fixtures WHERE workflow_id=$1 AND name=$2",
        (int(workflow_id), name),
    )
    final_assertions = assertions if assertions is not None else _parse_json(existing.get("assertions_json") if existing else None, [])
    row = await db.afetchone(
        """INSERT INTO workflow_pin_fixtures (workflow_id, name, payload_json, assertions_json, created_by, updated_at)
           VALUES ($1, $2, $3::jsonb, $4::jsonb, $5, NOW())
           ON CONFLICT (workflow_id, name)
           DO UPDATE SET payload_json=$3::jsonb, assertions_json=$4::jsonb, updated_at=NOW()
           RETURNING *""",
        (
            int(workflow_id),
            name[:60],
            json.dumps(payload_items[:20], default=str),
            json.dumps(final_assertions),
            str(actor_id),
        ),
    )
    return dict(row) if row else {}


async def get_pin_fixture(workflow_id: int, name: str = "default") -> Optional[dict[str, Any]]:
    row = await db.afetchone(
        "SELECT * FROM workflow_pin_fixtures WHERE workflow_id=$1 AND name=$2",
        (int(workflow_id), name),
    )
    return dict(row) if row else None
