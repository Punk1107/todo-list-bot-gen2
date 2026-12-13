"""
agile/views.py — Discord interactive UI views, embeds, and modals for Agile & Scrum Suite.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

import discord
from discord import ui

from agile import service
from agile.models import (
    FIBONACCI_POINTS,
    Epic,
    PlanningPokerSession,
    RetroCard,
    RetroColumn,
    Sprint,
    VelocityStats,
)
from locales.i18n import t

log = logging.getLogger(__name__)


def _safe_hex_color(raw: Optional[str], default: int = 0x5865F2) -> int:
    """Safely parse a '#RRGGBB' hex color string without raising ValueError."""
    if not raw or not isinstance(raw, str):
        return default
    cleaned = raw.strip().lstrip("#")
    if len(cleaned) != 6:
        return default
    try:
        return int(cleaned, 16)
    except ValueError:
        return default


def _progress_bar(pct: int, length: int = 12) -> str:
    """ASCII/Emoji progress bar."""
    pct = max(0, min(100, int(pct)))
    filled = int(round(length * pct / 100))
    empty = length - filled
    return f"`[{'█' * filled}{'░' * empty}]` **{pct}%**"


# ─────────────────────────────────────────────────────────────────────────────
# 1. Embed Builders
# ─────────────────────────────────────────────────────────────────────────────

def build_sprint_embed(sprint: Sprint, lang: str = "th") -> discord.Embed:
    """Build an interactive dashboard embed for a Sprint."""
    status_emoji = {"planned": "📅", "active": "⚡", "closed": "🏁"}.get(sprint.status, "📋")
    color = 0x5865F2 if sprint.is_active else (0x57F287 if sprint.is_closed else 0xFEE75C)

    embed = discord.Embed(
        title=f"{status_emoji} Sprint: {sprint.name} (#{sprint.sprint_id})"[:256],
        color=color,
    )
    if sprint.goal:
        embed.description = f"🎯 **Sprint Goal:** {sprint.goal[:3500]}\n"
    else:
        embed.description = ""

    embed.description = (
        embed.description
        + f"\n**Task Completion:** {_progress_bar(sprint.completion_pct)} "
        f"({sprint.completed_tasks}/{sprint.total_tasks} Tasks)\n"
        f"**Story Points Burnt:** {_progress_bar(sprint.points_completion_pct)} "
        f"({sprint.completed_points}/{sprint.total_points} Points)\n"
    )[:4096]

    status_str = sprint.status.capitalize()
    embed.add_field(name="📊 Status", value=f"`{status_str}`", inline=True)

    if sprint.start_date:
        ts = int(sprint.start_date.timestamp())
        embed.add_field(name="🚀 Start Date", value=f"<t:{ts}:D>", inline=True)
    if sprint.end_date:
        ts = int(sprint.end_date.timestamp())
        days_left = sprint.days_remaining
        time_str = f"<t:{ts}:R>" if days_left is not None else f"<t:{ts}:D>"
        embed.add_field(name="⏳ Target End", value=time_str, inline=True)

    embed.set_footer(text=f"Project #{sprint.project_id} · To-Do List Bot Gen 5.0 Agile")
    return embed


def build_velocity_embed(stats: VelocityStats, lang: str = "th") -> discord.Embed:
    """Build a Team Velocity and Capacity Forecasting embed."""
    embed = discord.Embed(
        title="📈 Team Velocity & Sprint Capacity Forecast",
        color=0x5865F2,
    )
    embed.description = (
        f"**Average Velocity:** `⚡ {stats.average_velocity} Story Points / Sprint`\n"
        f"**Remaining Backlog:** `{stats.backlog_tasks_count} Tasks` · `{stats.backlog_points} Points`\n"
        f"**Forecast to Clear:** `🎯 ~{stats.forecast_sprints} Sprints`\n"
    )

    if stats.sprint_history:
        history_lines = []
        for name, pts in stats.sprint_history:
            bar = "█" * min(15, max(1, int(pts // 2)))
            history_lines.append(f"• **{name}**: `{bar}` **{pts} pts**")
        embed.add_field(
            name="📊 Closed Sprints History (Last 5)",
            value="\n".join(history_lines),
            inline=False,
        )
    else:
        embed.add_field(
            name="📊 Closed Sprints History",
            value="*No closed sprints yet. Complete your first sprint to track team velocity!*",
            inline=False,
        )

    embed.set_footer(text=f"Project #{stats.project_id} · Formula: Avg Points = Sum(Completed) / Sprints")
    return embed


def build_poker_embed(session: PlanningPokerSession, lang: str = "th") -> discord.Embed:
    """Build the Planning Poker voting embed."""
    embed = discord.Embed(
        title=f"🃏 Planning Poker: Task #{session.task_id}"[:256],
        description=(
            f"**Task Title:** {str(session.task_title)[:1500]}\n\n"
            f"*Click a Fibonacci card below to cast your secret vote!*"
        )[:4096],
        color=0x5865F2,
    )

    if not session.is_revealed:
        # Hide individual votes, show list of who has voted
        if session.votes:
            voters = [f"• <@{uid}> `[Voted 🔒]`" for uid in list(session.votes)[:25]]
            if len(session.votes) > 25:
                voters.append(f"… +{len(session.votes) - 25} more")
            embed.add_field(
                name=f"👥 Participants Voted ({session.voter_count})",
                value="\n".join(voters)[:1024],
                inline=False,
            )
        else:
            embed.add_field(
                name="👥 Participants",
                value="*Waiting for votes...*",
                inline=False,
            )
    else:
        # Revealed! Show all individual votes and computed consensus metrics
        vote_items = list(session.votes.items())
        vote_lines = [f"• <@{uid}>: **{pts} points**" for uid, pts in vote_items[:25]]
        if len(vote_items) > 25:
            vote_lines.append(f"… +{len(vote_items) - 25} more")
        embed.add_field(
            name=f"🃏 Revealed Cards ({session.voter_count} Votes)",
            value=("\n".join(vote_lines) if vote_lines else "*No votes cast*")[:1024],
            inline=False,
        )
        consensus = session.consensus
        consensus_text = f"🎯 Consensus: **{consensus} Points**" if consensus is not None else "⚠️ Divergent (Discussion recommended)"
        embed.add_field(
            name="📊 Statistics & Recommendation",
            value=(
                f"• **Mean (Average):** `{session.mean}`\n"
                f"• **Median:** `{session.median}`\n"
                f"• **Recommended Fibonacci:** `{session.nearest_fibonacci} Points`\n"
                f"• **Consensus Check:** {consensus_text}"
            ),
            inline=False,
        )
        embed.color = 0x57F287

    embed.set_footer(text=f"Host: User #{session.host_id} · Fibonacci: 1, 2, 3, 5, 8, 13, 21")
    return embed


def build_epic_embed(epic: Epic, tasks: list[dict[str, Any]], lang: str = "th") -> discord.Embed:
    """Build Epic view with Hierarchical Tree View."""
    color = _safe_hex_color(epic.color, default=0x5865F2)
    embed = discord.Embed(
        title=f"👑 Epic: {epic.name} (#{epic.epic_id})"[:256],
        color=color,
    )
    if epic.description:
        embed.description = f"{epic.description[:3500]}\n\n"
    else:
        embed.description = ""

    embed.description = (
        embed.description
        + f"**Progress:** {_progress_bar(epic.progress_pct)} "
        f"({epic.completed_tasks}/{epic.total_tasks} Tasks · {epic.completed_points}/{epic.total_points} Points)\n"
    )[:4096]

    if not tasks:
        embed.add_field(name="📋 Tasks in Epic", value="*No tasks attached yet. Use `/epic attach` to add tasks.*", inline=False)
    else:
        lines: list[str] = []
        total_len = 0
        shown = 0
        for t_info in tasks[:12]:
            tid = t_info["task_id"]
            name = str(t_info["task"])[:40]
            pts = f"({t_info['story_points']} pts)" if t_info.get("story_points") else ""
            status_ico = (
                "✅" if t_info["status"] == "Completed"
                else ("⚡" if t_info["status"] in ("In_Progress", "In Progress")
                      else ("🔎" if t_info["status"] == "In_Review" else "📋"))
            )
            block = [f"{status_ico} `#{tid}` **{name}** {pts}"]

            # Subtasks indentation
            for st in t_info.get("subtasks", [])[:3]:
                st_ico = "✅" if st["status"] == "Completed" else "↳"
                block.append(f"  {st_ico} `#{st['task_id']}` *{str(st['task'])[:30]}*")

            block_str = "\n".join(block)
            if total_len + len(block_str) + 40 > 1000:
                break
            lines.extend(block)
            total_len += len(block_str) + 1
            shown += 1

        if len(tasks) > shown:
            lines.append(f"... +{len(tasks) - shown} more tasks")
        embed.add_field(name="🌳 Hierarchical Task Tree", value="\n".join(lines)[:1024], inline=False)

    embed.set_footer(text=f"Project #{epic.project_id} · Status: {epic.status.capitalize()}")
    return embed


def build_retro_embed(
    sprint_id: int,
    board: dict[str, list[RetroCard]],
    lang: str = "th",
    user_id: Optional[str] = None,
) -> discord.Embed:
    """Build the Interactive Sprint Retrospective Board."""
    embed = discord.Embed(
        title=f"🏁 Sprint Retrospective Board (Sprint #{sprint_id})",
        description="Share your insights and vote on team improvement action items!",
        color=0x5865F2,
    )

    def _format_retro_col(cards: list[RetroCard], icon: str, empty_text: str, show_id: bool = False) -> str:
        if not cards:
            return empty_text
        lines: list[str] = []
        total_len = 0
        for c in cards[:8]:
            author_str = f"<@{c.author_id}>" if c.author_id else "Anonymous"
            id_part = f"`#{c.retro_id}` " if show_id else ""
            content_clip = (c.content[:110] + "…") if len(c.content) > 110 else c.content
            line = f"• **{c.votes} {icon}** {id_part}{content_clip} *(by {author_str})*"
            if total_len + len(line) + 1 > 1000:
                lines.append("…")
                break
            lines.append(line)
            total_len += len(line) + 1
        return "\n".join(lines)[:1024]

    # 1. What Went Well
    well_cards = board.get(RetroColumn.WELL.value, [])
    embed.add_field(
        name=f"🌟 What Went Well ({len(well_cards)})",
        value=_format_retro_col(well_cards, "🌟", "*No cards yet*"),
        inline=False,
    )

    # 2. What Could Be Improved
    imp_cards = board.get(RetroColumn.IMPROVE.value, [])
    embed.add_field(
        name=f"🔧 What Could Be Improved ({len(imp_cards)})",
        value=_format_retro_col(imp_cards, "🔧", "*No cards yet*"),
        inline=False,
    )

    # 3. Action Items
    act_cards = board.get(RetroColumn.ACTION.value, [])
    embed.add_field(
        name=f"🎯 Action Items ({len(act_cards)})",
        value=_format_retro_col(act_cards, "🎯", "*No action items yet*", show_id=True),
        inline=False,
    )

    if user_id:
        rem_votes = service.get_user_remaining_votes(sprint_id, user_id)
        embed.set_footer(text=f"Your Remaining Dot Votes: {rem_votes}/3 · Sprint #{sprint_id}")
    else:
        embed.set_footer(text=f"Dot Voting: 3 votes per team member · Sprint #{sprint_id}")

    return embed


# ─────────────────────────────────────────────────────────────────────────────
# 2. Interactive Views & Modals
# ─────────────────────────────────────────────────────────────────────────────

class PlanningPokerView(ui.View):
    """Interactive planning poker voting action row."""

    def __init__(
        self,
        task_id: int,
        host_id: str,
        lang: str = "th",
        *,
        session: Optional[PlanningPokerSession] = None,
        project_id: Optional[int] = None,
        project_guild_id: Optional[str] = None,
    ) -> None:
        super().__init__(timeout=600)
        self.task_id = task_id
        self.host_id = host_id
        self.lang = lang
        self._session = session
        self.project_id = project_id
        self.project_guild_id = project_guild_id

    async def on_timeout(self) -> None:
        current = service.get_poker_session(self.task_id)
        if self._session is None or current is self._session:
            service.close_poker_session(self.task_id)

    def _is_host_or_home_admin(self, interaction: discord.Interaction) -> bool:
        uid = str(interaction.user.id)
        if uid == self.host_id:
            return True
        is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator
        if not is_admin:
            return False
        if self.project_guild_id:
            caller_gid = str(interaction.guild.id) if interaction.guild else ""
            return caller_gid == str(self.project_guild_id)
        return True

    async def _can_vote(self, interaction: discord.Interaction) -> bool:
        if self._is_host_or_home_admin(interaction):
            return True
        if self.project_id is None:
            return True
        uid = str(interaction.user.id)
        from collaboration import service as collab_service
        role = await collab_service.get_member_role(int(self.project_id), uid)
        return role is not None

    async def _handle_vote(self, interaction: discord.Interaction, points: int) -> None:
        if not await self._can_vote(interaction):
            await interaction.response.send_message(t("proj_no_permission", self.lang), ephemeral=True)
            return
        uid = str(interaction.user.id)
        ok = service.cast_poker_vote(self.task_id, uid, points)
        if not ok:
            await interaction.response.send_message("❌ This poker session has already been revealed or ended.", ephemeral=True)
            return

        # Acknowledge the voter's interaction immediately (<3s) before editing the shared message
        await interaction.response.send_message(
            t("poker_voted", self.lang, task_id=self.task_id, points=points),
            ephemeral=True,
        )

        session = service.get_poker_session(self.task_id)
        if session and interaction.message is not None:
            new_embed = build_poker_embed(session, self.lang)
            try:
                await interaction.message.edit(embed=new_embed, view=self)
            except Exception:
                pass

    @ui.button(label="1", style=discord.ButtonStyle.secondary, row=0)
    async def btn_1(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await self._handle_vote(interaction, 1)

    @ui.button(label="2", style=discord.ButtonStyle.secondary, row=0)
    async def btn_2(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await self._handle_vote(interaction, 2)

    @ui.button(label="3", style=discord.ButtonStyle.secondary, row=0)
    async def btn_3(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await self._handle_vote(interaction, 3)

    @ui.button(label="5", style=discord.ButtonStyle.secondary, row=0)
    async def btn_5(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await self._handle_vote(interaction, 5)

    @ui.button(label="8", style=discord.ButtonStyle.secondary, row=1)
    async def btn_8(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await self._handle_vote(interaction, 8)

    @ui.button(label="13", style=discord.ButtonStyle.secondary, row=1)
    async def btn_13(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await self._handle_vote(interaction, 13)

    @ui.button(label="21", style=discord.ButtonStyle.secondary, row=1)
    async def btn_21(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await self._handle_vote(interaction, 21)

    @ui.button(label="🃏 Reveal Cards", style=discord.ButtonStyle.primary, row=2)
    async def btn_reveal(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not self._is_host_or_home_admin(interaction):
            await interaction.response.send_message("❌ Only the poker host or a home-server admin can reveal the cards.", ephemeral=True)
            return

        session = service.reveal_poker(self.task_id)
        if not session:
            await interaction.response.send_message("❌ Poker session not found.", ephemeral=True)
            return

        # Disable Fibonacci buttons, enable save button
        for child in self.children:
            if isinstance(child, ui.Button) and child.label in [str(x) for x in FIBONACCI_POINTS]:
                child.disabled = True
        button.disabled = True
        self.btn_save.disabled = False

        new_embed = build_poker_embed(session, self.lang)
        await interaction.response.edit_message(embed=new_embed, view=self)

    @ui.button(label="💾 Save Points", style=discord.ButtonStyle.success, row=2, disabled=True)
    async def btn_save(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not self._is_host_or_home_admin(interaction):
            await interaction.response.send_message("❌ Only the poker host or a home-server admin can save points.", ephemeral=True)
            return

        session = service.get_poker_session(self.task_id)
        if not session or not session.votes:
            await interaction.response.send_message("❌ No votes recorded.", ephemeral=True)
            return

        final_pts = session.nearest_fibonacci
        await service.save_poker_points(self.task_id, final_pts)

        self.stop()
        await interaction.response.send_message(
            t("sprint_points_saved", self.lang, task_id=self.task_id, points=final_pts),
            ephemeral=False,
        )


class RetroAddCardModal(ui.Modal):
    """Modal for submitting a retrospective card."""

    def __init__(self, sprint_id: int, lang: str = "th") -> None:
        super().__init__(title="➕ Submit Retrospective Card")
        self.sprint_id = sprint_id
        self.lang = lang

        self.col_input = ui.TextInput(
            label="Column (well / improve / action)",
            placeholder="well, improve, or action",
            default="well",
            max_length=10,
            required=True,
        )
        self.content_input = ui.TextInput(
            label="Your Feedback / Action Item",
            style=discord.TextStyle.paragraph,
            placeholder="What went well or what should we improve?",
            max_length=500,
            required=True,
        )
        self.anon_input = ui.TextInput(
            label="Anonymous? (yes / no)",
            placeholder="Type 'yes' to hide your username",
            default="no",
            max_length=5,
            required=False,
        )
        self.add_item(self.col_input)
        self.add_item(self.content_input)
        self.add_item(self.anon_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        col_raw = self.col_input.value.strip().lower()
        if col_raw not in ("well", "improve", "action"):
            await interaction.response.send_message("❌ Invalid column! Please enter 'well', 'improve', or 'action'.", ephemeral=True)
            return

        content = self.content_input.value.strip()
        is_anon = self.anon_input.value.strip().lower() in ("yes", "y", "true")
        author_id = None if is_anon else str(interaction.user.id)

        try:
            await service.add_retro_card(self.sprint_id, col_raw, content, author_id)
            await interaction.response.send_message(t("retro_card_submitted", self.lang, sprint_id=self.sprint_id), ephemeral=True)
        except Exception as exc:
            await interaction.response.send_message(f"❌ Error submitting card: {exc}", ephemeral=True)


class RetroDotVoteSelect(ui.Select):
    """Dropdown to spend a dot vote on an Action Item or Improvement card."""

    def __init__(self, sprint_id: int, cards: list[RetroCard], lang: str = "th") -> None:
        self.sprint_id = sprint_id
        self.lang = lang
        options = []
        for c in cards[:25]:
            col_icon = "🌟" if c.column_type == "well" else ("🔧" if c.column_type == "improve" else "🎯")
            options.append(
                discord.SelectOption(
                    label=f"{col_icon} #{c.retro_id}: {c.content[:70]}",
                    value=str(c.retro_id),
                    description=f"Current votes: {c.votes}",
                )
            )
        super().__init__(placeholder="Choose a card to spend 1 Dot Vote...", options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        retro_id = int(self.values[0])
        uid = str(interaction.user.id)
        try:
            new_votes = await service.vote_retro_card(retro_id, self.sprint_id, uid)
            await interaction.response.send_message(
                t("retro_dot_voted", self.lang, card_id=retro_id, votes=new_votes),
                ephemeral=True,
            )
        except service.DotVotesExhaustedError:
            await interaction.response.send_message(
                t("retro_dot_exhausted", self.lang, sprint_id=self.sprint_id),
                ephemeral=True,
            )
        except Exception as exc:
            await interaction.response.send_message(f"❌ Error: {exc}", ephemeral=True)


class RetroBoardView(ui.View):
    """Main interactive view for Sprint Retrospective Board."""

    def __init__(self, sprint_id: int, project_id: int, lang: str = "th") -> None:
        super().__init__(timeout=600)
        self.sprint_id = sprint_id
        self.project_id = project_id
        self.lang = lang

    async def _verify_project_access(
        self,
        interaction: discord.Interaction,
        *,
        require_write: bool = False,
    ) -> bool:
        """Ensure actor is an authorized member of this retrospective's project."""
        if not interaction.guild:
            await interaction.response.send_message(t("proj_guild_only", self.lang), ephemeral=True)
            return False
        uid = str(interaction.user.id)
        guild_id = str(interaction.guild.id)
        is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator
        from collaboration import service as collab_service
        try:
            proj = await collab_service.get_project(self.project_id, guild_id)
        except collab_service.ProjectNotFound:
            await interaction.response.send_message(t("proj_no_permission", self.lang), ephemeral=True)
            return False
        is_home_admin = bool(
            isinstance(interaction.user, discord.Member)
            and interaction.user.guild_permissions.administrator
            and guild_id == str(proj.guild_id)
        )
        if is_home_admin or proj.owner_id == uid:
            if require_write:
                from core.database import db
                if getattr(db, "_pool", None) is not None:
                    from utils.helpers import ensure_user
                    await ensure_user(uid, self.lang)
            return True
        role = await collab_service.get_member_role(self.project_id, uid)
        allowed = ("owner", "lead", "member") if require_write else ("owner", "lead", "member", "viewer")
        if role not in allowed:
            await interaction.response.send_message(t("proj_no_permission", self.lang), ephemeral=True)
            return False
        if require_write:
            from core.database import db
            if getattr(db, "_pool", None) is not None:
                from utils.helpers import ensure_user
                await ensure_user(uid, self.lang)
        return True

    @ui.button(label="➕ Add Card", style=discord.ButtonStyle.primary, row=0)
    async def btn_add_card(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not await self._verify_project_access(interaction, require_write=True):
            return
        modal = RetroAddCardModal(self.sprint_id, self.lang)
        await interaction.response.send_modal(modal)

    @ui.button(label="🗳️ Cast Dot Vote", style=discord.ButtonStyle.secondary, row=0)
    async def btn_vote(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not await self._verify_project_access(interaction, require_write=True):
            return
        board = await service.get_retro_board(self.sprint_id)
        all_cards = board[RetroColumn.WELL.value] + board[RetroColumn.IMPROVE.value] + board[RetroColumn.ACTION.value]
        if not all_cards:
            await interaction.response.send_message("❌ No cards submitted yet to vote on.", ephemeral=True)
            return

        vote_view = ui.View(timeout=120)
        vote_view.add_item(RetroDotVoteSelect(self.sprint_id, all_cards, self.lang))
        await interaction.response.send_message("Select a card to vote on:", view=vote_view, ephemeral=True)

    @ui.button(label="🔄 Refresh Board", style=discord.ButtonStyle.secondary, row=0)
    async def btn_refresh(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not await self._verify_project_access(interaction, require_write=False):
            return
        board = await service.get_retro_board(self.sprint_id)
        uid = str(interaction.user.id)
        new_embed = build_retro_embed(self.sprint_id, board, self.lang, user_id=uid)
        await interaction.response.edit_message(embed=new_embed, view=self)

    @ui.button(label="🚀 Convert Actions to Tasks", style=discord.ButtonStyle.success, row=1)
    async def btn_convert_actions(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not await self._verify_project_access(interaction, require_write=True):
            return
        await interaction.response.defer(ephemeral=False)
        uid = str(interaction.user.id)
        count = await service.convert_action_items_to_tasks(self.sprint_id, self.project_id, uid)
        if count > 0:
            button.disabled = True
            if interaction.message:
                try:
                    await interaction.message.edit(view=self)
                except discord.HTTPException:
                    pass
            await interaction.followup.send(
                t("retro_actions_converted", self.lang, count=count),
                ephemeral=False,
            )
        else:
            await interaction.followup.send("ℹ️ No Action Items found on this board to convert.", ephemeral=True)


class SprintCloseConfirmView(ui.View):
    """Confirmation view when closing a sprint with carryover options."""

    def __init__(self, sprint_id: int, project_id: int, lang: str = "th") -> None:
        super().__init__(timeout=120)
        self.sprint_id = sprint_id
        self.project_id = project_id
        self.lang = lang

    @ui.button(label="📦 Return Unfinished to Backlog", style=discord.ButtonStyle.primary)
    async def btn_backlog(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        try:
            sprint, done_cnt, carried_cnt, pts = await service.close_sprint(
                self.sprint_id, self.project_id, uid, carryover_target="backlog"
            )
        except Exception as exc:
            log.error("SprintCloseConfirmView close_sprint failed: %s", exc)
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        self.stop()
        summary_msg = t(
            "sprint_closed_summary",
            self.lang,
            sprint_id=self.sprint_id,
            done_cnt=done_cnt,
            carried_cnt=carried_cnt,
            pts=pts,
        )
        embed = discord.Embed(
            title=summary_msg,
            description=(
                f"• Completed Tasks: `{done_cnt}`\n"
                f"• Story Points Burnt: `{pts}`\n"
                f"• Unfinished Tasks Returned to Backlog: `{carried_cnt}`"
            ),
            color=0x57F287,
        )
        await interaction.followup.send(embed=embed, ephemeral=False)

    @ui.button(label="❌ Cancel", style=discord.ButtonStyle.secondary)
    async def btn_cancel(self, interaction: discord.Interaction, button: ui.Button) -> None:
        self.stop()
        await interaction.response.send_message("Cancelled sprint closure.", ephemeral=True)

