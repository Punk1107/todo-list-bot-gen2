"""
native_flow/engine.py — Core NativeFlow DAG Execution Engine
(Gen 6.0 Features 73–96).

Capabilities:
  - Topological + Branch-Aware Item-Stream execution
  - Per-node Retry with Exponential Backoff + Full Jitter (Feature 81)
  - continue_on_fail Error Port routing + Dedicated Error-Trigger Workflow + DLQ (Feature 81)
  - Saga Pattern Reverse-Topological Compensating Rollback (Feature 93)
  - Durable Suspend & Resume across Bot Restarts (Feature 78)
  - Dry-Run Step Debugger with Zero DB Side Effects (Feature 82)
  - Live Pin-Data Regression Assertion Runner (Feature 96)
  - Circuit Breaker (Closed -> Open after 5 consecutive failures -> Half-Open auto-probe) (Feature 88)
  - Streaming P² Per-Node Telemetry Recording (Feature 90)
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import random
import time
import uuid
from typing import Any, Optional

import discord

from native_flow.math_nodes import flow_telemetry
from native_flow.models import (
    CIRCUIT_BREAKER_THRESHOLD,
    MAX_HOP_COUNT,
    RunResult,
    TraceStep,
    WorkflowDef,
)
from native_flow.nodes import (
    CompensationRecord,
    ExecutionContext,
    NodeOutput,
    execute_node,
    run_compensation,
)
from native_flow.sandbox import evaluate_expression
from native_flow.validator import check_runtime_manifest, validate_workflow

log = logging.getLogger(__name__)


def _full_jitter_delay_sec(attempt: int, base_ms: int) -> float:
    """Exponential Backoff with Full Jitter: random(0, min(5000ms, base * 2^attempt))."""
    cap_ms = min(5000.0, float(base_ms) * (2 ** max(0, attempt)))
    return random.uniform(0.0, cap_ms) / 1000.0


async def execute_workflow(
    wf: WorkflowDef,
    *,
    items: Optional[list[dict[str, Any]]] = None,
    bot: Optional[discord.Client] = None,
    trigger_type: str = "manual",
    correlation_id: Optional[str] = None,
    hop_count: int = 0,
    call_depth: int = 0,
    dry_run: bool = False,
    start_from_node: Optional[str] = None,
    resume_port: str = "main",
    resume_items: Optional[list[dict[str, Any]]] = None,
    resume_node_outputs: Optional[dict[str, list[dict[str, Any]]]] = None,
    assertions: Optional[list[dict[str, Any]]] = None,
    persist_run: bool = True,
    prefetched_static_data: Optional[dict[str, Any]] = None,
) -> RunResult:
    """Execute ``wf`` from start (or resume from a suspended node) and return ``RunResult``."""
    t_start = time.perf_counter()
    corr_id = correlation_id or uuid.uuid4().hex[:16]

    if hop_count > MAX_HOP_COUNT:
        return RunResult(
            run_id=None,
            workflow_id=wf.workflow_id,
            status="failed",
            correlation_id=corr_id,
            hop_count=hop_count,
            error_message=f"Causal loop protection blocked run (hop_count={hop_count} > {MAX_HOP_COUNT}).",
        )

    v_report = validate_workflow(wf)
    if not v_report.valid:
        return RunResult(
            run_id=None,
            workflow_id=wf.workflow_id,
            status="failed",
            correlation_id=corr_id,
            hop_count=hop_count,
            error_message="; ".join(v_report.errors),
        )

    from native_flow import store as nf_store

    initial_items = list(items) if items is not None else [{}]
    static_data: dict[str, Any] = {}
    if not dry_run and wf.workflow_id > 0:
        if prefetched_static_data is not None:
            static_data = dict(prefetched_static_data)
        else:
            try:
                static_data = await nf_store.load_all_static_data(wf.workflow_id)
            except Exception:
                static_data = {}

    run_id: Optional[int] = None
    if persist_run and wf.workflow_id > 0:
        try:
            run_id = await nf_store.create_run_record(
                workflow_id=wf.workflow_id,
                guild_id=wf.guild_id,
                trigger_type=trigger_type,
                correlation_id=corr_id,
                hop_count=hop_count,
                is_dry_run=dry_run,
                input_items=initial_items,
            )
        except Exception as exc:
            log.debug("Could not persist run start record: %s", exc)

    ctx = ExecutionContext(
        workflow=wf,
        bot=bot,
        correlation_id=corr_id,
        hop_count=hop_count,
        call_depth=call_depth,
        dry_run=dry_run,
        trigger_payload=dict(initial_items[0]) if initial_items else {},
        static_data=static_data,
        node_outputs=dict(resume_node_outputs or {}),
        run_id=run_id,
    )

    node_map = wf.node_map()
    outgoing: dict[str, list[tuple[str, str, str]]] = {n.id: [] for n in wf.nodes}
    in_deg_total: dict[str, int] = {n.id: 0 for n in wf.nodes}
    for e in wf.edges:
        outgoing[e.source].append((e.source_port, e.target, e.target_port))
        in_deg_total[e.target] = in_deg_total.get(e.target, 0) + 1

    # Map node_id -> {source_id: items}
    incoming_queue: dict[str, dict[str, list[dict[str, Any]]]] = {}
    active_nodes: set[str] = set()

    if start_from_node:
        # Resuming after a Wait / Approval Gate -> push resume_items along ``resume_port``
        res_payload = list(resume_items) if resume_items is not None else initial_items
        ctx.node_outputs[start_from_node] = res_payload
        for src_port, tgt_id, _ in outgoing.get(start_from_node, []):
            if src_port == resume_port or (resume_port == "main" and src_port == "main"):
                incoming_queue.setdefault(tgt_id, {})[f"{start_from_node}:{src_port}"] = res_payload
                active_nodes.add(tgt_id)
    else:
        roots = [n.id for n in wf.nodes if in_deg_total.get(n.id, 0) == 0]
        for r_id in roots:
            incoming_queue.setdefault(r_id, {})["__trigger__"] = initial_items
            active_nodes.add(r_id)

    trace: list[TraceStep] = []
    compensations: list[CompensationRecord] = []
    final_items: list[dict[str, Any]] = list(initial_items)
    status = "completed"
    error_message: Optional[str] = None
    suspended_node_id: Optional[str] = None
    suspend_id: Optional[int] = None
    compensated_nodes: list[str] = []

    for nid in v_report.topo_order:
        if nid not in active_nodes:
            continue
        node = node_map[nid]
        in_by_src = incoming_queue.get(nid, {})
        merged_in = [x for lst in in_by_src.values() for x in lst]

        n_start = time.perf_counter()
        node_out: Optional[NodeOutput] = None
        last_err: Optional[Exception] = None
        attempts = 0

        for attempt in range(node.retry_max + 1):
            attempts = attempt + 1
            try:
                node_out = await execute_node(node, merged_in, ctx, incoming_by_port=in_by_src)
                last_err = None
                break
            except Exception as exc:
                last_err = exc
                if attempt < node.retry_max:
                    delay_s = _full_jitter_delay_sec(attempt, node.retry_base_ms)
                    await asyncio.sleep(delay_s)

        dur_ms = (time.perf_counter() - n_start) * 1000.0
        if wf.workflow_id > 0:
            flow_telemetry.record(wf.workflow_id, nid, dur_ms, is_error=(last_err is not None))

        if last_err is not None:
            err_str = f"{type(last_err).__name__}: {last_err}"
            trace.append(
                TraceStep(
                    node_id=nid,
                    node_name=node.name,
                    kind=node.kind,
                    status="error",
                    duration_ms=dur_ms,
                    input_count=len(merged_in),
                    error=err_str,
                    attempts=attempts,
                )
            )
            if node.continue_on_fail:
                err_item = {"error": err_str, "failed_node": nid, "items": merged_in}
                ctx.node_outputs[nid] = [err_item]
                for src_port, tgt_id, _ in outgoing.get(nid, []):
                    if src_port == "error":
                        incoming_queue.setdefault(tgt_id, {})[f"{nid}:error"] = [err_item]
                        active_nodes.add(tgt_id)
                continue

            # Failure without continue_on_fail -> Saga Reverse-Topological Rollback + DLQ + Error Workflow
            error_message = f"Node '{node.name}' ({nid}) failed: {err_str}"
            if compensations:
                for rec in reversed(compensations):
                    ok = await run_compensation(rec, ctx)
                    if ok:
                        compensated_nodes.append(rec.node_id)
                status = "compensated"
            else:
                status = "failed"

            if not dry_run and wf.workflow_id > 0:
                try:
                    if trigger_type != "dlq_auto_retry":
                        await nf_store.enqueue_dlq(
                            workflow_id=wf.workflow_id,
                            run_id=run_id,
                            guild_id=wf.guild_id,
                            failed_node_id=nid,
                            payload_items=merged_in,
                            error_message=error_message,
                        )
                    await nf_store.record_workflow_failure(
                        wf.workflow_id, threshold=CIRCUIT_BREAKER_THRESHOLD
                    )
                except Exception as dlq_exc:
                    log.debug("DLQ / circuit update skipped: %s", dlq_exc)

                # Trigger dedicated Error-Trigger Workflow if configured (Feature 81)
                if wf.error_workflow_id and wf.error_workflow_id != wf.workflow_id and hop_count < MAX_HOP_COUNT:
                    try:
                        err_wf = await nf_store.get_workflow(wf.error_workflow_id)
                        if (
                            err_wf
                            and err_wf.status == "active"
                            and err_wf.guild_id == wf.guild_id
                            and (wf.guild_id is not None or err_wf.owner_id == wf.owner_id)
                        ):
                            await execute_workflow(
                                err_wf,
                                items=[{"source_workflow_id": wf.workflow_id, "failed_node": nid, "error": error_message}],
                                bot=bot,
                                trigger_type="error_trigger",
                                correlation_id=corr_id,
                                hop_count=hop_count + 1,
                                dry_run=False,
                            )
                    except Exception as ew_exc:
                        log.debug("Error workflow trigger failed: %s", ew_exc)
            break

        assert node_out is not None
        if node_out.compensation is not None:
            compensations.append(node_out.compensation)

        # Feature 78: Durable Suspension (Wait / Approval Gate)
        if node_out.suspend is not None:
            status = "suspended"
            suspended_node_id = nid
            trace.append(
                TraceStep(
                    node_id=nid,
                    node_name=node.name,
                    kind=node.kind,
                    status="suspended",
                    duration_ms=dur_ms,
                    input_count=len(merged_in),
                    attempts=attempts,
                )
            )
            if not dry_run and wf.workflow_id > 0 and run_id is not None:
                try:
                    suspend_id = await nf_store.create_suspended_run(
                        run_id=run_id,
                        workflow_id=wf.workflow_id,
                        guild_id=wf.guild_id,
                        node_id=nid,
                        suspend_type=node_out.suspend.suspend_type,
                        resume_at=node_out.suspend.resume_at,
                        context_data={
                            "items": merged_in,
                            "node_outputs": ctx.node_outputs,
                            "correlation_id": corr_id,
                            "hop_count": hop_count,
                        },
                        approval_state=node_out.suspend.approval_state,
                    )
                    # Post Approval Gate Embed if channel_id configured and bot connected
                    if (
                        node_out.suspend.suspend_type in ("approval", "quorum")
                        and bot is not None
                        and suspend_id
                    ):
                        await _post_approval_gate_message(bot, wf, suspend_id, node_out.suspend.approval_state)
                except Exception as susp_exc:
                    log.warning("Failed to persist suspended run: %s", susp_exc)
            break

        # Normal completion -> route outputs to connected downstream ports
        if node.kind == "split_in_batches":
            all_out = list(node_out.ports.get("main", []))
        else:
            all_out = [x for lst in node_out.ports.values() for x in lst]
        ctx.node_outputs[nid] = all_out
        if all_out:
            final_items = all_out

        trace.append(
            TraceStep(
                node_id=nid,
                node_name=node.name,
                kind=node.kind,
                status="ok",
                duration_ms=dur_ms,
                input_count=len(merged_in),
                output_ports={p: len(lst) for p, lst in node_out.ports.items()},
                output_preview=all_out[:2],
                attempts=attempts,
            )
        )

        for src_port, tgt_id, _ in outgoing.get(nid, []):
            port_items = node_out.ports.get(src_port)
            if port_items:
                incoming_queue.setdefault(tgt_id, {})[f"{nid}:{src_port}"] = port_items
                active_nodes.add(tgt_id)

    total_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
    final_status = "dry_run" if (dry_run and status == "completed") else status

    # Feature 96: Evaluate Regression Assertions if supplied
    assertion_results: list[dict[str, Any]] = []
    for asrt in assertions or []:
        expr = str(asrt.get("expr") or "")
        if not expr:
            continue
        try:
            passed = bool(
                evaluate_expression(
                    expr,
                    item=final_items[0] if final_items else {},
                    nodes=ctx.node_outputs,
                    trigger=ctx.trigger_payload,
                    variables=ctx.variables,
                    static_data=ctx.static_data,
                )
            )
            assertion_results.append({"expr": expr, "passed": passed, "error": None})
        except Exception as a_exc:
            assertion_results.append({"expr": expr, "passed": False, "error": str(a_exc)})

    if persist_run and run_id is not None:
        try:
            await nf_store.finish_run_record(
                run_id=run_id,
                status=final_status,
                output_items=final_items,
                trace_steps=[s.to_dict() for s in trace],
                error_message=error_message,
            )
            if not dry_run and final_status == "completed" and wf.workflow_id > 0:
                await nf_store.record_workflow_success(wf.workflow_id)
        except Exception as fin_exc:
            log.debug("Could not persist run finish record: %s", fin_exc)

    return RunResult(
        run_id=run_id,
        workflow_id=wf.workflow_id,
        status=final_status,
        correlation_id=corr_id,
        hop_count=hop_count,
        trace=trace,
        node_outputs=ctx.node_outputs,
        final_items=final_items,
        suspended_node_id=suspended_node_id,
        suspend_id=suspend_id,
        compensated_nodes=compensated_nodes,
        error_message=error_message,
        total_ms=total_ms,
        assertion_results=assertion_results,
    )


async def _post_approval_gate_message(
    bot: discord.Client,
    wf: WorkflowDef,
    suspend_id: int,
    approval_state: dict[str, Any],
) -> None:
    """Post an interactive Persistent Approval Gate embed to Discord."""
    cid = str(approval_state.get("channel_id") or "")
    if not cid.isdigit():
        return
    check_runtime_manifest(wf.manifest, channel_id=cid)
    ch = bot.get_channel(int(cid))
    if not ch or not hasattr(ch, "send"):
        return
    ch_guild = getattr(ch, "guild", None)
    if wf.guild_id is None:
        if not (
            isinstance(ch, discord.DMChannel)
            and ch.recipient is not None
            and str(ch.recipient.id) == str(wf.owner_id)
        ):
            raise PermissionError("Personal workflow can only post approval gates to its owner's DM channel.")
    else:
        if ch_guild is None or str(ch_guild.id) != str(wf.guild_id):
            raise PermissionError("Cross-guild approval channel send blocked.")
    from native_flow.views import PersistentApprovalView
    quorum_n = int(approval_state.get("quorum_n") or 1)
    role_id = str(approval_state.get("role_id") or "")
    role_ping = f"<@&{role_id}> " if role_id.isdigit() else ""
    emb = discord.Embed(
        title=f"⏸️ Approval Gate — {wf.name} (#{wf.workflow_id})",
        description=(
            f"{approval_state.get('prompt', 'Approval required to continue workflow.')}\n\n"
            f"**Quorum Required:** `{quorum_n}` approval(s) · **Suspend ID:** `#{suspend_id}`"
        )[:4096],
        color=0xFEE75C,
        timestamp=datetime.now(timezone.utc),
    )
    view = PersistentApprovalView(suspend_id=suspend_id)
    msg = await ch.send(content=role_ping or None, embed=emb, view=view)
    from native_flow import store as nf_store
    approval_state["message_id"] = str(msg.id)
    await nf_store.update_approval_state(suspend_id, approval_state)
