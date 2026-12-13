"""
native_flow/models.py — Core Data Models for the NativeFlow DAG Engine.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional


# Valid node categories and kinds across Features 73–98
NODE_KINDS: frozenset[str] = frozenset({
    # Triggers (F74, F89, F91)
    "trigger_discord",
    "trigger_event",
    "trigger_cron",
    "trigger_interval",
    "trigger_panel",
    "trigger_signal",
    "trigger_manual",
    # Branching & Flow Control (F75, F84, F94)
    "if",
    "switch",
    "filter",
    "router",
    "debounce",
    "rate_limit",
    "parallel",
    # Item-Stream Data Transforms (F76)
    "set",
    "map",
    "aggregate",
    "merge",
    "split_in_batches",
    # Code-Free Utilities & Math (F92, F79)
    "utility",
    "math_wsjf",
    "math_hungarian",
    # Durable Wait, Approval & FSM/Saga (F78, F93)
    "wait",
    "approval",
    "fsm_transition",
    # Native Bot & Discord Actions (F79, F80, F83, F91)
    "action_task",
    "action_discord",
    "action_engagement",
    "action_knowledge",
    "action_okr",
    "action_chart",
    "sub_workflow",
    "emit_signal",
    "static_data",
})

TRIGGER_KINDS: frozenset[str] = frozenset({
    "trigger_discord",
    "trigger_event",
    "trigger_cron",
    "trigger_interval",
    "trigger_panel",
    "trigger_signal",
    "trigger_manual",
})

VALID_PORTS: frozenset[str] = frozenset({
    "main", "true", "false", "error", "approved", "rejected", "timeout",
    "fallback", "case_0", "case_1", "case_2", "case_3", "case_4", "case_5", "case_6", "case_7",
    "batch", "done",
})

MAX_HOP_COUNT = 4
MAX_SUBFLOW_DEPTH = 5
CIRCUIT_BREAKER_THRESHOLD = 5
CIRCUIT_HALF_OPEN_COOLDOWN_SEC = 900  # 15 minutes


@dataclass
class NodeDef:
    id: str
    kind: str
    name: str
    config: dict[str, Any] = field(default_factory=dict)
    retry_max: int = 0                    # 0..5
    retry_base_ms: int = 250
    continue_on_fail: bool = False
    compensate_action: Optional[dict[str, Any]] = None  # Feature 93 Saga rollback spec
    x: int = 0
    y: int = 0

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "name": self.name,
            "config": dict(self.config),
            "retry_max": max(0, min(5, int(self.retry_max))),
            "retry_base_ms": max(50, min(10000, int(self.retry_base_ms))),
            "continue_on_fail": bool(self.continue_on_fail),
            "x": int(self.x),
            "y": int(self.y),
        }
        if self.compensate_action:
            out["compensate_action"] = dict(self.compensate_action)
        return out

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "NodeDef":
        return cls(
            id=str(d["id"]),
            kind=str(d["kind"]).strip().lower(),
            name=str(d.get("name") or d["id"]),
            config=dict(d.get("config") or {}),
            retry_max=max(0, min(5, int(d.get("retry_max") or 0))),
            retry_base_ms=max(50, min(10000, int(d.get("retry_base_ms") or 250))),
            continue_on_fail=bool(d.get("continue_on_fail", False)),
            compensate_action=dict(d["compensate_action"]) if d.get("compensate_action") else None,
            x=int(d.get("x") or 0),
            y=int(d.get("y") or 0),
        )


@dataclass
class EdgeDef:
    source: str
    target: str
    source_port: str = "main"
    target_port: str = "main"

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "source_port": self.source_port,
            "target_port": self.target_port,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "EdgeDef":
        return cls(
            source=str(d["source"]),
            target=str(d["target"]),
            source_port=str(d.get("source_port") or "main").strip().lower(),
            target_port=str(d.get("target_port") or "main").strip().lower(),
        )


@dataclass
class CapabilityManifest:
    """Feature 97: Zero-Trust Least-Privilege Permission Manifest."""
    allowed_channels: list[str] = field(default_factory=list)   # empty = any channel in home guild
    allowed_projects: list[int] = field(default_factory=list)   # empty = any accessible project in home guild
    allowed_roles: list[str] = field(default_factory=list)      # empty = role actions disabled unless listed
    allowed_tables: list[str] = field(default_factory=lambda: [
        "tasks", "task_checklists", "project_documents", "goal_key_results"
    ])
    allow_dm: bool = True
    allow_role_mutations: bool = False
    allow_sub_workflows: bool = True
    allow_economy_rewards: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed_channels": list(self.allowed_channels),
            "allowed_projects": [int(p) for p in self.allowed_projects],
            "allowed_roles": list(self.allowed_roles),
            "allowed_tables": list(self.allowed_tables),
            "allow_dm": bool(self.allow_dm),
            "allow_role_mutations": bool(self.allow_role_mutations),
            "allow_sub_workflows": bool(self.allow_sub_workflows),
            "allow_economy_rewards": bool(self.allow_economy_rewards),
        }

    @classmethod
    def from_dict(cls, d: Optional[dict[str, Any]]) -> "CapabilityManifest":
        if not d:
            return cls()
        return cls(
            allowed_channels=[str(c) for c in (d.get("allowed_channels") or [])],
            allowed_projects=[int(p) for p in (d.get("allowed_projects") or []) if str(p).isdigit()],
            allowed_roles=[str(r) for r in (d.get("allowed_roles") or [])],
            allowed_tables=[str(t) for t in (d.get("allowed_tables") or ["tasks", "task_checklists", "project_documents", "goal_key_results"])],
            allow_dm=bool(d.get("allow_dm", True)),
            allow_role_mutations=bool(d.get("allow_role_mutations", False)),
            allow_sub_workflows=bool(d.get("allow_sub_workflows", True)),
            allow_economy_rewards=bool(d.get("allow_economy_rewards", False)),
        )


@dataclass
class WorkflowDef:
    workflow_id: int
    guild_id: Optional[str]
    owner_id: str
    name: str
    description: str = ""
    status: str = "draft"                 # draft | active | paused | circuit_open
    version: int = 1
    priority_tier: int = 1                # 0=Realtime, 1=Standard, 2=Background
    business_hours_only: bool = False
    nodes: list[NodeDef] = field(default_factory=list)
    edges: list[EdgeDef] = field(default_factory=list)
    manifest: CapabilityManifest = field(default_factory=CapabilityManifest)
    error_workflow_id: Optional[int] = None
    consecutive_failures: int = 0
    circuit_opened_at: Optional[datetime] = None
    is_autopilot: bool = False
    autopilot_key: Optional[str] = None
    run_count: int = 0
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    def dag_dict(self) -> dict[str, Any]:
        return {
            "nodes": [n.to_dict() for n in self.nodes],
            "edges": [e.to_dict() for e in self.edges],
        }

    def node_map(self) -> dict[str, NodeDef]:
        return {n.id: n for n in self.nodes}


@dataclass
class TraceStep:
    node_id: str
    node_name: str
    kind: str
    status: str                           # ok | error | skipped | suspended | compensated
    duration_ms: float
    input_count: int
    output_ports: dict[str, int] = field(default_factory=dict)
    output_preview: list[dict[str, Any]] = field(default_factory=list)
    error: Optional[str] = None
    attempts: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "node_name": self.node_name,
            "kind": self.kind,
            "status": self.status,
            "duration_ms": round(self.duration_ms, 2),
            "input_count": self.input_count,
            "output_ports": dict(self.output_ports),
            "output_preview": self.output_preview[:3],
            "error": self.error,
            "attempts": self.attempts,
        }


@dataclass
class RunResult:
    run_id: Optional[int]
    workflow_id: int
    status: str                           # completed | suspended | failed | compensated | dry_run
    correlation_id: str
    hop_count: int
    trace: list[TraceStep] = field(default_factory=list)
    node_outputs: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    final_items: list[dict[str, Any]] = field(default_factory=list)
    suspended_node_id: Optional[str] = None
    suspend_id: Optional[int] = None
    compensated_nodes: list[str] = field(default_factory=list)
    error_message: Optional[str] = None
    total_ms: float = 0.0
    assertion_results: list[dict[str, Any]] = field(default_factory=list)
