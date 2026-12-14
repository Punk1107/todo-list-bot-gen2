"""
native_flow/event_bus.py — Webhook-Free Internal Event Bus & Pub/Sub Signal Dispatcher
(Gen 6.0 Features 74, 88, 91, 95).

Connects Discord Gateway Events, Internal Bot Events, and Named Pub/Sub Signals
to active NativeFlow DAG workflows while enforcing:
  - Causal Loop Protection (correlation_id + hop_count <= 4)
  - O(1) Bloom Filter Event Deduplication (Feature 88 / 117)
  - 3-Tier Priority Execution Routing (P0 Realtime immediate, P1 Standard, P2 Background)
  - Guild Business-Hours Deferral for non-urgent workflows (Feature 95)
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import re
import uuid
from typing import Any, Optional

import discord

from core.database import db
from native_flow.math_nodes import bloom_dedup
from native_flow.models import MAX_HOP_COUNT, WorkflowDef
from native_flow.sandbox import SandboxSecurityError, validate_safe_regex

log = logging.getLogger(__name__)

_BG_TASKS: set[asyncio.Task[Any]] = set()
_BG_SEM: Optional[asyncio.Semaphore] = None


def _get_bg_sem() -> asyncio.Semaphore:
    global _BG_SEM
    if _BG_SEM is None:
        _BG_SEM = asyncio.Semaphore(8)
    return _BG_SEM


def _trigger_matches(node_cfg: dict[str, Any], event_type: str, payload: dict[str, Any]) -> bool:
    """Check whether a workflow's trigger node configuration matches an incoming event."""
    expected = str(node_cfg.get("event") or node_cfg.get("topic") or "").strip().lower()
    if expected and expected != "*" and expected != event_type.lower():
        # Support wildcard prefix matching like 'signal.release.*'
        if expected.endswith(".*"):
            if not event_type.lower().startswith(expected[:-1]):
                return False
        else:
            return False

    # Optional Discord channel / regex / emoji / role filters
    req_channel = str(node_cfg.get("channel_id") or "").strip()
    if req_channel and str(payload.get("channel_id") or "") != req_channel:
        return False

    req_regex = str(node_cfg.get("regex") or "").strip()
    if req_regex:
        content = str(payload.get("content") or payload.get("task") or "")
        try:
            pat, txt = validate_safe_regex(req_regex, content)
            if not re.search(pat, txt):
                return False
        except (re.error, SandboxSecurityError):
            return False

    req_emoji = str(node_cfg.get("emoji") or "").strip()
    if req_emoji and str(payload.get("emoji") or "") != req_emoji:
        return False

    return True


def _workflow_matches_event(wf: WorkflowDef, trigger_kind: str, event_type: str, payload: dict[str, Any]) -> bool:
    for n in wf.nodes:
        if n.kind == trigger_kind and _trigger_matches(n.config or {}, event_type, payload):
            return True
    return False


async def dispatch_event(
    bot: Optional[discord.Client],
    *,
    trigger_kind: str,
    event_type: str,
    guild_id: Optional[str],
    payload: dict[str, Any],
    owner_id: Optional[str] = None,
    correlation_id: Optional[str] = None,
    hop_count: int = 0,
    dedup_key: Optional[str] = None,
) -> int:
    """
    Match active workflows in ``guild_id`` and execute immediately (P0/P1) or enqueue
    into ``workflow_exec_queue`` (P2 or Business-Hours-Only outside business hours).
    Returns number of matched workflows triggered or queued.
    """
    if getattr(db, "_pool", None) is None and not hasattr(db.afetchall, "assert_called"):
        return 0
    if hop_count > MAX_HOP_COUNT:
        log.warning("Causal loop guard dropped event %s (hop_count=%d)", event_type, hop_count)
        return 0
    if guild_id is None and not owner_id:
        return 0

    corr_id = correlation_id or uuid.uuid4().hex[:16]
    if dedup_key:
        scope_key = str(guild_id) if guild_id is not None else f"user:{owner_id}"
        if bloom_dedup.seen_or_add(f"{event_type}:{scope_key}:{dedup_key}"):
            log.debug("Bloom filter suppressed duplicate event %s (%s)", event_type, dedup_key)
            return 0

    from native_flow import engine as nf_engine, store as nf_store

    workflows = await nf_store.list_active_workflows_cached(guild_id, owner_id=owner_id)
    if not workflows:
        return 0
    matched = [w for w in workflows if _workflow_matches_event(w, trigger_kind, event_type, payload)]
    if not matched:
        return 0

    now_utc = datetime.now(timezone.utc)
    count = 0
    for wf in matched:
        # Check Business-Hours deferral for non-P0 workflows (Feature 95)
        defer_until: Optional[datetime] = None
        if wf.business_hours_only and wf.priority_tier > 0 and guild_id:
            try:
                from automation import business_hours as bh, engine as auto_engine
                bh_cfg = await auto_engine.get_guild_business_hours(str(guild_id))
                if bh_cfg and not bh.is_business_time(now_utc, bh_cfg):
                    defer_until = bh.shift_to_next_business_day(now_utc, bh_cfg)
            except Exception:
                pass

        if defer_until is not None or wf.priority_tier >= 2:
            await nf_store.enqueue_priority_job(
                workflow_id=wf.workflow_id,
                guild_id=wf.guild_id,
                priority_tier=wf.priority_tier,
                trigger_type=event_type,
                payload_items=[payload],
                correlation_id=corr_id,
                hop_count=hop_count,
                not_before=defer_until or now_utc,
            )
            count += 1
            continue

        # P0 Realtime / P1 Standard -> execute immediately
        await nf_engine.execute_workflow(
            wf,
            items=[payload],
            bot=bot,
            trigger_type=event_type,
            correlation_id=corr_id,
            hop_count=hop_count,
        )
        count += 1
    return count


