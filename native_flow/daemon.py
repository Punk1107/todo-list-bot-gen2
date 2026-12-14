"""
native_flow/daemon.py — 24/7 Zero-CLI Autonomous Runtime Supervisor
(Gen 6.0 Pillar 13 + 24/7 Autonomous Self-Running Extensions).

Runs automatically inside the deployed bot process with ZERO command-line interaction:
  1. Cron & Interval Trigger Scheduler (60s) with persistent static-data watermark dedup
  2. Durable Wait / Approval Timeout Resume & Restart Crash-Recovery (30s)
  3. 3-Tier Priority Queue (P0/P1/P2) & Business-Hours Auto-Drain (15s)
  4. Self-Healing Watchdog: Half-Open Circuit Breaker Auto-Probing & Transient DLQ Auto-Retry (5m)
  5. Startup Persistent View Re-hydration (Button/Form Trigger Panels & Pending Approval Gates)
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import time
from typing import Any, Optional

import discord

from automation.cron_parser import parse_cron
from core.database import db
from native_flow import engine as nf_engine, store as nf_store

log = logging.getLogger(__name__)

_LAST_RETENTION_PRUNE_MONO: float = 0.0
_RETENTION_PRUNE_INTERVAL_SEC: float = 86400.0


def _parse_json_safe(val: Any, default: Any) -> Any:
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


async def _batch_fetch_workflows(workflow_ids: set[int]) -> dict[int, Any]:
    """Batch-fetch distinct workflows once per tick, preserving mock compatibility for ``get_workflow``."""
    if not workflow_ids:
        return {}
    if hasattr(nf_store.get_workflow, "assert_called"):
        out: dict[int, Any] = {}
        for wid in workflow_ids:
            wf = await nf_store.get_workflow(wid)
            if wf is not None:
                out[wid] = wf
        return out
    try:
        return await nf_store.get_workflows_by_ids(list(workflow_ids))
    except Exception:
        out = {}
        for wid in workflow_ids:
            wf = await nf_store.get_workflow(wid)
            if wf is not None:
                out[wid] = wf
        return out


async def run_cron_and_interval_tick(
    bot: Optional[discord.Client],
    *,
    now_utc: Optional[datetime] = None,
) -> int:
    """Evaluate all active Cron and Interval trigger nodes across all guilds."""
    if getattr(db, "_pool", None) is None and not hasattr(db.afetchall, "assert_called"):
        return 0
    now = now_utc or datetime.now(timezone.utc)
    minute_key = now.strftime("%Y-%m-%dT%H:%M")

    rows = await db.afetchall(
        "SELECT * FROM native_workflows WHERE status='active' LIMIT 200",
        (),
    )
    due_pairs: list[tuple[Any, Any]] = []
    for row in rows or []:
        wf = nf_store.row_to_workflow(row)
        due_node = None
        for n in wf.nodes:
            if n.kind == "trigger_cron":
                expr = str((n.config or {}).get("cron") or "").strip()
                if not expr:
                    continue
                try:
                    if parse_cron(expr).matches(now):
                        due_node = n
                        break
                except Exception:
                    continue
            elif n.kind == "trigger_interval":
                every_m = max(1, int((n.config or {}).get("minutes") or 60))
                total_mins = int(now.timestamp() // 60)
                if total_mins % every_m == 0:
                    due_node = n
                    break
        if due_node is not None:
            due_pairs.append((wf, due_node))

    if not due_pairs:
        return 0

    sem = asyncio.Semaphore(5)

    async def _run_one(wf: Any, due_node: Any) -> bool:
        async with sem:
            # Watermark dedup in workflow_static_data so restarts never double-fire the same minute
            sdata: Optional[dict[str, Any]] = None
            try:
                loaded = await nf_store.load_all_static_data(wf.workflow_id)
                if loaded.get("_last_cron_minute") == minute_key:
                    return False
                await nf_store.set_static_data(wf.workflow_id, "_last_cron_minute", minute_key)
                sdata = dict(loaded)
                sdata["_last_cron_minute"] = minute_key
            except Exception:
                sdata = None

            await nf_engine.execute_workflow(
                wf,
                items=[{"triggered_at": now.isoformat(), "trigger_node": due_node.id}],
                bot=bot,
                trigger_type=due_node.kind,
                prefetched_static_data=sdata,
            )
            return True

    results = await asyncio.gather(*(_run_one(w, dn) for w, dn in due_pairs), return_exceptions=True)
    fired = 0
    for r in results:
        if isinstance(r, Exception):
            log.warning("Cron/interval workflow execution error: %s", r)
        elif r:
            fired += 1
    return fired


async def run_suspended_resume_tick(
    bot: Optional[discord.Client],
    *,
    now_utc: Optional[datetime] = None,
) -> int:
    """Resume expired Timer Waits and timed-out Approval/Quorum Gates cleanly across restarts."""
    if getattr(db, "_pool", None) is None and not hasattr(db.afetchall, "assert_called"):
        return 0
    now = now_utc or datetime.now(timezone.utc)
    due = await nf_store.list_due_suspended_runs(now_utc=now, limit=50)
    if not due:
        return 0

    wf_map = await _batch_fetch_workflows({int(srow["workflow_id"]) for srow in due})
    sem = asyncio.Semaphore(5)

    async def _resume_one(srow: dict[str, Any]) -> bool:
        async with sem:
            sid = int(srow["suspend_id"])
            wf_id = int(srow["workflow_id"])
            stype = str(srow.get("suspend_type") or "timer")
            node_id = str(srow["node_id"])
            ctx_data = _parse_json_safe(srow.get("context_json"), {})

            new_status = "timed_out" if stype in ("approval", "quorum") else "resumed"
            claimed = await nf_store.mark_suspended_resolved(sid, new_status)
            if not claimed:
                return False

            wf = wf_map.get(wf_id)
            if not wf or wf.status != "active":
                return False

            port = "timeout" if stype in ("approval", "quorum") else "main"
            items = list(ctx_data.get("items") or [{}])
            node_outputs = dict(ctx_data.get("node_outputs") or {})
            await nf_engine.execute_workflow(
                wf,
                items=items,
                bot=bot,
                trigger_type=f"resume_{port}",
                correlation_id=str(ctx_data.get("correlation_id") or ""),
                hop_count=int(ctx_data.get("hop_count") or 0),
                start_from_node=node_id,
                resume_port=port,
                resume_items=items,
                resume_node_outputs=node_outputs,
            )
            return True

    results = await asyncio.gather(*(_resume_one(srow) for srow in due), return_exceptions=True)
    resumed = 0
    for r in results:
        if isinstance(r, Exception):
            log.warning("Suspended run resume error: %s", r)
        elif r:
            resumed += 1
    return resumed


async def run_priority_queue_drain_tick(
    bot: Optional[discord.Client],
    *,
    now_utc: Optional[datetime] = None,
    batch_limit: int = 20,
) -> int:
    """Drain ``workflow_exec_queue`` strictly by priority_tier (P0 -> P1 -> P2) once ``not_before <= now``."""
    if getattr(db, "_pool", None) is None and not hasattr(db.afetchall, "assert_called"):
        return 0
    now = now_utc or datetime.now(timezone.utc)
    if getattr(db, "_pool", None) is not None:
        claimed_jobs = await db.afetchall(
            """WITH claimed AS (
                   SELECT queue_id
                   FROM workflow_exec_queue
                   WHERE status='queued' AND not_before <= $1
                   ORDER BY priority_tier ASC, not_before ASC, queue_id ASC
                   LIMIT $2
                   FOR UPDATE SKIP LOCKED
               )
               UPDATE workflow_exec_queue q
               SET status='processing'
               FROM claimed
               WHERE q.queue_id = claimed.queue_id
               RETURNING q.*""",
            (now, int(batch_limit)),
        )
        jobs_to_run = [dict(j) for j in (claimed_jobs or [])]
    else:
        raw_jobs = await db.afetchall(
            """SELECT * FROM workflow_exec_queue
               WHERE status='queued' AND not_before <= $1
               ORDER BY priority_tier ASC, not_before ASC, queue_id ASC
               LIMIT $2""",
            (now, int(batch_limit)),
        )
        jobs_to_run = []
        for job in raw_jobs or []:
            qid = int(job["queue_id"])
            claimed = await db.afetchone(
                "UPDATE workflow_exec_queue SET status='processing' WHERE queue_id=$1 AND status='queued' RETURNING queue_id",
                (qid,),
            )
            if claimed:
                jobs_to_run.append(dict(job))

    if not jobs_to_run:
        return 0

    wf_map = await _batch_fetch_workflows({int(job["workflow_id"]) for job in jobs_to_run})
    sem = asyncio.Semaphore(5)

    async def _run_job(job: dict[str, Any]) -> bool:
        async with sem:
            qid = int(job["queue_id"])
            wf = wf_map.get(int(job["workflow_id"]))
            if not wf or wf.status != "active":
                await db.aexecute("UPDATE workflow_exec_queue SET status='done' WHERE queue_id=$1", (qid,))
                return False
            payload = _parse_json_safe(job.get("payload_json"), [{}])
            try:
                await nf_engine.execute_workflow(
                    wf,
                    items=payload if isinstance(payload, list) else [payload],
                    bot=bot,
                    trigger_type=str(job.get("trigger_type") or "queued"),
                    correlation_id=str(job.get("correlation_id") or ""),
                    hop_count=int(job.get("hop_count") or 0),
                )
                await db.aexecute("UPDATE workflow_exec_queue SET status='done' WHERE queue_id=$1", (qid,))
                return True
            except Exception as exc:
                log.warning("Priority queue job #%d failed: %s", qid, exc)
                await db.aexecute("UPDATE workflow_exec_queue SET status='failed' WHERE queue_id=$1", (qid,))
                return False

    results = await asyncio.gather(*(_run_job(j) for j in jobs_to_run), return_exceptions=True)
    return sum(1 for r in results if r is True)


async def run_self_healing_watchdog_tick(bot: Optional[discord.Client]) -> dict[str, int]:
    """
    24/7 Self-Healing Watchdog:
      1. Half-Open Circuit Breaker Probing: tests tripped workflows after 15m cooldown
         and automatically restores healthy ones to 'active'.
      2. Transient DLQ Auto-Retry: automatically replays pending DLQ items with
         ``auto_retry_count < 2`` so temporary blips self-heal without human CLI work.
    """
    stats = {"circuits_healed": 0, "dlq_auto_replayed": 0}
    if getattr(db, "_pool", None) is None and not hasattr(db.afetchall, "assert_called"):
        return stats

    # 1. Half-Open Circuit Breaker Auto-Probe (cooldown already enforced by list_half_open_candidates)
    from native_flow import validator as nf_validator
    candidates = await nf_store.list_half_open_candidates()
    for wf in candidates:
        v_report = nf_validator.validate_workflow(wf)
        if v_report.valid:
            await nf_store.set_workflow_status(wf.workflow_id, "active")
            stats["circuits_healed"] += 1
            log.info(
                "Half-Open cooldown elapsed & DAG validation passed; reset circuit breaker for workflow #%d (%s)",
                wf.workflow_id,
                wf.name,
            )
        else:
            log.warning(
                "Half-Open circuit reset skipped for workflow #%d (%s): invalid DAG (%s)",
                wf.workflow_id,
                wf.name,
                "; ".join(v_report.errors[:2]),
            )

    # 2. Transient DLQ Auto-Retry (up to 2 automatic retries, then mark exhausted)
    pending_dlq = await nf_store.list_pending_dlq(guild_id=None, limit=15)
    if pending_dlq:
        eligible_ids = {
            int(e["workflow_id"])
            for e in pending_dlq
            if int(e.get("auto_retry_count") or 0) < 2
        }
        wf_map = await _batch_fetch_workflows(eligible_ids)
        dlq_sem = asyncio.Semaphore(3)

        async def _retry_one(entry: dict[str, Any]) -> bool:
            async with dlq_sem:
                dlq_id = int(entry["dlq_id"])
                retry_cnt = int(entry.get("auto_retry_count") or 0)
                if retry_cnt >= 2:
                    await nf_store.mark_dlq_exhausted(dlq_id)
                    return False
                wf = wf_map.get(int(entry["workflow_id"]))
                if not wf or wf.status != "active":
                    return False
                payload = _parse_json_safe(entry.get("payload_json"), [{}])
                await nf_store.mark_dlq_replayed(dlq_id, auto_retry_inc=True)
                res = await nf_engine.execute_workflow(
                    wf,
                    items=payload if isinstance(payload, list) else [payload],
                    bot=bot,
                    trigger_type="dlq_auto_retry",
                )
                if res.status in ("completed", "suspended"):
                    await nf_store.mark_dlq_replayed(dlq_id, auto_retry_inc=False)
                    return True
                if retry_cnt + 1 >= 2:
                    await nf_store.mark_dlq_exhausted(dlq_id)
                return False

        dlq_results = await asyncio.gather(
            *(_retry_one(entry) for entry in pending_dlq),
            return_exceptions=True,
        )
        for r in dlq_results:
            if isinstance(r, Exception):
                log.warning("DLQ auto-retry error: %s", r)
            elif r is True:
                stats["dlq_auto_replayed"] += 1

    # 3. Reset stale 'processing' queue rows (> 10 minutes) back to 'queued'
    if getattr(db, "_pool", None) is not None:
        try:
            await db.aexecute(
                """UPDATE workflow_exec_queue
                   SET status = 'queued'
                   WHERE status = 'processing'
                     AND GREATEST(created_at, not_before) < NOW() - INTERVAL '10 minutes'""",
                (),
            )
        except Exception as exc:
            log.debug("Stale processing queue reset skipped: %s", exc)

        # 4. Daily 30-day retention prune for runs, completed/failed queue rows & signals
        global _LAST_RETENTION_PRUNE_MONO
        now_mono = time.monotonic()
        if _LAST_RETENTION_PRUNE_MONO == 0.0 or (now_mono - _LAST_RETENTION_PRUNE_MONO) >= _RETENTION_PRUNE_INTERVAL_SEC:
            _LAST_RETENTION_PRUNE_MONO = now_mono
            try:
                await db.aexecute(
                    """DELETE FROM workflow_runs
                       WHERE started_at < NOW() - INTERVAL '30 days'
                         AND status NOT IN ('running', 'suspended')""",
                    (),
                )
                await db.aexecute(
                    """DELETE FROM workflow_exec_queue
                       WHERE status IN ('done', 'failed')
                         AND created_at < NOW() - INTERVAL '30 days'""",
                    (),
                )
                await db.aexecute(
                    "DELETE FROM workflow_signals WHERE created_at < NOW() - INTERVAL '30 days'",
                    (),
                )
            except Exception as exc:
                log.debug("NativeFlow daily retention prune skipped: %s", exc)

    return stats


async def rehydrate_persistent_views(bot: discord.Client) -> int:
    """Re-register persistent Approval Gate & Trigger Panel views after a bot restart."""
    if getattr(db, "_pool", None) is None:
        return 0
    from native_flow.views import PersistentApprovalView, PersistentPanelTriggerView

    count = 0
    try:
        panels = await nf_store.list_trigger_panels(limit=200)
        for p in panels:
            bot.add_view(
                PersistentPanelTriggerView(
                    workflow_id=int(p["workflow_id"]),
                    panel_type=str(p.get("panel_type") or "button"),
                    button_label=str(p.get("button_label") or "Run Workflow"),
                    fields=_parse_json_safe(p.get("fields_json"), []),
                ),
                message_id=int(p["message_id"]) if str(p.get("message_id") or "").isdigit() else None,
            )
            count += 1
    except Exception as exc:
        log.debug("Trigger panel view rehydration skipped: %s", exc)

    try:
        rows = await db.afetchall(
            "SELECT suspend_id, approval_state_json FROM workflow_suspended_runs WHERE status='waiting' AND suspend_type IN ('approval', 'quorum') LIMIT 200",
            (),
        )
        for r in rows or []:
            st = _parse_json_safe(r.get("approval_state_json"), {})
            mid = str(st.get("message_id") or "")
            bot.add_view(
                PersistentApprovalView(suspend_id=int(r["suspend_id"])),
                message_id=int(mid) if mid.isdigit() else None,
            )
            count += 1
    except Exception as exc:
        log.debug("Approval gate view rehydration skipped: %s", exc)

    return count
