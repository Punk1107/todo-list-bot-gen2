"""
native_flow/views.py — Persistent Discord UI Views & Modals for NativeFlow Studio
(Gen 6.0 Features 73, 78, 87, 89, 94 & 24/7 Autopilot Control Panel).
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

import discord
from discord import ui

from locales.i18n import t
from native_flow import blueprints, engine as nf_engine, store as nf_store
from native_flow.models import CapabilityManifest, EdgeDef, NodeDef

log = logging.getLogger(__name__)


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


# ── Feature 78 & 94: Persistent Approval Gate & Quorum N-of-M View ────────────

class _RejectReasonModal(ui.Modal):
    def __init__(self, suspend_id: int, parent_view: Optional["PersistentApprovalView"] = None) -> None:
        super().__init__(title=f"Reject Approval #{suspend_id}"[:45])
        self.suspend_id = suspend_id
        self._parent_view = parent_view
        self.reason = ui.TextInput(
            label="Rejection Reason",
            placeholder="Briefly explain why this workflow step was rejected...",
            required=True,
            max_length=300,
        )
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _handle_approval_vote(
            interaction, self.suspend_id, approved=False, reason=self.reason.value
        )
        if resolved and self._parent_view is not None:
            self._parent_view.stop()


async def _handle_approval_vote(
    interaction: discord.Interaction,
    suspend_id: int,
    *,
    approved: bool,
    reason: str = "",
) -> bool:
    srow = await nf_store.get_suspended_run(suspend_id)
    if not srow or srow.get("status") != "waiting":
        await interaction.followup.send("ℹ️ This approval gate has already been resolved.", ephemeral=True)
        return True

    srow_gid = srow.get("guild_id")
    wf = await nf_store.get_workflow(int(srow["workflow_id"]))
    if srow_gid is not None:
        if interaction.guild_id is None or str(interaction.guild_id) != str(srow_gid):
            await interaction.followup.send(t("permission_denied", "en"), ephemeral=True)
            return False
    else:
        if not wf or str(wf.owner_id) != str(interaction.user.id):
            await interaction.followup.send(t("permission_denied", "en"), ephemeral=True)
            return False

    if not wf or wf.status != "active":
        await interaction.followup.send("ℹ️ This workflow is inactive and cannot be resumed.", ephemeral=True)
        return True

    st = _parse_json(srow.get("approval_state_json"), {})
    req_role = str(st.get("role_id") or "")
    if req_role.isdigit():
        if not isinstance(interaction.user, discord.Member):
            await interaction.followup.send(t("permission_denied", "en"), ephemeral=True)
            return False
        user_roles = {str(r.id) for r in interaction.user.roles}
        if req_role not in user_roles and not interaction.user.guild_permissions.administrator:
            await interaction.followup.send("❌ You do not hold the required approver role.", ephemeral=True)
            return False

    uid = str(interaction.user.id)
    approvals: list[str] = list(st.get("approvals") or [])
    rejections: list[dict[str, str]] = list(st.get("rejections") or [])
    quorum_n = max(1, int(st.get("quorum_n") or 1))

    if approved:
        if uid not in approvals:
            approvals.append(uid)
        st["approvals"] = approvals
        await nf_store.update_approval_state(suspend_id, st)
        if len(approvals) < quorum_n:
            await interaction.followup.send(
                f"✅ Recorded approval (`{len(approvals)}/{quorum_n}`). Waiting for remaining quorum.",
                ephemeral=True,
            )
            return False
        port = "approved"
    else:
        rejections.append({"user_id": uid, "reason": reason})
        st["rejections"] = rejections
        await nf_store.update_approval_state(suspend_id, st)
        port = "rejected"

    claimed = await nf_store.mark_suspended_resolved(suspend_id, "resumed")
    if not claimed:
        await interaction.followup.send("ℹ️ Already resolved by another approver.", ephemeral=True)
        return True

    if wf:
        ctx_data = _parse_json(srow.get("context_json"), {})
        items = list(ctx_data.get("items") or [{}])
        enriched = [{**it, "approval_decision": port, "approved_by": approvals, "reject_reason": reason} for it in items]
        await nf_engine.execute_workflow(
            wf,
            items=enriched,
            bot=interaction.client,
            trigger_type=f"approval_{port}",
            correlation_id=str(ctx_data.get("correlation_id") or ""),
            hop_count=int(ctx_data.get("hop_count") or 0),
            start_from_node=str(srow["node_id"]),
            resume_port=port,
            resume_items=enriched,
            resume_node_outputs=dict(ctx_data.get("node_outputs") or {}),
        )

    await interaction.followup.send(
        f"{'✅ Approved' if approved else '❌ Rejected'} gate `#{suspend_id}` — workflow resumed along `{port}` branch!",
        ephemeral=True,
    )
    return True


class PersistentApprovalView(ui.View):
    """Survives bot restarts using deterministic ``custom_id``."""

    def __init__(self, suspend_id: int) -> None:
        super().__init__(timeout=None)
        self.suspend_id = int(suspend_id)

        b_ok = ui.Button(
            label="✅ Approve",
            style=discord.ButtonStyle.success,
            custom_id=f"nf_appr:{self.suspend_id}:approve",
        )
        b_ok.callback = self._on_approve

        b_no = ui.Button(
            label="❌ Reject",
            style=discord.ButtonStyle.danger,
            custom_id=f"nf_appr:{self.suspend_id}:reject",
        )
        b_no.callback = self._on_reject

        self.add_item(b_ok)
        self.add_item(b_no)

    async def _on_approve(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _handle_approval_vote(interaction, self.suspend_id, approved=True)
        if resolved:
            self.stop()

    async def _on_reject(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(_RejectReasonModal(self.suspend_id, parent_view=self))


def _interaction_matches_workflow_scope(interaction: discord.Interaction, wf: Any) -> bool:
    if wf.guild_id is not None:
        return interaction.guild_id is not None and str(interaction.guild_id) == str(wf.guild_id)
    return str(wf.owner_id) == str(interaction.user.id)


# ── Feature 89: Persistent Discord Button & Form Trigger Panels ───────────────

class _PanelFormModal(ui.Modal):
    def __init__(self, workflow_id: int, title: str, fields: list[dict[str, Any]]) -> None:
        super().__init__(title=title[:45])
        self.workflow_id = int(workflow_id)
        self._inputs: list[tuple[str, ui.TextInput]] = []
        spec_fields = fields[:5] if fields else [
            {"key": "title", "label": "Title / Summary", "required": True},
            {"key": "details", "label": "Details", "required": False, "paragraph": True},
        ]
        for f in spec_fields:
            ti = ui.TextInput(
                label=str(f.get("label") or f.get("key") or "Input")[:45],
                style=discord.TextStyle.paragraph if f.get("paragraph") else discord.TextStyle.short,
                required=bool(f.get("required", True)),
                max_length=500,
            )
            self._inputs.append((str(f.get("key") or "input"), ti))
            self.add_item(ti)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        wf = await nf_store.get_workflow(self.workflow_id)
        if not wf or wf.status != "active":
            await interaction.followup.send("⚠️ This workflow is currently inactive.", ephemeral=True)
            return
        if not _interaction_matches_workflow_scope(interaction, wf):
            await interaction.followup.send(t("permission_denied", "en"), ephemeral=True)
            return
        payload = {k: ti.value for k, ti in self._inputs}
        payload["user_id"] = str(interaction.user.id)
        payload["username"] = interaction.user.display_name
        payload["channel_id"] = str(interaction.channel_id or "")
        res = await nf_engine.execute_workflow(
            wf, items=[payload], bot=interaction.client, trigger_type="form_panel"
        )
        await interaction.followup.send(
            f"✅ Submitted! Workflow **#{wf.workflow_id}** finished with status `{res.status}` (`{res.total_ms:.1f}ms`).",
            ephemeral=True,
        )


class PersistentPanelTriggerView(ui.View):
    """Persistent pinned Button or Modal Form Trigger Panel (survives restarts)."""

    def __init__(
        self,
        *,
        workflow_id: int,
        panel_type: str = "button",
        button_label: str = "⚡ Run Workflow",
        fields: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        super().__init__(timeout=None)
        self.workflow_id = int(workflow_id)
        self.panel_type = panel_type
        self.fields = fields or []
        btn = ui.Button(
            label=button_label[:80],
            style=discord.ButtonStyle.primary,
            custom_id=f"nf_panel:{self.workflow_id}:{panel_type}",
        )
        btn.callback = self._on_trigger
        self.add_item(btn)

    async def _on_trigger(self, interaction: discord.Interaction) -> None:
        if self.panel_type == "form":
            await interaction.response.send_modal(
                _PanelFormModal(self.workflow_id, f"Workflow #{self.workflow_id} Form", self.fields)
            )
            return
        await interaction.response.defer(ephemeral=True)
        wf = await nf_store.get_workflow(self.workflow_id)
        if not wf or wf.status != "active":
            await interaction.followup.send("⚠️ This workflow is currently inactive.", ephemeral=True)
            return
        if not _interaction_matches_workflow_scope(interaction, wf):
            await interaction.followup.send(t("permission_denied", "en"), ephemeral=True)
            return
        payload = {
            "user_id": str(interaction.user.id),
            "username": interaction.user.display_name,
            "channel_id": str(interaction.channel_id or ""),
        }
        res = await nf_engine.execute_workflow(
            wf, items=[payload], bot=interaction.client, trigger_type="button_panel"
        )
        await interaction.followup.send(
            f"⚡ Triggered **{wf.name}** (`#{wf.workflow_id}`) → `{res.status}` (`{res.total_ms:.1f}ms`).",
            ephemeral=True,
        )


# ── Feature 87 & 98B: 1-Click Blueprint Deploy & 24/7 Autopilot Control Panel ─

class AutopilotControlView(ui.View):
    """Zero-CLI 1-Click 24/7 Guild Autopilot Toggle Panel (/flow autopilot)."""

    def __init__(
        self,
        *,
        guild_id: str,
        owner_id: str,
        active_keys: set[str],
        lang: str = "th",
        timeout: float = 240.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.guild_id = str(guild_id)
        self.owner_id = str(owner_id)
        self.active_keys = set(active_keys)
        self.lang = lang
        self._rebuild()

    def _rebuild(self) -> None:
        self.clear_items()
        autopilots = [bp for bp in blueprints.BUILT_IN_BLUEPRINTS if bp.is_autopilot]
        options = [
            discord.SelectOption(
                label=f"{'🟢 ON' if bp.key in self.active_keys else '⚪ OFF'} · {bp.name[:70]}",
                value=bp.key,
                emoji=bp.emoji,
                description=(bp.description_th if self.lang == "th" else bp.description_en)[:100],
            )
            for bp in autopilots
        ]
        sel = ui.Select(placeholder=t("flow_autopilot_select_ph", self.lang)[:100], options=options, row=0)
        sel.callback = self._on_toggle
        self.add_item(sel)

        b_heal = ui.Button(label="🩺 Run Self-Heal & Drain Now", style=discord.ButtonStyle.success, row=1)
        b_heal.callback = self._on_manual_heal
        self.add_item(b_heal)

    async def _on_toggle(self, interaction: discord.Interaction) -> None:
        key = interaction.data["values"][0]  # type: ignore[index]
        bp = blueprints.BLUEPRINT_BY_KEY.get(key)
        if not bp:
            await interaction.response.defer(ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)

        existing = [
            w for w in await nf_store.list_workflows(self.guild_id, limit=100)
            if w.autopilot_key == key
        ]
        if existing:
            wf = existing[0]
            new_st = "paused" if wf.status == "active" else "active"
            await nf_store.set_workflow_status(wf.workflow_id, new_st)
            if new_st == "active":
                self.active_keys.add(key)
            else:
                self.active_keys.discard(key)
            msg = f"{'🟢 Enabled' if new_st == 'active' else '⏸️ Paused'} **{bp.name}** (`#{wf.workflow_id}`)"
        else:
            wf = await nf_store.create_workflow(
                guild_id=self.guild_id,
                owner_id=str(interaction.user.id),
                name=bp.name,
                description=bp.description_en,
                nodes=[NodeDef.from_dict(n) for n in bp.nodes],
                edges=[EdgeDef.from_dict(e) for e in bp.edges],
                manifest=CapabilityManifest(),
                status="active",
                priority_tier=bp.priority_tier,
                business_hours_only=bp.business_hours_only,
                is_autopilot=True,
                autopilot_key=bp.key,
            )
            self.active_keys.add(key)
            msg = f"🚀 Deployed & Activated 24/7 Autopilot **{bp.name}** (`#{wf.workflow_id}`)"

        self._rebuild()
        await interaction.edit_original_response(view=self)
        await interaction.followup.send(msg, ephemeral=True)

    async def _on_manual_heal(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        from native_flow import daemon
        resumed = await daemon.run_suspended_resume_tick(interaction.client)
        drained = await daemon.run_priority_queue_drain_tick(interaction.client)
        healed = await daemon.run_self_healing_watchdog_tick(interaction.client)
        await interaction.followup.send(
            f"🩺 **24/7 Autonomous Maintenance Complete**\n"
            f"• Resumed Suspended Runs: `{resumed}`\n"
            f"• Priority Queue Drained: `{drained}`\n"
            f"• Circuits Self-Healed: `{healed['circuits_healed']}`\n"
            f"• DLQ Auto-Replayed: `{healed['dlq_auto_replayed']}`",
            ephemeral=True,
        )
