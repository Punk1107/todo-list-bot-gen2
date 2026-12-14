"""
math_engine/autonomous.py — 24/7 Self-Calibrating Math & Survival Watchdog
(Gen 6.0 Pillar 14 Bonus Feature 133 — 100% Pure Python, Zero CLI).

Runs automatically inside the deployed 24/7 bot:
  1. Brier Score Self-Calibration Audit: stores calibration snapshots in
     `math_calibration_snapshots` and computes adaptive variance_scale.
  2. Kaplan–Meier & Weibull 48h Zombie Task / SLA Hazard Scan: detects open tasks
     with hazard_48h >= 0.65 and emits `math.zombie_risk` into `native_flow.event_bus`
     (deduplicated per day via `math_hazard_alerts`).
  3. Ebbinghaus Wiki Staleness Radar: emits `math.wiki_stale` for SOPs with R(t) < 0.50.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
from typing import Any, Optional

import discord

from core.database import db
from math_engine.statistics import (
    detect_stale_wiki_docs,
    kaplan_meier_survival,
    weibull_hazard_risk,
)

log = logging.getLogger(__name__)


async def run_self_calibration_cycle() -> dict[str, Any]:
    """
    Feature 130 / 133: Audit resolved forecasts with Brier Score and persist adaptive
    variance_scale into `math_calibration_snapshots`.
    """
    if getattr(db, "_pool", None) is None and not hasattr(db.afetchall, "assert_called"):
        return {"sample_size": 0, "brier_score": 0.0, "variance_scale": 1.0}

    from forecasting.math_engines import compute_brier_score

    rows = await db.afetchall(
        """SELECT predicted_prob, actual_outcome
           FROM forecast_predictions
           WHERE actual_outcome IS NOT NULL
           ORDER BY resolved_at DESC
           LIMIT 300""",
        (),
    )
    preds = [
        (float(r["predicted_prob"]), int(r["actual_outcome"]))
        for r in (rows or [])
        if r.get("predicted_prob") is not None
    ]
    if not preds:
        return {"sample_size": 0, "brier_score": 0.0, "variance_scale": 1.0}

    cal = compute_brier_score(preds)
    brier_val = float(getattr(cal, "brier_score", 0.0))
    # Auto-widen uncertainty bands gently when Brier score > 0.20, tighten when sharp (< 0.12)
    if brier_val > 0.25:
        v_scale = 1.25
    elif brier_val > 0.20:
        v_scale = 1.12
    elif brier_val < 0.12:
        v_scale = 0.92
    else:
        v_scale = 1.0

    await db.aexecute(
        """INSERT INTO math_calibration_snapshots
           (guild_id, scope_type, brier_score, sample_size, variance_scale, reliability_bins_json)
           VALUES (NULL, 'global', $1, $2, $3, $4::jsonb)""",
        (round(brier_val, 4), len(preds), v_scale, json.dumps([])),
    )
    db.query_cache.invalidate_table("math_calibration_snapshots")
    return {"sample_size": len(preds), "brier_score": round(brier_val, 4), "variance_scale": v_scale}


async def run_zombie_hazard_scan(
    bot: Optional[discord.Client] = None,
    *,
    hazard_threshold: float = 0.65,
    now_utc: Optional[datetime] = None,
) -> int:
    """
    Feature 122 / 133: Scan active tasks using Kaplan–Meier & Weibull 48h hazard risk.
    Emits `math.zombie_risk` into `native_flow.event_bus` for high-risk tasks once per day.
    """
    if getattr(db, "_pool", None) is None and not hasattr(db.afetchall, "assert_called"):
        return 0

    now = now_utc or datetime.now(timezone.utc)
    rows = await db.afetchall(
        """SELECT task_id, task, guild_id, project_id, owner_id, priority, status, created_at, completed_at
           FROM tasks
           WHERE is_deleted = FALSE
             AND COALESCE(is_private, FALSE) = FALSE
             AND status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked', 'Completed')
           ORDER BY updated_at DESC
           LIMIT 400""",
        (),
    )
    if not rows:
        return 0

    obs: list[tuple[float, bool]] = []
    open_list: list[dict[str, Any]] = []
    for r in rows:
        c_dt = r.get("created_at")
        if not isinstance(c_dt, datetime):
            continue
        c_dt = c_dt if c_dt.tzinfo else c_dt.replace(tzinfo=timezone.utc)
        st = str(r.get("status") or "Pending")
        if st == "Completed" and isinstance(r.get("completed_at"), datetime):
            e_dt = r["completed_at"]
            e_dt = e_dt if e_dt.tzinfo else e_dt.replace(tzinfo=timezone.utc)
            obs.append((max(0.5, (e_dt - c_dt).total_seconds() / 3600.0), True))
        elif st in ("Pending", "In_Progress", "In_Review", "Blocked"):
            age_h = max(0.5, (now - c_dt).total_seconds() / 3600.0)
            obs.append((age_h, False))
            open_list.append({**dict(r), "age_hours": age_h})

    surv = await asyncio.to_thread(kaplan_meier_survival, obs)
    candidates: list[tuple[dict[str, Any], int, Optional[str], float, float]] = []
    for item in open_list:
        _, risk_48h = weibull_hazard_risk(
            item["age_hours"],
            horizon_hours=48.0,
            beta=surv.weibull_shape_beta,
            eta=surv.weibull_scale_eta,
        )
        if risk_48h < hazard_threshold:
            continue
        tid = int(item["task_id"])
        gid = str(item["guild_id"]) if item.get("guild_id") else None
        candidates.append((item, tid, gid, risk_48h, round(1.0 - risk_48h, 4)))

    if not candidates:
        return 0

    to_emit: list[tuple[dict[str, Any], int, Optional[str], float, float]] = []
    if getattr(db, "_pool", None) is not None:
        inserted_rows = await db.afetchall(
            """INSERT INTO math_hazard_alerts (task_id, guild_id, hazard_48h, survival_prob, emitted_date)
               SELECT u.task_id, u.guild_id, u.hazard_48h, u.survival_prob, CURRENT_DATE
               FROM UNNEST($1::int[], $2::text[], $3::double precision[], $4::double precision[])
                    AS u(task_id, guild_id, hazard_48h, survival_prob)
               ON CONFLICT (task_id, emitted_date) DO NOTHING
               RETURNING task_id""",
            (
                [c[1] for c in candidates],
                [c[2] for c in candidates],
                [c[3] for c in candidates],
                [c[4] for c in candidates],
            ),
        )
        inserted_tids = {int(r["task_id"]) for r in (inserted_rows or [])}
        to_emit = [c for c in candidates if c[1] in inserted_tids]
    else:
        for cand in candidates:
            _, tid, gid, risk_48h, surv_p = cand
            inserted = await db.afetchone(
                """INSERT INTO math_hazard_alerts (task_id, guild_id, hazard_48h, survival_prob, emitted_date)
                   VALUES ($1, $2, $3, $4, CURRENT_DATE)
                   ON CONFLICT (task_id, emitted_date) DO NOTHING
                   RETURNING alert_id""",
                (tid, gid, risk_48h, surv_p),
            )
            if inserted:
                to_emit.append(cand)

    emitted = 0
    for item, tid, gid, risk_48h, _ in to_emit:
        emitted += 1
        try:
            from native_flow.event_bus import emit_internal_event
            await emit_internal_event(
                bot,
                "math.zombie_risk",
                {
                    "task_id": tid,
                    "task": str(item.get("task") or ""),
                    "owner_id": str(item.get("owner_id") or ""),
                    "priority": int(item.get("priority") or 0),
                    "hazard_48h": risk_48h,
                    "age_hours": round(item["age_hours"], 1),
                },
                guild_id=gid,
                owner_id=str(item.get("owner_id") or "") or None,
                dedup_key=f"zombie:{tid}:{now.strftime('%Y-%m-%d')}",
            )
        except Exception as exc:
            log.debug("math.zombie_risk emit skipped: %s", exc)
    return emitted


async def run_wiki_staleness_radar(bot: Optional[discord.Client] = None) -> int:
    """Feature 115 / 133: Detect stale Wiki docs (Ebbinghaus R(t) < 0.50) and emit `math.wiki_stale`."""
    if getattr(db, "_pool", None) is None and not hasattr(db.afetchall, "assert_called"):
        return 0
    now = datetime.now(timezone.utc)
    rows = await db.afetchall(
        """SELECT d.slug, d.title, d.project_id, d.updated_at, p.guild_id
           FROM project_documents d
           JOIN projects p ON p.project_id = d.project_id
           LIMIT 200""",
        (),
    )
    doc_items = []
    for r in rows or []:
        u_dt = r.get("updated_at")
        if not isinstance(u_dt, datetime):
            continue
        u_dt = u_dt if u_dt.tzinfo else u_dt.replace(tzinfo=timezone.utc)
        doc_items.append({
            "slug": str(r["slug"]),
            "title": str(r.get("title") or r["slug"]),
            "project_id": int(r["project_id"]),
            "guild_id": str(r["guild_id"]) if r.get("guild_id") else None,
            "age_days": (now - u_dt).total_seconds() / 86400.0,
        })
    stale = detect_stale_wiki_docs(doc_items, threshold=0.50)
    for d in stale[:15]:
        try:
            from native_flow.event_bus import emit_internal_event
            await emit_internal_event(
                bot,
                "math.wiki_stale",
                d,
                guild_id=d.get("guild_id"),
                dedup_key=f"stale:{d['project_id']}:{d['slug']}:{now.strftime('%Y-W%W')}",
            )
        except Exception:
            pass
    return len(stale)
