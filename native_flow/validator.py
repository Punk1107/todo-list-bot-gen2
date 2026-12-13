"""
native_flow/validator.py — Static DAG Cycle, Schema & Zero-Trust Capability Pre-Flight Validator
(Gen 6.0 Features 85 & 97).

Checks every workflow before Save/Activate and enforces runtime Zero-Trust Capability Manifests:
  1. Kahn's Topological Sort (O(V + E)) for execution ordering & cycle detection
  2. Tarjan's Strongly Connected Components (O(V + E)) pinpointing exact cycle node sets
  3. Node Kind & Port Compatibility validation + Orphan Node warnings
  4. Static AST Expression pre-flight validation (Feature 77)
  5. Cron Expression syntax pre-flight validation (reusing automation.cron_parser)
  6. Zero-Trust Least-Privilege Permission Manifest enforcement (Compile-Time & Runtime)
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import re
from typing import Optional

from automation.cron_parser import CronSyntaxError, parse_cron
from native_flow.models import (
    NODE_KINDS,
    TRIGGER_KINDS,
    VALID_PORTS,
    CapabilityManifest,
    EdgeDef,
    NodeDef,
    WorkflowDef,
)
from native_flow.sandbox import (
    SandboxSecurityError,
    extract_expressions,
    validate_expression_ast,
    validate_safe_regex,
)


@dataclass
class ValidationReport:
    valid: bool
    topo_order: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    cycles: list[list[str]] = field(default_factory=list)
    orphan_nodes: list[str] = field(default_factory=list)


def tarjan_scc(node_ids: list[str], adj: dict[str, list[str]]) -> list[list[str]]:
    """
    Tarjan's Strongly Connected Components algorithm in O(V + E).
    Returns all non-trivial cycles (SCC size > 1 or self-loop).
    """
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    cycles: list[list[str]] = []

    def _strongconnect(v: str) -> None:
        nonlocal index_counter
        indices[v] = index_counter
        lowlink[v] = index_counter
        index_counter += 1
        stack.append(v)
        on_stack.add(v)

        for w in adj.get(v, []):
            if w not in indices:
                _strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])

        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1 or (len(comp) == 1 and v in adj.get(v, [])):
                cycles.append(list(reversed(comp)))

    for nid in node_ids:
        if nid not in indices:
            _strongconnect(nid)
    return cycles


def kahn_topological_sort(nodes: list[NodeDef], edges: list[EdgeDef]) -> tuple[list[str], bool]:
    """Kahn's O(V + E) topological sort. Returns ``(order, is_acyclic)``."""
    ids = [n.id for n in nodes]
    id_set = set(ids)
    in_deg: dict[str, int] = {nid: 0 for nid in ids}
    adj: dict[str, list[str]] = {nid: [] for nid in ids}

    for e in edges:
        if e.source in id_set and e.target in id_set:
            adj[e.source].append(e.target)
            in_deg[e.target] += 1

    queue: deque[str] = deque(nid for nid in ids if in_deg[nid] == 0)
    order: list[str] = []
    while queue:
        u = queue.popleft()
        order.append(u)
        for v in adj[u]:
            in_deg[v] -= 1
            if in_deg[v] == 0:
                queue.append(v)

    return order, len(order) == len(ids)


def check_runtime_manifest(
    manifest: CapabilityManifest,
    *,
    channel_id: Optional[str] = None,
    project_id: Optional[int] = None,
    role_id: Optional[str] = None,
    table_name: Optional[str] = None,
    is_dm: bool = False,
    is_role_mutation: bool = False,
    is_sub_workflow: bool = False,
) -> None:
    """
    Feature 97: Zero-Trust Runtime Capability Guard.
    Raises ``PermissionError`` if an action node attempts to operate outside its declared manifest.
    """
    if is_dm and not manifest.allow_dm:
        raise PermissionError("Workflow capability manifest forbids DM notifications.")
    if is_role_mutation:
        if not manifest.allow_role_mutations:
            raise PermissionError("Workflow capability manifest forbids Discord role mutations.")
        if role_id and manifest.allowed_roles and str(role_id) not in manifest.allowed_roles:
            raise PermissionError(f"Role '{role_id}' is not in workflow manifest allowed_roles.")
    if is_sub_workflow and not manifest.allow_sub_workflows:
        raise PermissionError("Workflow capability manifest forbids sub-workflow execution.")
    if channel_id and manifest.allowed_channels and str(channel_id) not in manifest.allowed_channels:
        raise PermissionError(f"Channel '{channel_id}' is not authorized in workflow manifest.")
    if project_id is not None and manifest.allowed_projects and int(project_id) not in manifest.allowed_projects:
        raise PermissionError(f"Project #{project_id} is not authorized in workflow manifest.")
    if table_name and manifest.allowed_tables and str(table_name) not in manifest.allowed_tables:
        raise PermissionError(f"Table '{table_name}' is not authorized in workflow manifest.")


