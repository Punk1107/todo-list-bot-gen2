"""
native_flow/nodes.py — Complete Node Execution Library for NativeFlow DAG Engine
(Gen 6.0 Features 75, 76, 78, 79, 80, 83, 91, 93, 94).

Every node consumes an Item Stream ``list[dict]`` and returns ``NodeOutput`` mapping
output port names (``main``, ``true``, ``false``, ``case_0..7``, ``fallback``, ``error``,
``approved``, ``rejected``, ``timeout``) to item lists, plus optional durable suspension
or Saga compensation records.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import logging
import math
import re
from typing import Any, Optional

import discord

from core.database import db
from monitoring.profiler import AIMDController
from native_flow.math_nodes import (
    debounce_coalescer,
    hungarian_assign,
    run_utility_op,
    token_bucket,
)
from native_flow.models import MAX_SUBFLOW_DEPTH, NodeDef, WorkflowDef
from native_flow.sandbox import evaluate_expression, render_sandbox_value, validate_safe_regex
from native_flow.validator import check_runtime_manifest
from search_recommendation.adaptive_weights import compute_wsjf_score

log = logging.getLogger(__name__)

# Feature 94 / 118: AIMD-governed adaptive concurrency controller for Parallel Map-Reduce
_parallel_aimd = AIMDController(initial_cwnd=8.0, min_cwnd=2.0, max_cwnd=24.0)


@dataclass
class ExecutionContext:
    workflow: WorkflowDef
    bot: Optional[discord.Client]
    correlation_id: str
    hop_count: int = 0
    call_depth: int = 0
    dry_run: bool = False
    trigger_payload: dict[str, Any] = field(default_factory=dict)
    variables: dict[str, Any] = field(default_factory=dict)
    static_data: dict[str, Any] = field(default_factory=dict)
    node_outputs: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    run_id: Optional[int] = None


@dataclass
class SuspendSpec:
    suspend_type: str                 # timer | approval | quorum
    resume_at: Optional[datetime]
    approval_state: dict[str, Any] = field(default_factory=dict)


@dataclass
class CompensationRecord:
    node_id: str
    action: dict[str, Any]
    created_ref: dict[str, Any] = field(default_factory=dict)


@dataclass
class NodeOutput:
    ports: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    suspend: Optional[SuspendSpec] = None
    compensation: Optional[CompensationRecord] = None


# ── Condition Evaluator (Feature 75: IF / Switch / Filter / Router) ───────────

def eval_rule_condition(
    cond: dict[str, Any],
    item: dict[str, Any],
    ctx: ExecutionContext,
) -> bool:
    """
    Evaluate a structured condition (supports nested AND/OR/NOT, numeric comparisons,
    regex, contains, in_list, is_empty, and direct AST expression ``expr``).
    """
    if not cond:
        return True

    if "and" in cond:
        return all(eval_rule_condition(sub, item, ctx) for sub in cond["and"])
    if "or" in cond:
        return any(eval_rule_condition(sub, item, ctx) for sub in cond["or"])
    if "not" in cond:
        return not eval_rule_condition(cond["not"], item, ctx)

    if "expr" in cond:
        return bool(
            evaluate_expression(
                str(cond["expr"]),
                item=item,
                nodes=ctx.node_outputs,
                trigger=ctx.trigger_payload,
                variables=ctx.variables,
                static_data=ctx.static_data,
            )
        )

    field_name = str(cond.get("field") or "")
    op = str(cond.get("op") or "eq").strip().lower()
    lhs = item.get(field_name) if field_name else None
    rhs = render_sandbox_value(
        cond.get("value"),
        item=item,
        nodes=ctx.node_outputs,
        trigger=ctx.trigger_payload,
        variables=ctx.variables,
        static_data=ctx.static_data,
    )

    if op == "is_empty":
        return lhs is None or lhs == "" or lhs == [] or lhs == {}
    if op == "not_empty":
        return not (lhs is None or lhs == "" or lhs == [] or lhs == {})
    if op == "eq":
        return lhs == rhs or str(lhs) == str(rhs)
    if op == "ne":
        return lhs != rhs and str(lhs) != str(rhs)
    if op in ("gt", "gte", "lt", "lte"):
        try:
            a, b = float(lhs), float(rhs)
        except (TypeError, ValueError):
            return False
        if op == "gt":
            return a > b
        if op == "gte":
            return a >= b
        if op == "lt":
            return a < b
        return a <= b
    if op == "contains":
        return str(rhs).lower() in str(lhs or "").lower()
    if op == "in_list":
        vals = rhs if isinstance(rhs, (list, tuple, set)) else [x.strip() for x in str(rhs or "").split(",")]
        return lhs in vals or str(lhs) in [str(v) for v in vals]
    if op == "regex":
        pat, txt = validate_safe_regex(rhs, lhs)
        return bool(re.search(pat, txt))
    return False


# ── Main Node Dispatcher ──────────────────────────────────────────────────────

async def execute_node(
    node: NodeDef,
    items: list[dict[str, Any]],
    ctx: ExecutionContext,
    *,
    incoming_by_port: Optional[dict[str, list[dict[str, Any]]]] = None,
) -> NodeOutput:
    """Execute one node in the NativeFlow DAG."""
    kind = node.kind
    cfg = node.config or {}

    # ── Triggers pass initial payload stream straight through ──
    if kind.startswith("trigger_"):
        return NodeOutput(ports={"main": list(items) if items else [dict(ctx.trigger_payload)]})

    # ── Feature 75: Branching Logic Nodes (IF / Switch / Filter / Router) ──
    if kind == "if":
        t_items: list[dict[str, Any]] = []
        f_items: list[dict[str, Any]] = []
        cond = cfg.get("condition") or cfg
        for it in items:
            if eval_rule_condition(cond, it, ctx):
                t_items.append(it)
            else:
                f_items.append(it)
        ports: dict[str, list[dict[str, Any]]] = {}
        if t_items:
            ports["true"] = t_items
        if f_items:
            ports["false"] = f_items
        return NodeOutput(ports=ports)

    if kind in ("switch", "router"):
        field_name = str(cfg.get("field") or "priority")
        cases: list[Any] = list(cfg.get("cases") or [])[:8]
        out_ports: dict[str, list[dict[str, Any]]] = {}
        for it in items:
            matched_port = "fallback"
            val = it.get(field_name)
            for idx, case_spec in enumerate(cases):
                if isinstance(case_spec, dict):
                    if eval_rule_condition(case_spec, it, ctx):
                        matched_port = f"case_{idx}"
                        break
                elif val == case_spec or str(val).lower() == str(case_spec).lower():
                    matched_port = f"case_{idx}"
                    break
            out_ports.setdefault(matched_port, []).append(it)
        return NodeOutput(ports=out_ports)

    if kind == "filter":
        cond = cfg.get("condition") or cfg
        kept = [it for it in items if eval_rule_condition(cond, it, ctx)]
        return NodeOutput(ports={"main": kept} if kept else {})

    # ── Feature 84: Flow-Control Nodes (Debounce / Rate-Limit) ──
    if kind == "debounce":
        window_sec = float(cfg.get("window_sec") or 20.0)
        key_tpl = str(cfg.get("key") or f"wf:{ctx.workflow.workflow_id}:{node.id}")
        tenant = ctx.workflow.guild_id or f"user:{ctx.workflow.owner_id}"
        passed: list[dict[str, Any]] = []
        for it in items:
            k = str(render_sandbox_value(key_tpl, item=it, nodes=ctx.node_outputs, trigger=ctx.trigger_payload, variables=ctx.variables, static_data=ctx.static_data))
            scoped_k = f"{tenant}:{ctx.workflow.workflow_id}:{k}"
            ok, suppressed = debounce_coalescer.check(scoped_k, window_sec=window_sec)
            if ok:
                passed.append({**it, "_coalesced_prev": suppressed})
        return NodeOutput(ports={"main": passed} if passed else {})

    if kind == "rate_limit":
        capacity = float(cfg.get("capacity") or 10.0)
        refill = float(cfg.get("refill_per_sec") or 1.0)
        key_tpl = str(cfg.get("key") or f"wf:{ctx.workflow.workflow_id}:{ctx.workflow.guild_id or 'dm'}")
        tenant = ctx.workflow.guild_id or f"user:{ctx.workflow.owner_id}"
        passed = []
        for it in items:
            k = str(render_sandbox_value(key_tpl, item=it, nodes=ctx.node_outputs, trigger=ctx.trigger_payload, variables=ctx.variables, static_data=ctx.static_data))
            scoped_k = f"{tenant}:{ctx.workflow.workflow_id}:{k}"
            if token_bucket.allow(scoped_k, capacity=capacity, refill_per_sec=refill):
                passed.append(it)
        return NodeOutput(ports={"main": passed} if passed else {})

    # ── Feature 76: Item-Stream Transforms (Set / Map / Aggregate / Merge / SplitInBatches) ──
    if kind in ("set", "map"):
        fields_spec = cfg.get("fields") or {}
        keep_existing = bool(cfg.get("keep_existing", kind == "set"))
        out_items: list[dict[str, Any]] = []
        for it in items:
            base = dict(it) if keep_existing else {}
            for k, raw_v in fields_spec.items():
                base[str(k)] = render_sandbox_value(
                    raw_v,
                    item=it,
                    nodes=ctx.node_outputs,
                    trigger=ctx.trigger_payload,
                    variables=ctx.variables,
                    static_data=ctx.static_data,
                )
            out_items.append(base)
        return NodeOutput(ports={"main": out_items})

    if kind == "split_in_batches":
        batch_size = max(1, min(100, int(cfg.get("batch_size") or 5)))
        batches = [
            {"batch_index": i // batch_size, "batch_size": len(items[i : i + batch_size]), "items": items[i : i + batch_size]}
            for i in range(0, len(items), batch_size)
        ]
        return NodeOutput(ports={"main": batches, "batch": batches})

    if kind == "aggregate":
        group_by = cfg.get("group_by")
        metric = str(cfg.get("op") or "count").strip().lower()
        target_field = str(cfg.get("field") or "priority")
        out_field = str(cfg.get("out_field") or f"{metric}_{target_field}")

        groups: dict[Any, list[dict[str, Any]]] = {}
        for it in items:
            gk = it.get(group_by) if group_by else "__all__"
            groups.setdefault(gk, []).append(it)

        agg_rows: list[dict[str, Any]] = []
        for gk, g_items in groups.items():
            nums = []
            for x in g_items:
                try:
                    if x.get(target_field) is not None:
                        nums.append(float(x[target_field]))
                except (TypeError, ValueError):
                    pass
            if metric == "count":
                val: Any = len(g_items)
            elif metric == "sum":
                val = round(sum(nums), 4)
            elif metric == "avg":
                val = round(sum(nums) / len(nums), 4) if nums else 0.0
            elif metric == "min":
                val = min(nums) if nums else None
            elif metric == "max":
                val = max(nums) if nums else None
            elif metric == "concat":
                sep = str(cfg.get("sep") or ", ")
                val = sep.join(str(x.get(target_field, "")) for x in g_items if x.get(target_field) is not None)
            else:
                val = len(g_items)
            row: dict[str, Any] = {"count": len(g_items), out_field: val}
            if group_by:
                row[str(group_by)] = gk
            agg_rows.append(row)
        return NodeOutput(ports={"main": agg_rows})

    if kind == "merge":
        mode = str(cfg.get("mode") or "append").strip().lower()
        join_key = str(cfg.get("join_key") or "task_id")
        sources = list((incoming_by_port or {}).values())
        if len(sources) < 2:
            if mode in ("inner_join", "keep_matches"):
                return NodeOutput(ports={"main": []})
            return NodeOutput(ports={"main": list(items)})
        left_items, right_items = sources[0], sources[1]
        if mode in ("append", "wait_all"):
            merged = [x for src in sources for x in src]
            return NodeOutput(ports={"main": merged})
        if mode in ("inner_join", "keep_matches"):
            right_map = {r.get(join_key): r for r in right_items if join_key in r}
            joined = []
            for l_it in left_items:
                lk = l_it.get(join_key)
                if lk in right_map:
                    joined.append({**l_it, **right_map[lk]} if mode == "inner_join" else dict(l_it))
            return NodeOutput(ports={"main": joined})
        return NodeOutput(ports={"main": list(items)})

    # ── Feature 92: Code-Free Utility Node ──
    if kind == "utility":
        op = str(cfg.get("op") or "sort")
        return NodeOutput(ports={"main": run_utility_op(op, items, cfg)})

    # ── Feature 79 / Math Nodes: WSJF & Hungarian Solver ──
    if kind == "math_wsjf":
        scored = []
        for it in items:
            prio = float(it.get("priority") or 0) / 7.0 * 100.0
            urg = float(it.get("urgency") or 50.0)
            ovd = float(it.get("overdue") or 0.0)
            est = float(it["estimated_hours"]) if it.get("estimated_hours") else None
            wsjf = compute_wsjf_score(prio, urg, ovd, estimated_hours=est)
            scored.append({**it, "wsjf_score": wsjf})
        scored.sort(key=lambda x: -x["wsjf_score"])
        return NodeOutput(ports={"main": scored})

    if kind == "math_hungarian":
        # Match incoming tasks (items) to candidate members with load/skill costs
        candidates: list[dict[str, Any]] = list(cfg.get("candidates") or [])
        if not candidates and items and isinstance(items[0].get("candidates"), list):
            candidates = list(items[0]["candidates"])
        if not candidates or not items:
            return NodeOutput(ports={"main": list(items)})
        cost_matrix: list[list[float]] = []
        for tk in items:
            tk_tags = {t_s.strip().lower() for t_s in str(tk.get("tags") or "").split(",") if t_s.strip()}
            row_costs: list[float] = []
            for cand in candidates:
                load = float(cand.get("load_hours") or 0.0)
                cap = max(1.0, float(cand.get("capacity_hours") or 40.0))
                util_cost = (load / cap) * 10.0
                skills = {s.strip().lower() for s in (cand.get("skills") or [])}
                skill_bonus = -3.0 if (tk_tags and tk_tags & skills) else 0.0
                row_costs.append(round(max(0.0, util_cost + skill_bonus), 3))
            cost_matrix.append(row_costs)
        pairs, total_cost = hungarian_assign(cost_matrix)
        assigned: list[dict[str, Any]] = []
        for r_i, c_i in pairs:
            cand = candidates[c_i]
            assigned.append({
                **items[r_i],
                "assignee_id": str(cand.get("user_id") or cand.get("id") or ""),
                "assignee_name": str(cand.get("name") or ""),
                "assignment_cost": cost_matrix[r_i][c_i],
                "total_assignment_cost": total_cost,
            })
        return NodeOutput(ports={"main": assigned})

    # ── Feature 94: Dynamic Parallel Map-Reduce (Wait-All / Race / Quorum N-of-M) ──
    if kind == "parallel":
        mode = str(cfg.get("mode") or "wait_all").strip().lower()
        branches: list[dict[str, Any]] = list(cfg.get("branches") or [])
        quorum_n = max(1, int(cfg.get("quorum_n") or 1))
        if not branches:
            return NodeOutput(ports={"main": list(items)})

        sem = asyncio.Semaphore(max(1, int(_parallel_aimd.cwnd)))

        async def _eval_branch(b_idx: int, spec: dict[str, Any]) -> dict[str, Any]:
            async with sem:
                delay_ms = float(spec.get("delay_ms") or 0.0)
                if delay_ms > 0:
                    await asyncio.sleep(min(delay_ms, 500.0) / 1000.0)
                expr = spec.get("expr")
                val = (
                    evaluate_expression(
                        str(expr),
                        item=items[0] if items else {},
                        nodes=ctx.node_outputs,
                        trigger=ctx.trigger_payload,
                        variables=ctx.variables,
                        static_data=ctx.static_data,
                    )
                    if expr else spec.get("value", True)
                )
                return {"branch": spec.get("name") or f"branch_{b_idx}", "result": val}

        if mode == "race":
            tasks = [asyncio.create_task(_eval_branch(i, b)) for i, b in enumerate(branches)]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for p_t in pending:
                p_t.cancel()
            winner = next(iter(done)).result()
            _parallel_aimd.observe(10.0, error=False)
            return NodeOutput(ports={"main": [winner]})

        results = await asyncio.gather(*(_eval_branch(i, b) for i, b in enumerate(branches)))
        _parallel_aimd.observe(10.0, error=False)
        if mode == "quorum":
            approved = [r for r in results if bool(r.get("result"))]
            port = "approved" if len(approved) >= quorum_n else "rejected"
            return NodeOutput(ports={port: [{"quorum_met": len(approved) >= quorum_n, "approvals": len(approved), "required": quorum_n, "branches": results}]})
        return NodeOutput(ports={"main": list(results)})

    # ── Feature 78: Durable Wait & Approval Gate Nodes ──
    if kind == "wait":
        delay_mins = float(cfg.get("minutes") or 0) + float(cfg.get("hours") or 0) * 60.0 + float(cfg.get("days") or 0) * 1440.0
        if not math.isfinite(delay_mins):
            raise ValueError("Wait delay must be a finite number.")
        delay_mins = min(max(1.0, delay_mins), 365.0 * 1440.0)
        resume_at = datetime.now(timezone.utc) + timedelta(minutes=delay_mins)
        if ctx.dry_run:
            return NodeOutput(ports={"main": [{**it, "_dry_run_wait_until": resume_at.isoformat()} for it in items]})
        return NodeOutput(
            ports={},
            suspend=SuspendSpec(suspend_type="timer", resume_at=resume_at),
        )

    if kind == "approval":
        timeout_h = float(cfg.get("timeout_hours") or 24.0)
        if not math.isfinite(timeout_h):
            raise ValueError("Approval timeout_hours must be a finite number.")
        timeout_h = min(max(0.1, timeout_h), 720.0)
        quorum_n = max(1, int(cfg.get("quorum_n") or 1))
        resume_at = datetime.now(timezone.utc) + timedelta(hours=timeout_h)
        cid = str(cfg.get("channel_id") or "")
        if cid:
            check_runtime_manifest(ctx.workflow.manifest, channel_id=cid)
            if cid.isdigit() and ctx.bot is not None:
                ch = ctx.bot.get_channel(int(cid))
                if ch is not None:
                    ch_guild = getattr(ch, "guild", None)
                    if ctx.workflow.guild_id is None:
                        if not (
                            isinstance(ch, discord.DMChannel)
                            and ch.recipient is not None
                            and str(ch.recipient.id) == str(ctx.workflow.owner_id)
                        ):
                            raise PermissionError("Personal workflow can only post approval gates to its owner's DM channel.")
                    else:
                        if ch_guild is None or str(ch_guild.id) != str(ctx.workflow.guild_id):
                            raise PermissionError("Cross-guild approval channel send blocked.")
        if ctx.dry_run:
            return NodeOutput(ports={"approved": [{**it, "_dry_run_approved": True} for it in items]})
        return NodeOutput(
            ports={},
            suspend=SuspendSpec(
                suspend_type="quorum" if quorum_n > 1 else "approval",
                resume_at=resume_at,
                approval_state={
                    "channel_id": cid,
                    "role_id": str(cfg.get("role_id") or ""),
                    "prompt": str(render_sandbox_value(cfg.get("prompt") or "Approval required", item=items[0] if items else {}, nodes=ctx.node_outputs, trigger=ctx.trigger_payload, variables=ctx.variables, static_data=ctx.static_data)),
                    "quorum_n": quorum_n,
                    "approvals": [],
                    "rejections": [],
                },
            ),
        )

    # ── Feature 93: Stateful Finite State Machine Transition Node ──
    if kind == "fsm_transition":
        transitions: dict[str, list[str]] = dict(cfg.get("transitions") or {})
        state_key = str(cfg.get("state_key") or "fsm_state")
        target_state = str(cfg.get("to") or "")
        cur_state = str(ctx.static_data.get(state_key) or cfg.get("initial") or "init")
        allowed = transitions.get(cur_state, [])
        if transitions and target_state not in allowed:
            raise ValueError(f"Invalid FSM transition '{cur_state}' -> '{target_state}' (allowed: {allowed}).")
        ctx.static_data[state_key] = target_state
        if not ctx.dry_run and ctx.workflow.workflow_id > 0:
            from native_flow import store as nf_store
            await nf_store.set_static_data(ctx.workflow.workflow_id, state_key, target_state)
        comp = CompensationRecord(
            node_id=node.id,
            action={"type": "restore_static_key", "key": state_key, "prev_value": cur_state},
        )
        return NodeOutput(
            ports={"main": [{**it, "fsm_prev": cur_state, "fsm_state": target_state} for it in items]},
            compensation=comp,
        )

    # ── Feature 83: Scoped Workflow Static Data Node ──
    if kind == "static_data":
        op = str(cfg.get("op") or "get").strip().lower()
        key = str(cfg.get("key") or "watermark")
        if op == "set":
            val = render_sandbox_value(
                cfg.get("value"),
                item=items[0] if items else {},
                nodes=ctx.node_outputs,
                trigger=ctx.trigger_payload,
                variables=ctx.variables,
                static_data=ctx.static_data,
            )
            prev_val = ctx.static_data.get(key)
            ctx.static_data[key] = val
            if not ctx.dry_run and ctx.workflow.workflow_id > 0:
                from native_flow import store as nf_store
                await nf_store.set_static_data(ctx.workflow.workflow_id, key, val)
            return NodeOutput(
                ports={"main": [{**it, key: val} for it in items]},
                compensation=CompensationRecord(node_id=node.id, action={"type": "restore_static_key", "key": key, "prev_value": prev_val}),
            )
        if op == "increment":
            delta = float(cfg.get("delta") or 1)
            new_v = float(ctx.static_data.get(key) or 0) + delta
            ctx.static_data[key] = new_v
            if not ctx.dry_run and ctx.workflow.workflow_id > 0:
                from native_flow import store as nf_store
                await nf_store.set_static_data(ctx.workflow.workflow_id, key, new_v)
            return NodeOutput(ports={"main": [{**it, key: new_v} for it in items]})
        val = ctx.static_data.get(key)
        return NodeOutput(ports={"main": [{**it, key: val} for it in items]})

    # ── Feature 91: Internal Pub/Sub Emit Signal Node ──
    if kind == "emit_signal":
        topic = str(render_sandbox_value(cfg.get("topic") or "workflow.signal", item=items[0] if items else {}, nodes=ctx.node_outputs, trigger=ctx.trigger_payload, variables=ctx.variables, static_data=ctx.static_data))
        payload = render_sandbox_value(cfg.get("payload") or (items[0] if items else {}), item=items[0] if items else {}, nodes=ctx.node_outputs, trigger=ctx.trigger_payload, variables=ctx.variables, static_data=ctx.static_data)
        if not ctx.dry_run:
            from native_flow import event_bus
            await event_bus.emit_signal(
                ctx.bot,
                guild_id=ctx.workflow.guild_id,
                topic=topic,
                payload=payload if isinstance(payload, dict) else {"value": payload},
                owner_id=ctx.workflow.owner_id,
                source_workflow_id=ctx.workflow.workflow_id,
                correlation_id=ctx.correlation_id,
                hop_count=ctx.hop_count + 1,
            )
        return NodeOutput(ports={"main": [{"emitted_topic": topic, "payload": payload, "dry_run": ctx.dry_run}]})

    # ── Feature 80: Modular Sub-Workflow Execution Node (max_call_depth = 5) ──
    if kind == "sub_workflow":
        check_runtime_manifest(ctx.workflow.manifest, is_sub_workflow=True)
        if ctx.call_depth + 1 > MAX_SUBFLOW_DEPTH:
            raise RecursionError(f"Sub-workflow call depth exceeded max ({MAX_SUBFLOW_DEPTH}).")
        target_wf_id = int(cfg.get("workflow_id") or 0)
        if ctx.dry_run:
            return NodeOutput(ports={"main": [{**it, "_dry_run_subflow": target_wf_id} for it in items]})
        from native_flow import engine as nf_engine, store as nf_store
        sub_wf = await nf_store.get_workflow(target_wf_id)
        if not sub_wf:
            raise ValueError(f"Sub-workflow #{target_wf_id} not found.")
        if sub_wf.status != "active":
            raise PermissionError(f"Sub-workflow #{target_wf_id} is not active.")
        if ctx.workflow.guild_id is not None:
            if sub_wf.guild_id != ctx.workflow.guild_id:
                raise PermissionError(
                    f"Sub-workflow #{target_wf_id} belongs to a different server."
                )
            if str(sub_wf.owner_id) != str(ctx.workflow.owner_id) and not _is_workflow_owner_guild_admin(ctx):
                raise PermissionError(
                    f"Only workflow owner or guild admin can invoke sub-workflow #{target_wf_id}."
                )
        else:
            if sub_wf.guild_id is not None or str(sub_wf.owner_id) != str(ctx.workflow.owner_id):
                raise PermissionError(
                    f"Personal workflow cannot invoke sub-workflow #{target_wf_id}."
                )
        sub_res = await nf_engine.execute_workflow(
            sub_wf,
            items=items,
            bot=ctx.bot,
            trigger_type="sub_workflow",
            correlation_id=ctx.correlation_id,
            hop_count=ctx.hop_count,
            call_depth=ctx.call_depth + 1,
            dry_run=ctx.dry_run,
        )
        if sub_res.status == "failed":
            raise RuntimeError(sub_res.error_message or f"Sub-workflow #{target_wf_id} failed.")
        return NodeOutput(ports={"main": sub_res.final_items or items})

    # ── Feature 79: Native Bot & Discord Action Nodes ──
    if kind == "action_task":
        return await _exec_action_task(node, items, ctx)
    if kind == "action_discord":
        return await _exec_action_discord(node, items, ctx)
    if kind == "action_engagement":
        return await _exec_action_engagement(node, items, ctx)
    if kind == "action_knowledge":
        return await _exec_action_knowledge(node, items, ctx)
    if kind == "action_okr":
        return await _exec_action_okr(node, items, ctx)
    if kind == "action_chart":
        return NodeOutput(ports={"main": [{**it, "chart_rendered": True, "chart_type": cfg.get("chart_type", "dag")} for it in items]})

    raise ValueError(f"Unsupported node kind '{kind}'.")


def _is_workflow_owner_guild_admin(ctx: ExecutionContext) -> bool:
    if not ctx.workflow.guild_id or not str(ctx.workflow.guild_id).isdigit() or ctx.bot is None:
        return False
    guild = ctx.bot.get_guild(int(ctx.workflow.guild_id))
    if guild is None:
        return False
    owner_uid = str(ctx.workflow.owner_id or "")
    if not owner_uid.isdigit():
        return False
    member = guild.get_member(int(owner_uid))
    perms = getattr(member, "guild_permissions", None) if member is not None else None
    return bool(perms and (perms.administrator or perms.manage_guild))


async def _exec_action_task(node: NodeDef, items: list[dict[str, Any]], ctx: ExecutionContext) -> NodeOutput:
    cfg = node.config or {}
    op = str(cfg.get("op") or "create").strip().lower()
    out: list[dict[str, Any]] = []
    created_ids: list[int] = []
    is_owner_admin = _is_workflow_owner_guild_admin(ctx)

    for it in items:
        rendered = render_sandbox_value(
            cfg, item=it, nodes=ctx.node_outputs, trigger=ctx.trigger_payload,
            variables=ctx.variables, static_data=ctx.static_data,
        )
        proj_id = int(rendered["project_id"]) if str(rendered.get("project_id") or "").isdigit() else None
        check_runtime_manifest(ctx.workflow.manifest, project_id=proj_id, table_name="tasks")

        if ctx.dry_run:
            out.append({**it, "_dry_run_op": f"task.{op}", "title": rendered.get("title") or it.get("task")})
            continue

        if op == "create":
            if proj_id is not None:
                if ctx.workflow.guild_id is None:
                    raise PermissionError(f"Project #{proj_id} does not belong to this workflow's server.")
                from portal import service as portal_service
                try:
                    await portal_service.verify_project_access(
                        proj_id,
                        str(ctx.workflow.owner_id),
                        guild_id=str(ctx.workflow.guild_id),
                        is_guild_admin=is_owner_admin,
                    )
                except ValueError as exc:
                    raise PermissionError(f"Project #{proj_id} does not belong to this workflow's server.") from exc
            title = str(rendered.get("title") or it.get("title") or f"Workflow Task ({ctx.workflow.name})")[:200]
            prio = max(0, min(7, int(rendered.get("priority") or it.get("priority") or 3)))
            tags = str(rendered.get("tags") or it.get("tags") or "") or None
            req_owner = rendered.get("owner_id")
            if req_owner is not None and str(req_owner) != str(ctx.workflow.owner_id):
                if ctx.workflow.guild_id is not None and is_owner_admin:
                    owner = str(req_owner)
                else:
                    owner = str(ctx.workflow.owner_id)
            else:
                owner = str(ctx.workflow.owner_id)
            row = await db.afetchone(
                """INSERT INTO tasks (task, priority, status, tags, owner_id, project_id, guild_id)
                   VALUES ($1, $2, 'Pending', $3, $4, $5, $6) RETURNING task_id""",
                (title, prio, tags, owner, proj_id, ctx.workflow.guild_id),
            )
            tid = int(row["task_id"]) if row else 0
            if tid:
                created_ids.append(tid)
                db.invalidate_stats(owner)
            out.append({**it, "task_id": tid, "task": title, "priority": prio})

        elif op == "update":
            tid = int(rendered.get("task_id") or it.get("task_id") or 0)
            if tid > 0:
                t_row = await db.afetchone(
                    "SELECT task_id, owner_id, guild_id, project_id, COALESCE(is_private, FALSE) AS is_private FROM tasks WHERE task_id=$1 AND is_deleted=FALSE",
                    (tid,),
                )
                if not t_row:
                    raise ValueError(f"Task #{tid} not found.")
                if ctx.workflow.guild_id is not None:
                    if str(t_row.get("guild_id") or "") != str(ctx.workflow.guild_id):
                        raise PermissionError(f"Task #{tid} belongs to a different server.")
                elif str(t_row.get("owner_id") or "") != str(ctx.workflow.owner_id):
                    raise PermissionError(f"Personal workflow cannot update task #{tid} owned by another user.")
                if bool(t_row.get("is_private")) and str(t_row.get("owner_id") or "") != str(ctx.workflow.owner_id):
                    raise PermissionError(f"Cannot update private task #{tid} owned by another user.")
                t_pid = int(t_row["project_id"]) if t_row.get("project_id") is not None else None
                if ctx.workflow.guild_id is not None and str(t_row.get("owner_id") or "") != str(ctx.workflow.owner_id):
                    if t_pid is None:
                        if not is_owner_admin:
                            raise PermissionError(f"Only the task owner or a guild admin can update task #{tid}.")
                    elif not is_owner_admin:
                        from portal import service as portal_service
                        try:
                            await portal_service.verify_project_access(
                                t_pid,
                                str(ctx.workflow.owner_id),
                                guild_id=str(ctx.workflow.guild_id),
                                is_guild_admin=False,
                            )
                        except ValueError as exc:
                            raise PermissionError(f"Task #{tid} belongs to an inaccessible project.") from exc
                check_runtime_manifest(ctx.workflow.manifest, project_id=t_pid, table_name="tasks")

                if rendered.get("priority") is not None:
                    new_prio = int(rendered["priority"])
                    if not (0 <= new_prio <= 7):
                        raise ValueError(f"Invalid priority {new_prio}: must be between 0 and 7.")
                    await db.aexecute("UPDATE tasks SET priority=$1, updated_at=NOW() WHERE task_id=$2", (new_prio, tid))
                if rendered.get("status"):
                    new_status = str(rendered["status"]).strip()
                    allowed_statuses = {"Pending", "In_Progress", "In_Review", "Blocked", "Completed", "Cancelled"}
                    if new_status not in allowed_statuses:
                        raise ValueError(f"Invalid task status '{new_status}'.")
                    if new_status == "Completed":
                        await db.aexecute(
                            "UPDATE tasks SET status=$1, completed_at=COALESCE(completed_at, NOW()), updated_at=NOW() WHERE task_id=$2",
                            (new_status, tid),
                        )
                    else:
                        await db.aexecute("UPDATE tasks SET status=$1, updated_at=NOW() WHERE task_id=$2", (new_status, tid))
                db.query_cache.invalidate_table("tasks")
            out.append({**it, "task_id": tid, "updated": True})

        elif op == "complete":
            tid = int(rendered.get("task_id") or it.get("task_id") or 0)
            if tid > 0:
                t_row = await db.afetchone(
                    "SELECT task_id, owner_id, guild_id, project_id, COALESCE(is_private, FALSE) AS is_private FROM tasks WHERE task_id=$1 AND is_deleted=FALSE",
                    (tid,),
                )
                if not t_row:
                    raise ValueError(f"Task #{tid} not found.")
                if ctx.workflow.guild_id is not None:
                    if str(t_row.get("guild_id") or "") != str(ctx.workflow.guild_id):
                        raise PermissionError(f"Task #{tid} belongs to a different server.")
                elif str(t_row.get("owner_id") or "") != str(ctx.workflow.owner_id):
                    raise PermissionError(f"Personal workflow cannot complete task #{tid} owned by another user.")
                if bool(t_row.get("is_private")) and str(t_row.get("owner_id") or "") != str(ctx.workflow.owner_id):
                    raise PermissionError(f"Cannot complete private task #{tid} owned by another user.")
                t_pid = int(t_row["project_id"]) if t_row.get("project_id") is not None else None
                if ctx.workflow.guild_id is not None and str(t_row.get("owner_id") or "") != str(ctx.workflow.owner_id):
                    if t_pid is None:
                        if not is_owner_admin:
                            raise PermissionError(f"Only the task owner or a guild admin can complete task #{tid}.")
                    elif not is_owner_admin:
                        from portal import service as portal_service
                        try:
                            await portal_service.verify_project_access(
                                t_pid,
                                str(ctx.workflow.owner_id),
                                guild_id=str(ctx.workflow.guild_id),
                                is_guild_admin=False,
                            )
                        except ValueError as exc:
                            raise PermissionError(f"Task #{tid} belongs to an inaccessible project.") from exc
                check_runtime_manifest(ctx.workflow.manifest, project_id=t_pid, table_name="tasks")

                await db.aexecute("UPDATE tasks SET status='Completed', completed_at=NOW(), updated_at=NOW() WHERE task_id=$1", (tid,))
                db.query_cache.invalidate_table("tasks")
            out.append({**it, "task_id": tid, "status": "Completed"})

        elif op == "apply_dod":
            tid = int(rendered.get("task_id") or it.get("task_id") or 0)
            tpl_name = str(rendered.get("template") or "")
            if tid > 0 and tpl_name:
                t_row = await db.afetchone(
                    "SELECT task_id, owner_id, guild_id, project_id, COALESCE(is_private, FALSE) AS is_private FROM tasks WHERE task_id=$1 AND is_deleted=FALSE",
                    (tid,),
                )
                if not t_row:
                    raise ValueError(f"Task #{tid} not found.")
                if ctx.workflow.guild_id is not None:
                    if str(t_row.get("guild_id") or "") != str(ctx.workflow.guild_id):
                        raise PermissionError(f"Task #{tid} belongs to a different server.")
                elif str(t_row.get("owner_id") or "") != str(ctx.workflow.owner_id):
                    raise PermissionError(f"Personal workflow cannot modify task #{tid} owned by another user.")
                if bool(t_row.get("is_private")) and str(t_row.get("owner_id") or "") != str(ctx.workflow.owner_id):
                    raise PermissionError(f"Cannot modify private task #{tid} owned by another user.")
                t_pid = int(t_row["project_id"]) if t_row.get("project_id") is not None else None
                check_runtime_manifest(ctx.workflow.manifest, project_id=t_pid, table_name="task_checklists")
                from routine_workflows import service as rw_service
                await rw_service.apply_checklist_template(
                    tid,
                    tpl_name,
                    ctx.workflow.owner_id,
                    guild_id=ctx.workflow.guild_id,
                    is_guild_admin=is_owner_admin,
                )
            out.append({**it, "task_id": tid, "dod_applied": tpl_name})

        else:
            out.append({**it, "op": op})

    comp = (
        CompensationRecord(node_id=node.id, action={"type": "trash_tasks", "task_ids": created_ids})
        if created_ids else None
    )
    return NodeOutput(ports={"main": out}, compensation=comp)


async def _exec_action_discord(node: NodeDef, items: list[dict[str, Any]], ctx: ExecutionContext) -> NodeOutput:
    cfg = node.config or {}
    op = str(cfg.get("op") or "send_embed").strip().lower()
    out: list[dict[str, Any]] = []

    for it in items:
        rendered = render_sandbox_value(
            cfg, item=it, nodes=ctx.node_outputs, trigger=ctx.trigger_payload,
            variables=ctx.variables, static_data=ctx.static_data,
        )
        cid = str(rendered.get("channel_id") or "")
        rid = str(rendered.get("role_id") or "")
        if op == "send_dm":
            check_runtime_manifest(ctx.workflow.manifest, is_dm=True)
        elif op in ("add_role", "remove_role"):
            check_runtime_manifest(ctx.workflow.manifest, role_id=rid or None, is_role_mutation=True)
        elif cid:
            check_runtime_manifest(ctx.workflow.manifest, channel_id=cid)

        if ctx.dry_run or ctx.bot is None:
            out.append({**it, "_dry_run_discord": op, "message": rendered.get("message") or rendered.get("title")})
            continue

        if op == "send_embed" and cid.isdigit():
            ch = ctx.bot.get_channel(int(cid))
            if ch and hasattr(ch, "send"):
                ch_guild = getattr(ch, "guild", None)
                if ctx.workflow.guild_id is None:
                    if not (
                        isinstance(ch, discord.DMChannel)
                        and ch.recipient is not None
                        and str(ch.recipient.id) == str(ctx.workflow.owner_id)
                    ):
                        raise PermissionError("Personal workflow can only send embeds to its owner's DM channel.")
                else:
                    if ch_guild is None or not str(ctx.workflow.guild_id).isdigit() or ch_guild.id != int(ctx.workflow.guild_id):
                        raise PermissionError("Cross-guild channel send blocked.")
                emb = discord.Embed(
                    title=str(rendered.get("title") or f"⚡ {ctx.workflow.name}")[:256],
                    description=str(rendered.get("message") or "")[:4096],
                    color=0x5865F2,
                )
                await ch.send(embed=emb)
        elif op == "send_dm":
            target_uid = str(rendered.get("user_id") or it.get("owner_id") or ctx.workflow.owner_id)
            if ctx.workflow.guild_id is None:
                if target_uid != str(ctx.workflow.owner_id):
                    raise PermissionError("Personal workflow can only DM its own owner.")
            else:
                if target_uid != str(ctx.workflow.owner_id) and not _is_workflow_owner_guild_admin(ctx):
                    raise PermissionError("Only guild admins can DM other users from a guild workflow.")
                if ctx.bot is not None:
                    if not str(ctx.workflow.guild_id).isdigit() or not target_uid.isdigit():
                        raise PermissionError("Invalid guild or target user for workflow DM.")
                    guild = ctx.bot.get_guild(int(ctx.workflow.guild_id))
                    if guild is None or guild.get_member(int(target_uid)) is None:
                        raise PermissionError("Workflow can only DM members of its guild.")
            from discord_native import dnd_service
            await dnd_service.deliver_or_queue_dm(
                ctx.bot,
                target_uid,
                title=str(rendered.get("title") or ctx.workflow.name)[:180],
                body=str(rendered.get("message") or "")[:600],
                category="general",
            )
        elif op in ("add_role", "remove_role") and ctx.workflow.guild_id and rid.isdigit():
            guild = ctx.bot.get_guild(int(ctx.workflow.guild_id)) if ctx.workflow.guild_id.isdigit() else None
            target_uid = str(rendered.get("user_id") or it.get("user_id") or "")
            if guild and target_uid.isdigit():
                member = guild.get_member(int(target_uid))
                role = guild.get_role(int(rid))
                bot_member = guild.me
                owner_uid = str(ctx.workflow.owner_id or "")
                owner_member = guild.get_member(int(owner_uid)) if owner_uid.isdigit() else None
                if owner_member is None:
                    raise PermissionError("Workflow owner is not a member of this server.")
                owner_perms = getattr(owner_member, "guild_permissions", None)
                if not (owner_perms and (owner_perms.manage_roles or owner_perms.administrator)):
                    raise PermissionError("Workflow owner lacks manage_roles/administrator permission.")
                if role is not None and owner_member.id != guild.owner_id and not (role < owner_member.top_role):
                    raise PermissionError("Target role is at or above workflow owner's top role.")
                # Enforce Role Hierarchy + Bot Top Role guard (Feature 79)
                if member and role and bot_member and role < bot_member.top_role:
                    if op == "add_role":
                        await member.add_roles(role, reason=f"NativeFlow #{ctx.workflow.workflow_id}")
                    else:
                        await member.remove_roles(role, reason=f"NativeFlow #{ctx.workflow.workflow_id}")
        out.append({**it, "discord_op": op, "sent": True})
    return NodeOutput(ports={"main": out})


async def _exec_action_engagement(node: NodeDef, items: list[dict[str, Any]], ctx: ExecutionContext) -> NodeOutput:
    cfg = node.config or {}
    op = str(cfg.get("op") or "award_coins").strip().lower()
    out: list[dict[str, Any]] = []
    for it in items:
        rendered = render_sandbox_value(cfg, item=it, nodes=ctx.node_outputs, trigger=ctx.trigger_payload, variables=ctx.variables, static_data=ctx.static_data)
        if not ctx.dry_run and op == "award_coins":
            if not ctx.workflow.guild_id or not str(ctx.workflow.guild_id).isdigit():
                raise PermissionError("Economy rewards require a guild workflow.")
            if not ctx.workflow.manifest.allow_economy_rewards:
                raise PermissionError("Workflow capability manifest forbids economy rewards.")
            if ctx.bot is None:
                raise PermissionError("Cannot verify guild administrator permissions for economy rewards.")
            guild = ctx.bot.get_guild(int(ctx.workflow.guild_id))
            if guild is None:
                raise PermissionError("Workflow guild is unavailable for economy reward verification.")
            owner_uid = str(ctx.workflow.owner_id or "")
            owner_member = guild.get_member(int(owner_uid)) if owner_uid.isdigit() else None
            owner_perms = getattr(owner_member, "guild_permissions", None) if owner_member is not None else None
            if not (owner_perms and owner_perms.administrator):
                raise PermissionError("Workflow owner must be a server administrator to award Focus Coins.")
            uid = str(rendered.get("user_id") or it.get("user_id") or ctx.workflow.owner_id)
            target_member = guild.get_member(int(uid)) if uid.isdigit() else None
            if target_member is None:
                raise PermissionError("Target user is not a member of this server.")
            amt = max(1, min(500, int(rendered.get("amount") or 15)))
            try:
                from gamification import economy as econ
                await econ.award_focus_coins(uid, amt, reason=f"flow:{ctx.workflow.workflow_id}")
            except Exception as exc:
                log.debug("action_engagement award_coins skipped: %s", exc)
        out.append({**it, "engagement_op": op})
    return NodeOutput(ports={"main": out})


async def _exec_action_knowledge(node: NodeDef, items: list[dict[str, Any]], ctx: ExecutionContext) -> NodeOutput:
    cfg = node.config or {}
    check_runtime_manifest(ctx.workflow.manifest, table_name="project_documents")
    out = [{**it, "wiki_op": str(cfg.get("op") or "append_doc"), "dry_run": ctx.dry_run} for it in items]
    return NodeOutput(ports={"main": out})


async def _exec_action_okr(node: NodeDef, items: list[dict[str, Any]], ctx: ExecutionContext) -> NodeOutput:
    cfg = node.config or {}
    check_runtime_manifest(ctx.workflow.manifest, table_name="goal_key_results")
    out = [{**it, "okr_op": str(cfg.get("op") or "update_kr"), "dry_run": ctx.dry_run} for it in items]
    return NodeOutput(ports={"main": out})


# ── Feature 93: Saga Compensating Rollback Executor ───────────────────────────

async def run_compensation(record: CompensationRecord, ctx: ExecutionContext) -> bool:
    """Execute one compensating rollback action in reverse topological order."""
    act = record.action or {}
    atype = str(act.get("type") or "").strip().lower()
    try:
        if atype == "restore_static_key":
            key = str(act.get("key") or "")
            prev = act.get("prev_value")
            if prev is None:
                ctx.static_data.pop(key, None)
            else:
                ctx.static_data[key] = prev
            if not ctx.dry_run and ctx.workflow.workflow_id > 0:
                from native_flow import store as nf_store
                await nf_store.set_static_data(ctx.workflow.workflow_id, key, prev)
            return True
        if atype == "trash_tasks" and not ctx.dry_run:
            for tid in act.get("task_ids") or []:
                await db.aexecute(
                    "UPDATE tasks SET is_deleted=TRUE, deleted_at=NOW() WHERE task_id=$1",
                    (int(tid),),
                )
            db.query_cache.invalidate_table("tasks")
            return True
        return True
    except Exception as exc:
        log.warning("Saga compensation failed for node %s: %s", record.node_id, exc)
        return False
