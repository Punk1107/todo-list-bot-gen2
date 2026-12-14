"""
discord_native/ux_cog.py — Discord UI/UX Polish, Command Macros & Accessibility 2.0
(Gen 6.0 Pillar 12: Features 68, 69, 70, 72).

Provides:
  - /macro (create, run, list, info, delete)  — Feature 68
  - /inbox                                    — Feature 69 (WSJF F99 Triage)
  - /vote (create, results, close, list)      — Feature 70 (IRV / Schulze / Bradley-Terry F127 / Impact-Effort)
  - /my                                       — Feature 72 (Cross-Guild Unified Workspace Hub)
"""
from __future__ import annotations

import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from core.security import rate_limit_check
from discord_native import inbox_service, macro_service, ux_views, vote_engine, workspace_service
from locales.i18n import t
from utils.helpers import ensure_user, get_user_lang, get_user_timezone

log = logging.getLogger(__name__)


class UXPolishCog(commands.Cog, name="UX & Macros"):
    """Command Macros, WSJF Clarification Inbox, Consensus Polls & Unified My Workspace."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @staticmethod
    def _is_guild_admin(interaction: discord.Interaction) -> bool:
        perms = getattr(interaction.user, "guild_permissions", None)
        return bool(perms and (perms.manage_guild or perms.administrator))

    # ═════════════════════════════════════════════════════════════════════════
    # Feature 68 — /macro Group (Personal & Guild Command Macros)
    # ═════════════════════════════════════════════════════════════════════════

    macro_group = app_commands.Group(
        name="macro",
        description="⚡ ชุดคำสั่งลัดหลายขั้นตอนส่วนตัว/ประจำทีม / Personal & guild command macros",
    )

    async def _macro_name_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        try:
            macros = await macro_service.list_macros(uid, gid, limit=25)
            q = current.strip().lower()
            out = []
            for m in macros:
                if not q or q in m.name.lower() or q in m.description.lower():
                    tag = "🏰" if m.scope == "guild" else "👤"
                    out.append(app_commands.Choice(name=f"{tag} {m.name} ({len(m.steps)} steps)"[:100], value=m.name))
            return out[:25]
        except Exception:
            return []

    @macro_group.command(
        name="create",
        description="➕ สร้างหรืออัปเดต Macro หลายขั้นตอน / Create or update a command macro",
    )
    @app_commands.describe(
        name="ชื่อ Macro (a-z, 0-9, -, _) / Macro slug name",
        scope="ขอบเขต (personal หรือ guild) / Scope",
        title_template="รูปแบบชื่อ Task รองรับ {{title}} / Task title template",
        priority="ระดับความสำคัญ 0-7 / Default priority (0-7)",
        tags="แท็กคั่นด้วยคอมมา เช่น hotfix,backend / Default tags",
        deadline_expr="กำหนดส่งเริ่มต้น เช่น tomorrow / Default deadline expression",
        project_id="รหัสโปรเจกต์เริ่มต้น / Default project ID",
        attach_active_sprint="ผูกเข้า Active Sprint อัตโนมัติ / Attach to active sprint",
        dod_template="ชื่อ DoD Checklist Template / DoD template name to apply",
        assign_role="Discord Role ที่จะมอบหมายอัตโนมัติ / Role to auto-assign",
        description="คำอธิบายสั้นๆ / Short macro description",
    )
    @app_commands.choices(
        scope=[
            app_commands.Choice(name="👤 Personal (ส่วนตัว)", value="personal"),
            app_commands.Choice(name="🏰 Guild (ประจำเซิร์ฟเวอร์ — ต้องมี Manage Server)", value="guild"),
        ]
    )
    @rate_limit_check("command")
    async def macro_create(
        self,
        interaction: discord.Interaction,
        name: str,
        scope: str = "personal",
        title_template: str = "{{title}}",
        priority: int = 3,
        tags: Optional[str] = None,
        deadline_expr: Optional[str] = None,
        project_id: Optional[int] = None,
        attach_active_sprint: bool = False,
        dod_template: Optional[str] = None,
        assign_role: Optional[discord.Role] = None,
        description: Optional[str] = None,
    ) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        if scope == "guild":
            if not gid or not self._is_guild_admin(interaction):
                await interaction.response.send_message(t("permission_denied", lang), ephemeral=True)
                return

        await interaction.response.defer(ephemeral=True)
        try:
            steps = macro_service.build_macro_steps(
                title_template=title_template,
                priority=priority,
                tags=tags,
                deadline_expr=deadline_expr,
                project_id=project_id,
                attach_active_sprint=attach_active_sprint,
                dod_template=dod_template,
                assign_role_id=assign_role.id if assign_role else None,
            )
            saved = await macro_service.save_macro(
                name=name,
                scope=scope,
                owner_id=uid,
                guild_id=gid,
                description=description or "",
                steps=steps,
            )
        except Exception as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        embed = discord.Embed(
            title=t("macro_saved_title", lang, name=saved.name)[:256],
            description=t(
                "macro_saved_desc",
                lang,
                name=saved.name,
                scope=saved.scope,
                steps=len(saved.steps),
            ),
            color=0x57F287,
        )
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @macro_group.command(
        name="run",
        description="🚀 รัน Macro หลายขั้นตอนในคำสั่งเดียว / Execute a saved command macro",
    )
    @app_commands.describe(
        name="ชื่อ Macro ที่ต้องการรัน / Macro name to execute",
        args='อาร์กิวเมนต์ เช่น title:"DB Lock" due:tomorrow / Key:value args',
    )
    @app_commands.autocomplete(name=_macro_name_autocomplete)
    @rate_limit_check("command")
    async def macro_run(
        self,
        interaction: discord.Interaction,
        name: str,
        args: Optional[str] = None,
    ) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        tz_name = await get_user_timezone(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)

        macro = await macro_service.resolve_macro(name, uid, gid)
        if not macro:
            await interaction.followup.send(t("macro_not_found", lang, name=name), ephemeral=True)
            return

        try:
            res = await macro_service.execute_macro(
                macro,
                actor_id=uid,
                actor_name=interaction.user.display_name,
                guild_id=gid,
                tz_name=tz_name,
                raw_args=args,
                is_guild_admin=self._is_guild_admin(interaction),
            )
        except PermissionError:
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return
        except Exception as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        lines = list(res.step_logs)
        if res.warnings:
            lines.append("")
            lines.extend(f"⚠️ {w}" for w in res.warnings)
        embed = discord.Embed(
            title=t("macro_run_title", lang, name=macro.name)[:256],
            description="\n".join(lines)[:4096] or "✅ Done.",
            color=0x5865F2 if not res.warnings else 0xFEE75C,
        )
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @macro_group.command(
        name="list",
        description="📋 ดูรายการ Macro ส่วนตัวและประจำเซิร์ฟเวอร์ / List saved command macros",
    )
    @rate_limit_check("command")
    async def macro_list(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)

        macros = await macro_service.list_macros(uid, gid)
        embed = discord.Embed(title=t("macro_list_title", lang)[:256], color=0x5865F2)
        if not macros:
            embed.description = t("macro_list_empty", lang)
        else:
            lines = []
            for m in macros[:20]:
                ico = "🏰" if m.scope == "guild" else "👤"
                desc_part = f" — {m.description[:50]}" if m.description else ""
                lines.append(f"{ico} **`{m.name}`** (`{len(m.steps)}` steps · used `{m.usage_count}`×){desc_part}")
            embed.description = "\n".join(lines)[:4096]
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @macro_group.command(
        name="info",
        description="🔍 ดูรายละเอียดขั้นตอนของ Macro / Inspect a saved macro's steps",
    )
    @app_commands.describe(name="ชื่อ Macro / Macro name")
    @app_commands.autocomplete(name=_macro_name_autocomplete)
    @rate_limit_check("command")
    async def macro_info(self, interaction: discord.Interaction, name: str) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)

        macro = await macro_service.resolve_macro(name, uid, gid)
        if not macro:
            await interaction.followup.send(t("macro_not_found", lang, name=name), ephemeral=True)
            return

        step_lines = [
            f"`{i}.` **{st.get('action')}** — `{ {k: v for k, v in st.items() if k != 'action' and v not in (None, '')} }`"
            for i, st in enumerate(macro.steps, start=1)
        ]
        embed = discord.Embed(
            title=f"⚡ Macro: `{macro.name}` ({macro.scope})",
            description=(
                (f"> {macro.description}\n\n" if macro.description else "")
                + f"**Used:** `{macro.usage_count}`×\n\n"
                + "\n".join(step_lines)
            )[:4096],
            color=0x5865F2,
        )
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @macro_group.command(
        name="delete",
        description="🗑️ ลบ Macro ที่บันทึกไว้ / Delete a saved command macro",
    )
    @app_commands.describe(
        name="ชื่อ Macro ที่จะลบ / Macro name",
        scope="ระบุขอบเขต (personal/guild) หากชื่อซ้ำ / Scope filter",
    )
    @app_commands.choices(
        scope=[
            app_commands.Choice(name="👤 Personal", value="personal"),
            app_commands.Choice(name="🏰 Guild", value="guild"),
        ]
    )
    @app_commands.autocomplete(name=_macro_name_autocomplete)
    @rate_limit_check("command")
    async def macro_delete(
        self,
        interaction: discord.Interaction,
        name: str,
        scope: Optional[str] = None,
    ) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)

        try:
            ok = await macro_service.delete_macro(
                name, uid, gid, scope=scope, is_guild_admin=self._is_guild_admin(interaction)
            )
        except PermissionError:
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return

        if not ok:
            await interaction.followup.send(t("macro_not_found", lang, name=name), ephemeral=True)
            return
        await interaction.followup.send(t("macro_deleted", lang, name=name), ephemeral=True)

    # ═════════════════════════════════════════════════════════════════════════
    # Feature 69 — /inbox (Interactive WSJF Triage & Clarification Inbox)
    # ═════════════════════════════════════════════════════════════════════════

    @app_commands.command(
        name="inbox",
        description="📥 คัดแยกงานที่ยังไม่สมบูรณ์ทีละใบด้วย WSJF / Interactive triage & clarification inbox",
    )
    @app_commands.describe(
        all_servers="รวมงานจากทุกเซิร์ฟเวอร์ (ค่าเริ่มต้น: เฉพาะเซิร์ฟเวอร์นี้ + ส่วนตัว) / Include all guilds",
    )
    @rate_limit_check("command")
    async def inbox_cmd(
        self, interaction: discord.Interaction, all_servers: bool = False
    ) -> None:
        uid = str(interaction.user.id)
        gid = None if all_servers else (str(interaction.guild_id) if interaction.guild_id else None)
        lang = await get_user_lang(uid)
        tz_name = await get_user_timezone(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)

        items = await inbox_service.fetch_triage_inbox(uid, guild_id=gid)
        view = ux_views.InboxTriageView(uid, items, guild_id=gid, lang=lang, tz_name=tz_name)
        embed = ux_views.build_inbox_embed(items, 0, lang=lang, tz_name=tz_name)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    # ═════════════════════════════════════════════════════════════════════════
    # Feature 70 — /vote Group (Weighted & Ranked-Choice Consensus Polls)
    # ═════════════════════════════════════════════════════════════════════════

    vote_group = app_commands.Group(
        name="vote",
        description="🗳️ โหวตทีมแบบ Ranked-Choice, Schulze, Bradley–Terry และ Impact-Effort / Consensus polls",
    )

    @vote_group.command(
        name="create",
        description="🗳️ สร้างโพลตัดสินใจทีม (Schulze / IRV / Impact-Effort) / Create a consensus poll",
    )
    @app_commands.describe(
        title="หัวข้อโพล / Poll question or decision title",
        options="ตัวเลือกคั่นด้วย | (2-10 ข้อ) เช่น A | B | C / Options separated by |",
        mode="วิธีคำนวณผลโหวต / Consensus voting method",
        role_weights="น้ำหนักตาม Role เช่น <@&ID>:2.0 / Optional role weights",
        duration_hours="ระยะเวลาเปิดโหวต (ชั่วโมง) / Optional duration in hours",
    )
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="📐 Schulze Condorcet + Bradley–Terry (F127)", value="schulze"),
            app_commands.Choice(name="🔄 Ranked-Choice Instant-Runoff (IRV)", value="irv"),
            app_commands.Choice(name="📊 Impact-vs-Effort Scoring Matrix", value="impact_effort"),
        ]
    )
    @rate_limit_check("command")
    async def vote_create(
        self,
        interaction: discord.Interaction,
        title: str,
        options: str,
        mode: str = "schulze",
        role_weights: Optional[str] = None,
        duration_hours: Optional[int] = None,
    ) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        cid = str(interaction.channel_id) if interaction.channel_id else None
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        try:
            opt_list = vote_engine.parse_poll_options(options)
            weights_map = vote_engine.parse_role_weights(role_weights)
        except ValueError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=False)
        poll = await vote_engine.create_poll(
            creator_id=uid,
            title=title,
            options=opt_list,
            mode=mode,
            guild_id=gid,
            channel_id=cid,
            role_weights=weights_map,
            duration_hours=duration_hours,
        )
        embed = await ux_views.build_poll_embed_async(poll, [], lang=lang)
        view = ux_views.ConsensusPollView(poll, lang=lang)
        msg = await interaction.followup.send(embed=embed, view=view, wait=True)
        try:
            await vote_engine.set_poll_message_id(poll.poll_id, str(msg.id))
        except Exception:
            pass

    @vote_group.command(
        name="results",
        description="📊 ดูผลโหวตเชิงลึก (Beatpath / IRV / Bradley–Terry) / Inspect detailed poll results",
    )
    @app_commands.describe(poll_id="รหัสโพล / Consensus Poll ID")
    @rate_limit_check("command")
    async def vote_results(self, interaction: discord.Interaction, poll_id: int) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)

        poll = await vote_engine.get_poll(poll_id)
        if not poll:
            await interaction.followup.send(t("vote_poll_not_found", lang, poll_id=poll_id), ephemeral=True)
            return
        ballots = await vote_engine.fetch_poll_ballots(poll.poll_id)
        if poll.guild_id is not None:
            if gid != poll.guild_id:
                await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                return
        else:
            is_participant = any(b.user_id == uid for b in ballots)
            if poll.creator_id != uid and not is_participant:
                await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                return
        embed = await ux_views.build_poll_embed_async(poll, ballots, lang=lang, detailed=True)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @vote_group.command(
        name="close",
        description="🔒 ปิดโพลและสรุปผลอย่างเป็นทางการ / Close a consensus poll and finalize winner",
    )
    @app_commands.describe(poll_id="รหัสโพล / Consensus Poll ID")
    @rate_limit_check("command")
    async def vote_close(self, interaction: discord.Interaction, poll_id: int) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=False)

        try:
            poll = await vote_engine.close_poll(
                poll_id,
                uid,
                is_guild_admin=self._is_guild_admin(interaction),
                guild_id=gid,
                enforce_guild_scope=True,
            )
        except PermissionError:
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return
        except Exception as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        ballots = await vote_engine.fetch_poll_ballots(poll.poll_id)
        embed = await ux_views.build_poll_embed_async(poll, ballots, lang=lang, detailed=True)
        await interaction.followup.send(embed=embed)

    @vote_group.command(
        name="list",
        description="🗂️ ดูรายการโพลทั้งหมดในเซิร์ฟเวอร์ / List active & recent consensus polls",
    )
    @rate_limit_check("command")
    async def vote_list(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)

        polls = await vote_engine.list_polls(gid, creator_id=uid)
        embed = discord.Embed(title=t("vote_list_title", lang)[:256], color=0x5865F2)
        if not polls:
            embed.description = t("vote_list_empty", lang)
        else:
            lines = [
                f"{'🟢' if p.status == 'open' else '🔒'} `#{p.poll_id}` **{p.title[:60]}** (`{p.mode}` · {len(p.options)} opts)"
                for p in polls[:15]
            ]
            embed.description = "\n".join(lines)[:4096]
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    # ═════════════════════════════════════════════════════════════════════════
    # Feature 72 — /my (Cross-Guild Unified "My Workspace" Hub)
    # ═════════════════════════════════════════════════════════════════════════

    @app_commands.command(
        name="my",
        description="🧭 ศูนย์บัญชาการส่วนตัวข้ามเซิร์ฟเวอร์ (งาน, Timer, Focus, Habits, Quests) / Unified workspace hub",
    )
    @rate_limit_check("command")
    async def my_workspace_cmd(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        tz_name = await get_user_timezone(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)

        snap = await workspace_service.build_workspace_snapshot(
            uid, tz_name=tz_name, current_guild_id=gid
        )
        embed = ux_views.build_workspace_embed(
            snap, tab="overview", lang=lang, username=interaction.user.display_name
        )
        view = ux_views.MyWorkspaceHubView(
            snap, lang=lang, username=interaction.user.display_name, current_guild_id=gid
        )
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(UXPolishCog(bot))