async def emit_internal_event(
    bot: Optional[discord.Client],
    event_type: str,
    payload: dict[str, Any],
    *,
    guild_id: Optional[str] = None,
    owner_id: Optional[str] = None,
    correlation_id: Optional[str] = None,
    hop_count: int = 0,
    dedup_key: Optional[str] = None,
) -> int:
    """Safe non-blocking helper for internal bot services (tasks, sprints, SLA, kudos, etc.)."""
    try:
        return await dispatch_event(
            bot,
            trigger_kind="trigger_event",
            event_type=event_type,
            guild_id=guild_id,
            owner_id=owner_id,
            payload={**payload, "event_type": event_type},
            correlation_id=correlation_id,
            hop_count=hop_count,
            dedup_key=dedup_key,
        )
    except Exception as exc:
        log.debug("emit_internal_event(%s) error: %s", event_type, exc)
        return 0


def fire_internal_event_bg(
    bot: Optional[discord.Client],
    event_type: str,
    payload: dict[str, Any],
    *,
    guild_id: Optional[str] = None,
    owner_id: Optional[str] = None,
    dedup_key: Optional[str] = None,
) -> None:
    """Schedule ``emit_internal_event`` on the running asyncio loop without blocking callers."""
    if getattr(db, "_pool", None) is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    async def _run_guarded() -> None:
        async with _get_bg_sem():
            await emit_internal_event(
                bot, event_type, payload, guild_id=guild_id, owner_id=owner_id, dedup_key=dedup_key
            )

    task = loop.create_task(_run_guarded())
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)


async def emit_signal(
    bot: Optional[discord.Client],
    *,
    guild_id: Optional[str],
    topic: str,
    payload: dict[str, Any],
    owner_id: Optional[str] = None,
    source_workflow_id: Optional[int] = None,
    correlation_id: Optional[str] = None,
    hop_count: int = 0,
) -> int:
    """
    Feature 91: Webhook-Free Internal Pub/Sub Signal Bus.
    Persists the named signal in ``workflow_signals`` and fans out many-to-many to all
    active workflows in ``guild_id`` listening on ``topic``.
    """
    corr_id = correlation_id or uuid.uuid4().hex[:16]
    if hop_count > MAX_HOP_COUNT:
        log.warning("Signal '%s' blocked by causal loop guard (hop_count=%d)", topic, hop_count)
        return 0
    if guild_id is None and not owner_id:
        return 0

    try:
        await db.aexecute(
            """INSERT INTO workflow_signals
               (guild_id, topic, payload_json, source_workflow_id, correlation_id, hop_count)
               VALUES ($1, $2, $3::jsonb, $4, $5, $6)""",
            (
                str(guild_id) if guild_id else None,
                topic[:120],
                json.dumps(payload, default=str),
                int(source_workflow_id) if source_workflow_id else None,
                corr_id,
                int(hop_count),
            ),
        )
    except Exception as exc:
        log.debug("workflow_signals insert skipped: %s", exc)

    return await dispatch_event(
        bot,
        trigger_kind="trigger_signal",
        event_type=topic,
        guild_id=guild_id,
        owner_id=owner_id,
        payload={**payload, "_signal_topic": topic, "_source_workflow_id": source_workflow_id},
        correlation_id=corr_id,
        hop_count=hop_count,
    )
