"""
discord_native/ux_views.py — Interactive Discord UI Views & Modals for Pillar 12:
  - Feature 69: InboxTriageView (+ Delegate & Category Modals)
  - Feature 70: ConsensusPollView (+ RankedBallotModal & ImpactEffortModal)
  - Feature 72: MyWorkspaceHubView (Multi-Tab Cross-Guild Command Center)
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import re
from typing import Optional

import discord
from discord import ui

from discord_native import inbox_service, vote_engine, workspace_service
from locales.i18n import t
from utils.helpers import format_deadline, progress_bar

log = logging.getLogger(__name__)

_PRIO_ICONS = ["⬜", "🟦", "🟩", "🟨", "🟧", "🟥", "🔴", "🆘"]


# ═════════════════════════════════════════════════════════════════════════════
# Feature 69 — Interactive Triage & Clarification Inbox UI
# ═════════════════════════════════════════════════════════════════════════════

def build_inbox_embed(
    items: list[inbox_service.InboxItem],
    index: int,
    *,
    lang: str = "th",
    tz_name: str = "Asia/Bangkok",
    status_note: str = "",
) -> discord.Embed:
    if not items:
        embed = discord.Embed(
            title=t("inbox_zero_title", lang)[:256],
            description=(f"{status_note}\n\n" if status_note else "") + t("inbox_zero_desc", lang),
            color=0x57F287,
        )
        embed.set_footer(text=t("footer_text", lang))
        return embed

    idx = max(0, min(index, len(items) - 1))
    item = items[idx]
    prio_icon = _PRIO_ICONS[min(item.priority, 7)]
    gap_labels = {
        "deadline": "📅 Deadline",
        "priority": "⚡ Priority (P0)",
        "category": "🏷️ Category",
        "assignee": "👥 Assignee",
    }
    missing_str = " · ".join(gap_labels.get(g, g) for g in item.missing_fields)
    dl_str = format_deadline(item.deadline, tz_name) if item.deadline else "—"

    desc_parts: list[str] = []
    if status_note:
        desc_parts.append(f"> {status_note}\n")
    desc_parts.append(f"### {prio_icon} `#{item.task_id}` {item.task[:180]}")
    desc_parts.append(f"⚠️ **{t('inbox_missing_label', lang)}:** {missing_str}")

    embed = discord.Embed(
        title=t("inbox_card_title", lang, cur=idx + 1, total=len(items))[:256],
        description="\n".join(desc_parts)[:4096],
        color=0xFEE75C if item.wsjf_score < 60 else 0xED4245,
    )
    embed.add_field(name="📊 WSJF Urgency (F99)", value=f"`{item.wsjf_score:.1f} / 100`", inline=True)
    embed.add_field(name="📅 Deadline", value=f"`{dl_str}`", inline=True)
    embed.add_field(name="⏳ Age", value=f"`{item.age_days:.1f}d`", inline=True)
    if item.tags:
        embed.add_field(name="🏷️ Tags", value=f"`{item.tags[:100]}`", inline=True)
    if item.project_id:
        embed.add_field(name="📁 Project", value=f"`#{item.project_id}`", inline=True)
    embed.set_footer(text=t("footer_text", lang))
    return embed


class _InboxDelegateModal(ui.Modal):
    def __init__(self, view: "InboxTriageView", task_id: int) -> None:
        super().__init__(title=t("inbox_delegate_modal_title", view.lang)[:45])
        self._parent_view = view
        self._task_id = task_id
        self.user_input = ui.TextInput(
            label=t("inbox_delegate_user_label", view.lang)[:45],
            placeholder="@user or numeric Discord User ID",
            required=True,
            max_length=40,
        )
        self.add_item(self.user_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        is_admin = bool(
            isinstance(interaction.user, discord.Member)
            and interaction.user.guild_permissions.administrator
        )
        try:
            target_uid = await inbox_service.triage_delegate(
                self._task_id,
                self._parent_view.user_id,
                self.user_input.value,
                guild_id=self._parent_view.guild_id,
                is_guild_admin=is_admin,
            )
            await self._parent_view._reload_and_edit(
                interaction, note=f"🤝 Delegated `#{self._task_id}` to <@{target_uid}>"
            )
        except Exception as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)


class _InboxCategoryModal(ui.Modal):
    def __init__(self, view: "InboxTriageView", task_id: int) -> None:
        super().__init__(title=t("inbox_category_modal_title", view.lang)[:45])
        self._parent_view = view
        self._task_id = task_id
        self.cat_input = ui.TextInput(
            label=t("inbox_category_id_label", view.lang)[:45],
            placeholder="Category ID (check /category list)",
            required=True,
            max_length=12,
        )
        self.add_item(self.cat_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        raw = self.cat_input.value.strip().lstrip("#")
        if not raw.isdigit():
            await interaction.followup.send(t("err_input_invalid", self._parent_view.lang, detail="category_id"), ephemeral=True)
            return
        try:
            cid = await inbox_service.triage_set_category(
                self._task_id, self._parent_view.user_id, int(raw)
            )
            note = (
                f"🏷️ Set category `#{cid}` on `#{self._task_id}`"
                if cid is not False
                else f"⚠️ Could not update category on `#{self._task_id}`"
            )
            await self._parent_view._reload_and_edit(interaction, note=note)
        except Exception as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)


class _InboxPrioritySelect(ui.Select):
    def __init__(self, view: "InboxTriageView") -> None:
        self._parent_view = view
        options = [
            discord.SelectOption(label=f"{_PRIO_ICONS[p]} Priority P{p}", value=str(p))
            for p in range(1, 8)
        ]
        super().__init__(
            placeholder=t("inbox_set_prio_placeholder", view.lang)[:100],
            options=options,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        v = self._parent_view
        if str(interaction.user.id) != v.user_id:
            await interaction.response.send_message(t("permission_denied", v.lang), ephemeral=True)
            return
        cur = v.current_item
        if not cur:
            await interaction.response.defer(ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        prio = int(self.values[0])
        res = await inbox_service.triage_set_priority(cur.task_id, v.user_id, prio)
        note = (
            f"⚡ Set `#{cur.task_id}` to **P{prio}**"
            if res is not False
            else f"⚠️ Could not update priority on `#{cur.task_id}`"
        )
        await v._reload_and_edit(interaction, note=note)


class InboxTriageView(ui.View):
    """Single-card WSJF-ranked Clarification Inbox with 1-click triage buttons."""

    def __init__(
        self,
        user_id: str,
        items: list[inbox_service.InboxItem],
        *,
        guild_id: Optional[str] = None,
        lang: str = "th",
        tz_name: str = "Asia/Bangkok",
        timeout: float = 300.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.user_id = str(user_id)
        self.guild_id = guild_id
        self.lang = lang
        self.tz_name = tz_name
        self.items = items
        self.index = 0
        self._rebuild()

    @property
    def current_item(self) -> Optional[inbox_service.InboxItem]:
        if not self.items:
            return None
        self.index = max(0, min(self.index, len(self.items) - 1))
        return self.items[self.index]

    def _rebuild(self) -> None:
        self.clear_items()
        if not self.items:
            btn_ref = ui.Button(label="🔄 Refresh", style=discord.ButtonStyle.secondary, row=0)
            btn_ref.callback = self._on_refresh
            self.add_item(btn_ref)
            return

        b_today = ui.Button(label="📅 Today", style=discord.ButtonStyle.success, row=0)
        b_today.callback = self._make_dl_cb("today")
        b_tmrw = ui.Button(label="🌅 Tomorrow", style=discord.ButtonStyle.primary, row=0)
        b_tmrw.callback = self._make_dl_cb("tomorrow")
        b_defer = ui.Button(label="📆 Defer +1w", style=discord.ButtonStyle.secondary, row=0)
        b_defer.callback = self._make_dl_cb("defer_1w")
        b_skip = ui.Button(label="⏭️ Skip", style=discord.ButtonStyle.secondary, row=0)
        b_skip.callback = self._on_skip
        for b in (b_today, b_tmrw, b_defer, b_skip):
            self.add_item(b)

        self.add_item(_InboxPrioritySelect(self))

        b_del = ui.Button(label="🤝 Delegate", style=discord.ButtonStyle.secondary, row=2)
        b_del.callback = self._on_delegate
        b_cat = ui.Button(label="🏷️ Category", style=discord.ButtonStyle.secondary, row=2)
        b_cat.callback = self._on_category
        b_trash = ui.Button(label="🗑️ Trash", style=discord.ButtonStyle.danger, row=2)
        b_trash.callback = self._on_trash
        b_ref = ui.Button(label="🔄 Refresh", style=discord.ButtonStyle.secondary, row=2)
        b_ref.callback = self._on_refresh
        for b in (b_del, b_cat, b_trash, b_ref):
            self.add_item(b)

    async def _guard(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return False
        return True

    async def _reload_and_edit(self, interaction: discord.Interaction, *, note: str = "") -> None:
        self.items = await inbox_service.fetch_triage_inbox(self.user_id, guild_id=self.guild_id)
        if self.items and self.index >= len(self.items):
            self.index = 0
        self._rebuild()
        embed = build_inbox_embed(self.items, self.index, lang=self.lang, tz_name=self.tz_name, status_note=note)
        await interaction.edit_original_response(embed=embed, view=self)

    def _make_dl_cb(self, preset: str):
        async def _cb(interaction: discord.Interaction) -> None:
            if not await self._guard(interaction):
                return
            cur = self.current_item
            if not cur:
                return
            await interaction.response.defer(ephemeral=True)
            iso = await inbox_service.triage_set_deadline_preset(
                cur.task_id, self.user_id, preset, self.tz_name
            )
            note = (
                f"📅 Updated `#{cur.task_id}` deadline → `{format_deadline(iso, self.tz_name)}`"
                if iso
                else f"⚠️ Could not update deadline on `#{cur.task_id}`"
            )
            await self._reload_and_edit(interaction, note=note)
        return _cb

    async def _on_skip(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        if self.items:
            self.index = (self.index + 1) % len(self.items)
        embed = build_inbox_embed(self.items, self.index, lang=self.lang, tz_name=self.tz_name)
        await interaction.response.edit_message(embed=embed, view=self)

    async def _on_delegate(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        cur = self.current_item
        if not cur:
            return
        await interaction.response.send_modal(_InboxDelegateModal(self, cur.task_id))

    async def _on_category(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        cur = self.current_item
        if not cur:
            return
        await interaction.response.send_modal(_InboxCategoryModal(self, cur.task_id))

    async def _on_trash(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        cur = self.current_item
        if not cur:
            return
        await interaction.response.defer(ephemeral=True)
        ok = await inbox_service.triage_trash(cur.task_id, self.user_id, guild_id=self.guild_id)
        note = f"🗑️ Moved `#{cur.task_id}` to Recycle Bin" if ok else f"⚠️ Could not trash `#{cur.task_id}`"
        await self._reload_and_edit(interaction, note=note)

    async def _on_refresh(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        await self._reload_and_edit(interaction)


# ═════════════════════════════════════════════════════════════════════════════
# Feature 70 — Weighted & Ranked-Choice Consensus Polls UI
# ═════════════════════════════════════════════════════════════════════════════

_QUADRANT_BADGES = {
    "quick_win": "🚀 Quick Win",
    "major_project": "🎯 Major Project",
    "fill_in": "🧩 Fill-In",
    "low_roi": "⚠️ Low ROI",
}


def build_poll_embed(
    poll: vote_engine.ConsensusPoll,
    ballots: list[vote_engine.WeightedBallot],
    *,
    lang: str = "th",
    detailed: bool = False,
) -> discord.Embed:
    mode_labels = {
        "schulze": "Schulze Condorcet + Bradley–Terry (F127)",
        "irv": "Ranked-Choice Instant-Runoff (IRV)",
        "impact_effort": "Impact-vs-Effort Scoring Matrix",
    }
    status_badge = "🟢 OPEN" if poll.status == "open" else "🔒 CLOSED"
    total_voters = len(ballots)
    total_weight = round(sum(b.weight for b in ballots), 2)

    opt_lines = [f"`{i + 1}.` **{opt}**" for i, opt in enumerate(poll.options)]
    embed = discord.Embed(
        title=f"🗳️ Poll #{poll.poll_id}: {poll.title[:200]}",
        description=(
            f"**Mode:** `{mode_labels.get(poll.mode, poll.mode)}` · **Status:** {status_badge}\n"
            f"**Ballots:** `{total_voters}` (total weight `{total_weight}`)\n\n"
            + "\n".join(opt_lines)
        )[:4096],
        color=0x5865F2 if poll.status == "open" else 0x95A5A6,
    )

    if not ballots:
        embed.add_field(
            name="📊 Standing",
            value=t("vote_no_ballots_yet", lang),
            inline=False,
        )
    elif poll.mode == "impact_effort":
        ie = vote_engine.compute_impact_effort(poll.options, ballots)
        lines = []
        for rank_i, st in enumerate(ie.items, start=1):
            badge = _QUADRANT_BADGES.get(st.quadrant, st.quadrant)
            lines.append(
                f"**#{rank_i}** {st.label[:45]} — Impact `{st.avg_impact}` / Effort `{st.avg_effort}` "
                f"· ROI `{st.roi_score}` ({badge})"
            )
        embed.add_field(name="📊 Impact-vs-Effort Ranking", value="\n".join(lines)[:1024], inline=False)
    elif poll.mode == "irv":
        irv = vote_engine.compute_irv(poll.options, ballots)
        rank_lines = [
            f"{'🏆' if pos == 0 else f'#{pos + 1}'} **{poll.options[idx]}**"
            for pos, idx in enumerate(irv.ranking)
        ]
        embed.add_field(name="🏆 Ranked-Choice IRV Standing", value="\n".join(rank_lines)[:1024], inline=False)
        if irv.rounds and detailed:
            trace = []
            for rd in irv.rounds[:6]:
                scores_s = ", ".join(f"#{i + 1}:{w:.1f}" for i, w in sorted(rd.tallies.items()))
                suffix = (
                    f" → 🏆 #{rd.winner + 1}" if rd.winner is not None
                    else (f" → ❌ elim #{rd.eliminated + 1}" if rd.eliminated is not None else "")
                )
                trace.append(f"R{rd.round_num}: {scores_s}{suffix}")
            embed.add_field(name="🔄 IRV Elimination Trace", value="\n".join(trace)[:1024], inline=False)
    else:
        sch = vote_engine.compute_schulze(poll.options, ballots)
        bt = vote_engine.compute_bradley_terry(poll.options, ballots, pairwise_d=sch.pairwise_d)
        lines = []
        for pos, idx in enumerate(sch.ranking):
            medal = "🏆" if pos == 0 else f"`#{pos + 1}`"
            bt_pct = bt.strengths.get(idx, 0.0) * 100.0
            cw = " ⭐Condorcet" if sch.condorcet_winner == idx else ""
            lines.append(
                f"{medal} **{poll.options[idx]}** — Beatpaths `{sch.beatpath_wins[idx]}/{len(poll.options) - 1}` "
                f"· BT Strength `{bt_pct:.1f}%`{cw}"
            )
        embed.add_field(
            name="🏆 Schulze Beatpath & Bradley–Terry (F127)",
            value="\n".join(lines)[:1024],
            inline=False,
        )
        if detailed and len(poll.options) >= 2:
            embed.add_field(
                name="📐 Bradley–Terry MLE Diagnostics",
                value=(
                    f"Win Prob (#1 vs #2): `{bt.top_win_prob_vs_second * 100:.1f}%` · "
                    f"MM Iterations: `{bt.iterations}` (`{'converged' if bt.converged else 'capped'}`)"
                ),
                inline=False,
            )

    if poll.role_weights:
        rw_txt = ", ".join(f"<@&{rid}>×{w}" for rid, w in list(poll.role_weights.items())[:6])
        embed.add_field(name="⚖️ Role Weights", value=rw_txt[:1024], inline=False)

    embed.set_footer(text=t("footer_text", lang))
    return embed


async def build_poll_embed_async(
    poll: vote_engine.ConsensusPoll,
    ballots: list[vote_engine.WeightedBallot],
    lang: str = "th",
    *,
    detailed: bool = False,
) -> discord.Embed:
    """Async wrapper that offloads heavy vote tallies (>= 50 ballots) to a worker thread."""
    if len(ballots) >= 50:
        return await asyncio.to_thread(build_poll_embed, poll, ballots, lang=lang, detailed=detailed)
    return build_poll_embed(poll, ballots, lang=lang, detailed=detailed)


class _RankedBallotModal(ui.Modal):
    def __init__(self, poll: vote_engine.ConsensusPoll, lang: str) -> None:
        super().__init__(title=f"Rank Options (Poll #{poll.poll_id})"[:45])
        self.poll = poll
        self.lang = lang
        example = ", ".join(str(i + 1) for i in range(min(4, len(poll.options))))
        self.rank_input = ui.TextInput(
            label="Preference Order (1=first, e.g. 2, 1, 3)",
            placeholder=f"Enter option numbers best→worst, e.g. {example}",
            required=True,
            max_length=120,
        )
        self.add_item(self.rank_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        nums = [int(x) for x in re.findall(r"\d+", self.rank_input.value)]
        n = len(self.poll.options)
        ranking: list[int] = []
        seen: set[int] = set()
        for num in nums:
            idx = num - 1
            if 0 <= idx < n and idx not in seen:
                seen.add(idx)
                ranking.append(idx)
        if not ranking:
            await interaction.followup.send(
                t("vote_invalid_ballot", self.lang, max_opt=n), ephemeral=True
            )
            return

        fresh_poll = await vote_engine.get_poll(self.poll.poll_id)
        now_utc = datetime.now(timezone.utc)
        closes_at = fresh_poll.closes_at if fresh_poll else None
        if closes_at is not None and closes_at.tzinfo is None:
            closes_at = closes_at.replace(tzinfo=timezone.utc)
        if not fresh_poll or fresh_poll.status != "open" or (closes_at is not None and closes_at <= now_utc):
            await interaction.followup.send(t("vote_poll_closed", self.lang), ephemeral=True)
            return

        role_ids = [r.id for r in getattr(interaction.user, "roles", [])]
        weight = vote_engine.compute_voter_weight(role_ids, fresh_poll.role_weights)
        await vote_engine.cast_vote(
            poll_id=fresh_poll.poll_id,
            user_id=str(interaction.user.id),
            weight=weight,
            ranking=ranking,
        )
        poll = await vote_engine.get_poll(fresh_poll.poll_id) or fresh_poll
        ballots = await vote_engine.fetch_poll_ballots(poll.poll_id)
        embed = await build_poll_embed_async(poll, ballots, lang=self.lang)
        if interaction.message:
            try:
                await interaction.message.edit(embed=embed)
            except Exception:
                pass
        ranked_names = " > ".join(poll.options[i] for i in ranking)
        await interaction.followup.send(
            t("vote_ballot_recorded", self.lang, summary=ranked_names[:200], weight=weight),
            ephemeral=True,
        )


class _ImpactEffortModal(ui.Modal):
    def __init__(self, poll: vote_engine.ConsensusPoll, lang: str) -> None:
        super().__init__(title=f"Impact/Effort (Poll #{poll.poll_id})"[:45])
        self.poll = poll
        self.lang = lang
        self.scores_input = ui.TextInput(
            label="Format per line: option_num: impact/effort",
            style=discord.TextStyle.paragraph,
            placeholder="1: 9/3\n2: 7/8\n3: 6/2  (1..10 scale)",
            required=True,
            max_length=400,
        )
        self.add_item(self.scores_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        n = len(self.poll.options)
        scores: dict[int, tuple[float, float]] = {}
        for line in self.scores_input.value.splitlines():
            m = re.match(r"^\s*#?(\d+)\s*[:=]\s*(\d+(?:\.\d+)?)\s*[/,\s]+\s*(\d+(?:\.\d+)?)\s*$", line)
            if not m:
                continue
            idx = int(m.group(1)) - 1
            if 0 <= idx < n:
                imp = max(1.0, min(10.0, float(m.group(2))))
                eff = max(1.0, min(10.0, float(m.group(3))))
                scores[idx] = (imp, eff)
        if not scores:
            await interaction.followup.send(
                t("vote_invalid_ie_ballot", self.lang), ephemeral=True
            )
            return

        fresh_poll = await vote_engine.get_poll(self.poll.poll_id)
        now_utc = datetime.now(timezone.utc)
        closes_at = fresh_poll.closes_at if fresh_poll else None
        if closes_at is not None and closes_at.tzinfo is None:
            closes_at = closes_at.replace(tzinfo=timezone.utc)
        if not fresh_poll or fresh_poll.status != "open" or (closes_at is not None and closes_at <= now_utc):
            await interaction.followup.send(t("vote_poll_closed", self.lang), ephemeral=True)
            return

        role_ids = [r.id for r in getattr(interaction.user, "roles", [])]
        weight = vote_engine.compute_voter_weight(role_ids, fresh_poll.role_weights)
        await vote_engine.cast_vote(
            poll_id=fresh_poll.poll_id,
            user_id=str(interaction.user.id),
            weight=weight,
            scores=scores,
        )
        poll = await vote_engine.get_poll(fresh_poll.poll_id) or fresh_poll
        ballots = await vote_engine.fetch_poll_ballots(poll.poll_id)
        embed = await build_poll_embed_async(poll, ballots, lang=self.lang)
        if interaction.message:
            try:
                await interaction.message.edit(embed=embed)
            except Exception:
                pass
        await interaction.followup.send(
            t("vote_ballot_recorded", self.lang, summary=f"{len(scores)} option(s) scored", weight=weight),
            ephemeral=True,
        )


class ConsensusPollView(ui.View):
    def __init__(self, poll: vote_engine.ConsensusPoll, lang: str = "th", timeout: float = 3600.0) -> None:
        super().__init__(timeout=timeout)
        self.poll_id = poll.poll_id
        self.mode = poll.mode
        self.lang = lang
        self._build_buttons(is_open=(poll.status == "open"))

    def _build_buttons(self, *, is_open: bool) -> None:
        self.clear_items()
        vote_label = "📊 Score Impact/Effort" if self.mode == "impact_effort" else "🗳️ Cast Ranked Ballot"
        b_vote = ui.Button(label=vote_label, style=discord.ButtonStyle.primary, disabled=not is_open, row=0)
        b_vote.callback = self._on_vote
        b_res = ui.Button(label="📈 Live Math Results", style=discord.ButtonStyle.secondary, row=0)
        b_res.callback = self._on_results
        b_close = ui.Button(label="🔒 Close Poll", style=discord.ButtonStyle.danger, disabled=not is_open, row=0)
        b_close.callback = self._on_close
        for b in (b_vote, b_res, b_close):
            self.add_item(b)

    async def _on_vote(self, interaction: discord.Interaction) -> None:
        poll = await vote_engine.get_poll(self.poll_id)
        if not poll or poll.status != "open":
            await interaction.response.send_message(t("vote_poll_closed", self.lang), ephemeral=True)
            return
        closes_at = poll.closes_at
        if closes_at is not None:
            if closes_at.tzinfo is None:
                closes_at = closes_at.replace(tzinfo=timezone.utc)
            if closes_at <= datetime.now(timezone.utc):
                await interaction.response.send_message(t("vote_poll_closed", self.lang), ephemeral=True)
                return
        if poll.mode == "impact_effort":
            await interaction.response.send_modal(_ImpactEffortModal(poll, self.lang))
        else:
            await interaction.response.send_modal(_RankedBallotModal(poll, self.lang))

    async def _on_results(self, interaction: discord.Interaction) -> None:
        poll = await vote_engine.get_poll(self.poll_id)
        if not poll:
            await interaction.response.send_message(t("vote_poll_not_found", self.lang, poll_id=self.poll_id), ephemeral=True)
            return
        ballots = await vote_engine.fetch_poll_ballots(poll.poll_id)
        embed = await build_poll_embed_async(poll, ballots, lang=self.lang, detailed=True)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def _on_close(self, interaction: discord.Interaction) -> None:
        is_admin = bool(
            isinstance(interaction.user, discord.Member)
            and (interaction.user.guild_permissions.administrator or interaction.user.guild_permissions.manage_guild)
        )
        try:
            poll = await vote_engine.close_poll(
                self.poll_id,
                str(interaction.user.id),
                is_guild_admin=is_admin,
                guild_id=str(interaction.guild_id) if interaction.guild_id else None,
                enforce_guild_scope=True,
            )
        except PermissionError:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return
        except Exception as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        ballots = await vote_engine.fetch_poll_ballots(poll.poll_id)
        self._build_buttons(is_open=False)
        embed = await build_poll_embed_async(poll, ballots, lang=self.lang, detailed=True)
        await interaction.response.edit_message(embed=embed, view=self)


# ═════════════════════════════════════════════════════════════════════════════
# Feature 72 — Cross-Guild Unified "My Workspace" Hub UI
# ═════════════════════════════════════════════════════════════════════════════

def _fmt_duration(seconds: int) -> str:
    s = max(0, int(seconds))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m:02d}m"
    return f"{m}m {sec:02d}s"


def build_workspace_embed(
    snap: workspace_service.WorkspaceSnapshot,
    *,
    tab: str = "overview",
    lang: str = "th",
    username: str = "",
) -> discord.Embed:
    title_prefix = f"🧭 {t('workspace_title', lang)}"
    if username:
        title_prefix = f"{title_prefix} — {username}"

    embed = discord.Embed(title=title_prefix[:256], color=0x5865F2)

    if tab == "tasks":
        if not snap.tasks:
            embed.description = f"✅ {t('workspace_no_tasks', lang)}"
        else:
            lines: list[str] = []
            for tk in snap.tasks[:15]:
                p_ico = _PRIO_ICONS[min(tk.priority, 7)]
                proj_tag = f" `[{tk.project_name[:18]}]`" if tk.project_name else ""
                fed_tag = " 🌐" if tk.is_federated else ""
                dl_tag = f" · `{format_deadline(tk.deadline, snap.tz_name)}`" if tk.deadline else ""
                lines.append(f"{p_ico} `#{tk.task_id}` **{tk.task[:45]}**{proj_tag}{fed_tag}{dl_tag}")
            embed.description = "\n".join(lines)[:4096]
    elif tab == "timers":
        sw = snap.stopwatch
        pm = snap.pomodoro
        sw_txt = (
            f"⏱️ Task `#{sw.task_id}` **{sw.task_title or ''}** — `{_fmt_duration(sw.elapsed_seconds)}` elapsed"
            if sw else "💤 No active stopwatch timer (`/time start`)"
        )
        pm_txt = (
            f"🍅 Phase `{pm.phase.upper()}` on `#{pm.task_id or '-'}` — `{_fmt_duration(pm.remaining_seconds)}` left"
            if pm else "💤 No active Pomodoro session (`/focus start`)"
        )
        embed.add_field(name="⏱️ Stopwatch Timer", value=sw_txt, inline=False)
        embed.add_field(name="🍅 Pomodoro Focus", value=pm_txt, inline=False)
    elif tab == "habits":
        if not snap.habits_pending:
            embed.description = f"🎉 All daily habits completed! (`{snap.habits_done_today}` done today)"
        else:
            lines = [
                f"{h.emoji} **{h.name[:45]}** · 🔥 `{h.current_streak}d` streak (`{h.habit_type}`)"
                for h in snap.habits_pending[:15]
            ]
            embed.description = (
                f"✅ Done today: `{snap.habits_done_today}` · ⏳ Remaining: `{len(snap.habits_pending)}`\n\n"
                + "\n".join(lines)
            )[:4096]
    elif tab == "quests":
        b_lines = [
            f"{'✅' if b.claimed else '🎯'} **{b.title[:45]}** — `{b.progress}/{b.target}` (`+{b.coins}🪙 +{b.exp}XP`)"
            for b in snap.bounties[:6]
        ]
        q_lines = [
            f"⚔️ **{q.title[:45]}** — {progress_bar(q.current_count, q.target_count, width=8)}"
            for q in snap.quests[:6]
        ]
        embed.add_field(
            name="📜 Daily Bounties",
            value="\n".join(b_lines)[:1024] if b_lines else "—",
            inline=False,
        )
        embed.add_field(
            name="⚔️ Active Guild Quests",
            value="\n".join(q_lines)[:1024] if q_lines else "—",
            inline=False,
        )
    else:
        # Overview tab
        embed.description = (
            f"🌐 **{snap.distinct_guild_count}** server(s) · "
            f"🔗 **{snap.federated_project_count}** federated project(s) · "
            f"📥 **{snap.inbox_gap_count}** inbox item(s) to triage"
        )
        top_tasks = snap.tasks[:5]
        tk_val = (
            "\n".join(
                f"{_PRIO_ICONS[min(tk.priority, 7)]} `#{tk.task_id}` **{tk.task[:40]}**"
                f"{' 🌐' if tk.is_federated else ''}"
                for tk in top_tasks
            )
            if top_tasks else f"✅ {t('workspace_no_tasks', lang)}"
        )
        embed.add_field(
            name=f"📋 Active Tasks ({len(snap.tasks)} · 🚨 {snap.overdue_count} overdue)",
            value=tk_val[:1024],
            inline=False,
        )

        timer_bits = []
        if snap.stopwatch:
            timer_bits.append(f"⏱️ Stopwatch `#{snap.stopwatch.task_id}` (`{_fmt_duration(snap.stopwatch.elapsed_seconds)}`)")
        if snap.pomodoro:
            timer_bits.append(f"🍅 Pomodoro `{snap.pomodoro.phase}` (`{_fmt_duration(snap.pomodoro.remaining_seconds)}` left)")
        embed.add_field(
            name="⏱️ Live Timers",
            value="\n".join(timer_bits) if timer_bits else "💤 Idle",
            inline=True,
        )

        habit_val = (
            f"✅ `{snap.habits_done_today}` done · ⏳ `{len(snap.habits_pending)}` remaining"
            if (snap.habits_pending or snap.habits_done_today)
            else "— (`/habit create`)"
        )
        embed.add_field(name="🔁 Daily Habits", value=habit_val, inline=True)

        ready_bounties = sum(1 for b in snap.bounties if not b.claimed and b.progress >= b.target)
        embed.add_field(
            name="⚔️ Quests & Bounties",
            value=f"📜 `{len(snap.bounties)}` bounties (`{ready_bounties}` ready) · ⚔️ `{len(snap.quests)}` guild quest(s)",
            inline=True,
        )

    embed.set_footer(text=f"Tab: {tab.upper()} • {t('footer_text', lang)}")
    return embed


class MyWorkspaceHubView(ui.View):
    """Cross-Guild Unified 'My Workspace' Interactive Hub (/my)."""

    def __init__(
        self,
        snap: workspace_service.WorkspaceSnapshot,
        *,
        lang: str = "th",
        username: str = "",
        current_guild_id: Optional[str] = None,
        timeout: float = 300.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.snap = snap
        self.lang = lang
        self.username = username
        self.current_guild_id = current_guild_id
        self.tab = "overview"
        self._rebuild()

    def _rebuild(self) -> None:
        self.clear_items()
        tabs = [
            ("overview", "🏠 Overview"),
            ("tasks", "📋 Tasks"),
            ("timers", "⏱️ Timers"),
            ("habits", "🔁 Habits"),
            ("quests", "⚔️ Quests"),
        ]
        for key, label in tabs:
            style = discord.ButtonStyle.primary if self.tab == key else discord.ButtonStyle.secondary
            btn = ui.Button(label=label, style=style, row=0)
            btn.callback = self._make_tab_cb(key)
            self.add_item(btn)

        if self.snap.stopwatch is not None:
            b_stop = ui.Button(label="⏹️ Stop Timer", style=discord.ButtonStyle.danger, row=1)
            b_stop.callback = self._on_stop_timer
            self.add_item(b_stop)

        b_inbox = ui.Button(
            label=f"📥 Inbox ({self.snap.inbox_gap_count})",
            style=discord.ButtonStyle.success if self.snap.inbox_gap_count > 0 else discord.ButtonStyle.secondary,
            row=1,
        )
        b_inbox.callback = self._on_open_inbox
        self.add_item(b_inbox)

        b_ref = ui.Button(label="🔄 Refresh", style=discord.ButtonStyle.secondary, row=1)
        b_ref.callback = self._on_refresh
        self.add_item(b_ref)

    async def _guard(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.snap.user_id:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return False
        return True

    def _make_tab_cb(self, tab_key: str):
        async def _cb(interaction: discord.Interaction) -> None:
            if not await self._guard(interaction):
                return
            self.tab = tab_key
            self._rebuild()
            embed = build_workspace_embed(self.snap, tab=self.tab, lang=self.lang, username=self.username)
            await interaction.response.edit_message(embed=embed, view=self)
        return _cb

    async def _on_stop_timer(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            from time_tracking import service as tt_service
            await tt_service.stop_timer(self.snap.user_id)
        except Exception as exc:
            log.debug("workspace stop_timer error: %s", exc)
        self.snap = await workspace_service.build_workspace_snapshot(
            self.snap.user_id, tz_name=self.snap.tz_name, current_guild_id=self.current_guild_id
        )
        self._rebuild()
        embed = build_workspace_embed(self.snap, tab=self.tab, lang=self.lang, username=self.username)
        await interaction.edit_original_response(embed=embed, view=self)

    async def _on_open_inbox(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        items = await inbox_service.fetch_triage_inbox(self.snap.user_id)
        view = InboxTriageView(
            self.snap.user_id, items, guild_id=None, lang=self.lang, tz_name=self.snap.tz_name
        )
        embed = build_inbox_embed(items, 0, lang=self.lang, tz_name=self.snap.tz_name)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    async def _on_refresh(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        self.snap = await workspace_service.build_workspace_snapshot(
            self.snap.user_id, tz_name=self.snap.tz_name, current_guild_id=self.current_guild_id
        )
        self._rebuild()
        embed = build_workspace_embed(self.snap, tab=self.tab, lang=self.lang, username=self.username)
        await interaction.edit_original_response(embed=embed, view=self)
