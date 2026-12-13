"""
assignments/views.py — Interactive Role-Gated Peer Review & Request Changes UI
(Gen 6.0 Feature 51).
"""
from __future__ import annotations

import logging

import discord
from discord import ui

from assignments import service
from assignments.models import TaskReviewState
from locales.i18n import t

log = logging.getLogger(__name__)


def _is_guild_admin(interaction: discord.Interaction) -> bool:
    if not isinstance(interaction.user, discord.Member):
        return False
    perms = interaction.user.guild_permissions
    return bool(perms and perms.administrator)


def _actor_role_ids(interaction: discord.Interaction) -> list[int]:
    return [
        int(r.id)
        for r in getattr(interaction.user, "roles", [])
        if not (callable(getattr(r, "is_default", None)) and r.is_default())
    ]


class RequestChangesModal(ui.Modal):
    """Modal collecting reviewer feedback before bouncing task status back to In_Progress."""

    def __init__(
        self,
        parent_view: "TaskReviewView",
    ) -> None:
        super().__init__(title=t("review_modal_changes_title", parent_view.lang)[:45])
        self.parent_view = parent_view
        self.feedback = ui.TextInput(
            label=t("review_modal_feedback_label", parent_view.lang)[:45],
            placeholder=t("review_modal_feedback_ph", parent_view.lang)[:100],
            style=discord.TextStyle.paragraph,
            max_length=1000,
            required=True,
        )
        self.add_item(self.feedback)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else self.parent_view.guild_id
        lang = self.parent_view.lang
        await interaction.response.defer(ephemeral=True)
        try:
            new_state = await service.request_task_changes(
                task_id=self.parent_view.state.task_id,
                reviewer_id=uid,
                feedback=self.feedback.value,
                guild_id=gid,
                reviewer_role_ids=_actor_role_ids(interaction),
                is_guild_admin=_is_guild_admin(interaction),
            )
        except service.AssignmentPermissionError as exc:
            await interaction.followup.send(f"⛔ {exc}", ephemeral=True)
            return
        except (service.AssignmentError, ValueError) as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        # Best-effort DM notification to task owner when someone else requests changes
        owner_id = new_state.owner_id
        if owner_id and owner_id != uid:
            try:
                user_obj = interaction.client.get_user(int(owner_id)) or await interaction.client.fetch_user(int(owner_id))
                if user_obj:
                    dm_embed = discord.Embed(
                        title=f"🔁 {t('review_changes_dm_title', lang, task_id=new_state.task_id)}"[:256],
                        description=(
                            f"**{new_state.task_title}**\n"
                            f"Reviewer: <@{uid}>\n"
                            f"Status: `In_Review` → `In_Progress`\n\n"
                            f"> {self.feedback.value[:800]}"
                        ),
                        color=0xF09632,
                    )
                    await user_obj.send(embed=dm_embed)
            except Exception:
                pass

        self.parent_view.state = new_state
        await interaction.followup.send(
            content=t("review_changes_sent", lang, task_id=new_state.task_id),
            embed=self.parent_view.make_embed(),
            view=self.parent_view,
            ephemeral=True,
        )


class TaskReviewView(ui.View):
    """Interactive Peer Review console: Submit for Review, Approve, or Request Changes."""

    def __init__(
        self,
        state: TaskReviewState,
        guild_id: str,
        lang: str,
    ) -> None:
        super().__init__(timeout=300)
        self.state = state
        self.guild_id = guild_id
        self.lang = lang

    def make_embed(self) -> discord.Embed:
        st = self.state
        color = {
            "In_Review": 0xFEE75C,
            "Completed": 0x57F287,
            "In_Progress": 0x5865F2,
        }.get(st.task_status, 0x99AAB5)

        embed = discord.Embed(
            title=f"🔎 {t('review_panel_title', self.lang, task_id=st.task_id)}"[:256],
            description=f"**{st.task_title[:180]}**\nStatus: **`{st.task_status}`** · Owner: <@{st.owner_id}>",
            color=color,
        )
        if st.rule:
            gates = []
            if st.rule.required_role_id:
                gates.append(f"<@&{st.rule.required_role_id}>")
            if st.rule.require_lead:
                gates.append("Project Lead / Owner")
            gate_str = " or ".join(gates) if gates else "Any Reviewer"
            approvers = ", ".join(f"<@{u}>" for u in st.approved_by) or "—"
            embed.add_field(
                name=f"🛡️ {t('review_policy_field', self.lang)}",
                value=(
                    f"Gate: {gate_str}\n"
                    f"Approvals: **`{len(st.approved_by)}/{st.rule.min_approvals}`** "
                    f"({'✅ Met' if st.is_approved else '⏳ Pending'})\n"
                    f"Approved by: {approvers}"
                )[:1024],
                inline=False,
            )
        else:
            embed.add_field(
                name=f"🛡️ {t('review_policy_field', self.lang)}",
                value=t("review_no_rule_hint", self.lang),
                inline=False,
            )

        if st.events:
            icons = {"submitted": "📤", "approved": "✅", "changes_requested": "🔁"}
            lines = []
            for ev in st.events[:6]:
                fb = f" — _{ev.feedback[:90]}_" if ev.feedback else ""
                lines.append(f"{icons.get(ev.decision, '•')} **{ev.decision}** by <@{ev.reviewer_id}>{fb}")
            embed.add_field(
                name=f"📜 {t('review_history_field', self.lang)}",
                value="\n".join(lines)[:1024],
                inline=False,
            )

        embed.set_footer(text=t("footer_text", self.lang))
        return embed

    @ui.button(label="📤 Submit for Review", style=discord.ButtonStyle.primary, row=0)
    async def submit_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else self.guild_id
        await interaction.response.defer(ephemeral=True)
        try:
            self.state = await service.submit_for_review(
                task_id=self.state.task_id,
                actor_id=uid,
                guild_id=gid,
                is_guild_admin=_is_guild_admin(interaction),
            )
        except service.AssignmentPermissionError as exc:
            await interaction.followup.send(f"⛔ {exc}", ephemeral=True)
            return
        except (service.AssignmentError, ValueError) as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        await interaction.edit_original_response(embed=self.make_embed(), view=self)
        await interaction.followup.send(
            t("review_submitted_ok", self.lang, task_id=self.state.task_id),
            ephemeral=True,
        )

    @ui.button(label="✅ Approve", style=discord.ButtonStyle.success, row=0)
    async def approve_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else self.guild_id
        await interaction.response.defer(ephemeral=True)
        try:
            self.state, threshold_met = await service.approve_task_review(
                task_id=self.state.task_id,
                reviewer_id=uid,
                guild_id=gid,
                reviewer_role_ids=_actor_role_ids(interaction),
                is_guild_admin=_is_guild_admin(interaction),
            )
        except service.AssignmentPermissionError as exc:
            await interaction.followup.send(f"⛔ {exc}", ephemeral=True)
            return
        except (service.AssignmentError, ValueError) as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        await interaction.edit_original_response(embed=self.make_embed(), view=self)
        msg_key = "review_approved_ready" if threshold_met else "review_approved_partial"
        await interaction.followup.send(
            t(
                msg_key,
                self.lang,
                task_id=self.state.task_id,
                done=len(self.state.approved_by),
                total=max(1, self.state.required_approvals),
            ),
            ephemeral=True,
        )

    @ui.button(label="🔁 Request Changes", style=discord.ButtonStyle.danger, row=0)
    async def request_changes_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await interaction.response.send_modal(RequestChangesModal(self))