def validate_workflow(wf: WorkflowDef) -> ValidationReport:
    """Run full compile-time static analysis on ``wf`` before saving or activating."""
    errors: list[str] = []
    warnings: list[str] = []

    if not wf.nodes:
        return ValidationReport(valid=False, errors=["Workflow has no nodes."])

    seen_ids: set[str] = set()
    trigger_ids: list[str] = []
    for n in wf.nodes:
        if not n.id or len(n.id) > 64:
            errors.append(f"Invalid node id '{n.id}'.")
        if n.id in seen_ids:
            errors.append(f"Duplicate node id '{n.id}'.")
        seen_ids.add(n.id)

        if n.kind not in NODE_KINDS:
            errors.append(f"Node '{n.id}' has unsupported kind '{n.kind}'.")
        if n.kind in TRIGGER_KINDS:
            trigger_ids.append(n.id)

        # Static AST Sandbox check for all {{ ... }} expressions in config
        for expr in extract_expressions(n.config):
            try:
                validate_expression_ast(expr)
            except SandboxSecurityError as exc:
                errors.append(f"Node '{n.id}' invalid expression: {exc}")

        # Cron syntax check
        if n.kind == "trigger_cron":
            cron_expr = str(n.config.get("cron") or "").strip()
            if not cron_expr:
                errors.append(f"Cron trigger node '{n.id}' is missing 'cron' expression.")
            else:
                try:
                    parse_cron(cron_expr)
                except CronSyntaxError as exc:
                    errors.append(f"Node '{n.id}' invalid cron '{cron_expr}': {exc}")

        # Trigger & utility regex safety check (ReDoS guard)
        cfg = n.config or {}
        if n.kind in TRIGGER_KINDS:
            req_regex = str(cfg.get("regex") or "").strip()
            if req_regex and not req_regex.startswith("{{"):
                try:
                    pat, _ = validate_safe_regex(req_regex, "")
                    re.compile(pat)
                except (SandboxSecurityError, re.error) as exc:
                    errors.append(f"Node '{n.id}' invalid trigger regex: {exc}")
        elif n.kind == "utility":
            u_op = str(cfg.get("op") or "").strip().lower()
            if u_op in ("regex_extract", "regex_replace"):
                u_pat = str(cfg.get("pattern") or "").strip()
                if u_pat and not u_pat.startswith("{{"):
                    try:
                        pat, _ = validate_safe_regex(u_pat, "")
                        re.compile(pat)
                    except (SandboxSecurityError, re.error) as exc:
                        errors.append(f"Node '{n.id}' invalid utility regex: {exc}")

        # Compile-time Capability Manifest check (Feature 97)
        try:
            if n.kind == "action_discord":
                op = str(cfg.get("op") or "send_embed").lower()
                cid = str(cfg.get("channel_id") or "")
                rid = str(cfg.get("role_id") or "")
                if op == "send_dm":
                    check_runtime_manifest(wf.manifest, is_dm=True)
                elif op in ("add_role", "remove_role"):
                    check_runtime_manifest(wf.manifest, role_id=rid or None, is_role_mutation=True)
                elif cid and not cid.startswith("{{"):
                    check_runtime_manifest(wf.manifest, channel_id=cid)
            elif n.kind == "action_task":
                pid = cfg.get("project_id")
                if pid is not None and str(pid).isdigit():
                    check_runtime_manifest(wf.manifest, project_id=int(pid), table_name="tasks")
            elif n.kind == "sub_workflow":
                check_runtime_manifest(wf.manifest, is_sub_workflow=True)
        except PermissionError as exc:
            errors.append(f"Manifest violation on node '{n.id}': {exc}")

    if not trigger_ids:
        warnings.append("Workflow has no trigger node; it can only be executed manually.")

    # Edge & Port Schema validation
    adj: dict[str, list[str]] = {n.id: [] for n in wf.nodes}
    in_edges: dict[str, int] = {n.id: 0 for n in wf.nodes}
    out_edges: dict[str, int] = {n.id: 0 for n in wf.nodes}
    for e in wf.edges:
        if e.source not in seen_ids:
            errors.append(f"Edge references unknown source node '{e.source}'.")
            continue
        if e.target not in seen_ids:
            errors.append(f"Edge references unknown target node '{e.target}'.")
            continue
        if e.source_port not in VALID_PORTS:
            errors.append(f"Edge {e.source}->{e.target} has invalid source port '{e.source_port}'.")
        if e.target_port not in VALID_PORTS:
            errors.append(f"Edge {e.source}->{e.target} has invalid target port '{e.target_port}'.")
        adj[e.source].append(e.target)
        out_edges[e.source] += 1
        in_edges[e.target] += 1

    # Cycle detection (Kahn + Tarjan SCC)
    topo_order, is_acyclic = kahn_topological_sort(wf.nodes, wf.edges)
    cycles = tarjan_scc([n.id for n in wf.nodes], adj) if not is_acyclic else []
    if not is_acyclic:
        cycle_desc = ", ".join(" -> ".join(c) for c in cycles) or "cycle detected"
        errors.append(f"Workflow DAG contains a cycle ({cycle_desc}).")

    # Reachability / Orphan detection from trigger nodes (or zero-in-degree roots)
    roots = trigger_ids if trigger_ids else [n.id for n in wf.nodes if in_edges[n.id] == 0]
    visited: set[str] = set()
    q = deque(roots)
    while q:
        cur = q.popleft()
        if cur in visited:
            continue
        visited.add(cur)
        for nxt in adj.get(cur, []):
            if nxt not in visited:
                q.append(nxt)

    orphans = [n.id for n in wf.nodes if n.id not in visited]
    if orphans:
        warnings.append(f"Unreachable orphan node(s): {', '.join(orphans)}")

    return ValidationReport(
        valid=(len(errors) == 0),
        topo_order=topo_order if is_acyclic else [],
        errors=errors,
        warnings=warnings,
        cycles=cycles,
        orphan_nodes=orphans,
    )
